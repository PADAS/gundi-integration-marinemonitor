"""Action handlers for Marine Monitor integration."""
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import backoff
import pydantic
import stamina
from erclient import AsyncERClient
from erclient.er_errors import ERClientNotFound, ERClientPermissionDenied, ERClientBadCredentials
from gundi_client_v2 import GundiClient

from app.actions.configurations import (
    AuthenticateConfiguration,
    PullVesselTrackingConfiguration,
    ViewCachedVesselDataConfiguration,
    ResetCachedVesselDataConfiguration,
)
from app.actions.marine_monitor import MarineMonitorClient
from app.actions.marine_monitor.errors import MarineMonitorAuthenticationError
from app.services.action_scheduler import crontab_schedule
from app import settings
from app.services.activity_logger import activity_logger, ephemeral_run, log_action_activity
from app.services.errors import IntegrationConfigurationError
from app.services.retry_policies import REDIS_RETRY, is_transient_gundi_error
from app.services.state import IntegrationStateManager
from app.services.url_policy import validate_outbound_url
from app.services.utils import find_config_for_action

logger = logging.getLogger(__name__)


def get_position_date(subject):
    date_str = subject.get("last_position_date")
    if not date_str:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        return parse_timestamp(date_str)
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


async def delete_vessel_from_earthranger(
    track_id: str,
    er_base_url: str,
    er_token: str,
    remember_kept_subject: Optional[Callable[[str], Awaitable[None]]] = None,
) -> bool:
    """Delete a stale vessel subject and its source from EarthRanger.

    WARNING: Irreversible — deleted subjects and sources lose all observation history.

    1. Gets the source by manufacturer_id (track_id)
    2. Gets all subjects linked to the source, picks most recent
    3. If other sources share that subject, deletes only this source (async)
    4. Otherwise deletes the subject, then the source (async)

    :param track_id: The vessel ID used as manufacturer_id in ER
    :param er_base_url: The EarthRanger base URL
    :param er_token: The EarthRanger auth token
    :param remember_kept_subject: Called with the id of a subject kept because other sources use it,
        before its source is deleted, so a later run can delete it once no source is left
    :return: True if deletion was successful, False otherwise
    """
    try:
        async with AsyncERClient(
            service_root=f"{er_base_url}/api/v1.0",
            token=er_token,
        ) as client:
            try:
                source_response = await client.get_source_by_manufacturer_id(track_id)
                source = source_response.get("data", source_response)
            except ERClientNotFound:
                logger.warning(
                    f"Source not found for track_id '{track_id}', skipping deletion"
                )
                return False

            source_id = source.get("id")
            if not source_id:
                logger.warning(f"Source response missing 'id' for track_id '{track_id}'")
                return False

            subjects = await client.get_source_subjects(source_id)
            if not subjects:
                logger.info(f"No subjects found for vessel '{track_id}', skipping deletion")
                return False

            subject_to_delete = max(subjects, key=get_position_date)
            subject_id = subject_to_delete.get("id")

            if not subject_id:
                logger.warning("Subject missing 'id' field")
                return False

            # The same vessel (e.g. an AIS MMSI seen by two radar feeds) can share one
            # subject across several sources. Keep the subject while another source uses it.
            subject_sources = await client.get_subject_sources(subject_id) or []
            if isinstance(subject_sources, dict):
                subject_sources = subject_sources.get("data", [])
            other_source_ids = [s.get("id") for s in subject_sources if s.get("id") and s.get("id") != source_id]
            if other_source_ids:
                # Record the subject before deleting the source: once the source is gone,
                # a retry can no longer find the subject from this track.
                if remember_kept_subject is not None:
                    await remember_kept_subject(subject_id)
                await client.delete_source(source_id, async_mode=True)
                logger.info(
                    f"Requested deletion of source {source_id} for vessel '{track_id}'; kept subject {subject_id} "
                    f"because other sources still use it: {other_source_ids}"
                )
                return True

            await client.delete_subject(subject_id)
            await client.delete_source(source_id, async_mode=True)
            logger.info(f"Requested deletion of vessel '{track_id}' from EarthRanger (subject: {subject_id}, source: {source_id})")
            return True

    except Exception as e:
        logger.exception(f"Failed to delete subject/source for track_id '{track_id}': {e}")
        return False


def _add_optional_field(
    additional: dict[str, Any],
    key: str,
    value: Any,
    transform: type | None = None,
) -> None:
    """Add a field to additional dict if value is not None."""
    if value is not None:
        additional[key] = transform(value) if transform else value


# Names Marine Monitor sends when an AIS vessel has no real name
PLACEHOLDER_VESSEL_NAMES = {"class b"}


def build_vessel_name(
    track: dict[str, Any],
    radar_station: dict[str, Any],
) -> str:
    """Build the vessel name shown in EarthRanger, matching the M2 Viewer.

    - AIS vessel with a real name: the vessel name.
    - AIS vessel without one: "M2-vessel-<MMSI>".
    - Radar vessel: "M2-vessel-<radar_track_id> (<radar name>)", or
      "<vessel name> (<radar name>)" when the track carries a name. Radar track
      numbers (1-3 digits) are only unique per radar, and EarthRanger matches
      subjects by name, so the radar name keeps vessels from different radars apart.
    """
    vessel_name = str(track.get("vessel_name") or "").strip()
    has_real_name = bool(vessel_name) and vessel_name.lower() not in PLACEHOLDER_VESSEL_NAMES

    if has_real_name:
        name = vessel_name
    else:
        radar_track_id = track.get("radar_track_id")
        if radar_track_id is None:
            radar_track_id = track.get("id", "unknown")
        name = f"M2-vessel-{radar_track_id}"

    if track.get("source") == "ais":
        return name

    radar_label = radar_station.get("name") or radar_station.get("nickname") or radar_station.get("id")
    if radar_label:
        name = f"{name} ({radar_label})"
    return name


def transform_track_to_observation(
    track: dict[str, Any],
    radar_station: dict[str, Any],
) -> dict[str, Any]:
    """Transform a Marine Monitor track to Gundi observation format.

    :param track: Track data from Marine Monitor API
    :param radar_station: Radar station data containing metadata
    :return: Observation in Gundi schema format
    """
    track_detection = track.get("track_detection", {})
    track_id = track.get("id", "unknown-source")

    # Use track ID as source identifier, fallback to default if not set
    source_id = f"vessel-{track_id}"
    subject_name = build_vessel_name(track, radar_station)

    # Prefer track_detection timestamp, fallback to last_update
    timestamp = track_detection.get("timestamp") or track.get("last_update")

    additional: dict[str, Any] = {}

    # Track detection fields
    _add_optional_field(additional, "speed_kmph", track_detection.get("speed"), float)
    _add_optional_field(additional, "heading", track_detection.get("heading"), float)
    _add_optional_field(additional, "bearing", track_detection.get("bearing"), float)
    _add_optional_field(additional, "distance_nm", track_detection.get("distance"), float)

    # Track metadata
    _add_optional_field(additional, "confidence", track.get("confidence"), float)
    _add_optional_field(additional, "radar_track_id", track.get("radar_track_id"))
    _add_optional_field(additional, "vessel_name", track.get("vessel_name"))
    _add_optional_field(additional, "track_source", track.get("source"))
    _add_optional_field(additional, "track_started", track.get("started"))
    _add_optional_field(additional, "active", track.get("active"), bool)

    # Radar station metadata
    _add_optional_field(additional, "radar_station_name", radar_station.get("name"))
    _add_optional_field(additional, "radar_station_id", radar_station.get("id"))

    return {
        "source": source_id,
        "subject_name": subject_name,
        "type": "tracking-device",
        "subject_type": "vehicle",
        "recorded_at": timestamp,
        "location": {
            "lat": float(track_detection.get("lat", 0.0)),
            "lon": float(track_detection.get("lon", 0.0)),
        },
        "additional": additional,
    }


def parse_timestamp(timestamp_str: str) -> datetime:
    """Parse ISO format timestamp string to datetime.

    :param timestamp_str: ISO format timestamp (may end with 'Z' or have timezone)
    :return: Timezone-aware datetime in UTC
    """
    if timestamp_str.endswith("Z"):
        timestamp = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
    else:
        timestamp = datetime.fromisoformat(timestamp_str)

    # Convert to UTC if timezone-aware, otherwise assume UTC
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)

    return timestamp


def _process_track(
    track: dict[str, Any],
    radar_station: dict[str, Any],
    minimal_confidence: float = 0.1,
) -> dict[str, Any] | None:
    """Process a single track and return observation if valid.

    Returns None if the track has no valid timestamp or confidence is below threshold.
    """
    # Check confidence threshold
    confidence = track.get("confidence")
    if confidence is not None and confidence < minimal_confidence:
        logger.debug(
            f"Track {track.get('id')} confidence {confidence} is below "
            f"threshold {minimal_confidence}, skipping"
        )
        return None

    track_detection = track.get("track_detection", {})
    timestamp_str = track_detection.get("timestamp") or track.get("last_update")

    if not timestamp_str:
        logger.debug(f"Track {track.get('id')} has no timestamp, skipping")
        return None

    try:
        parse_timestamp(timestamp_str)  # Validate timestamp is parseable
    except (ValueError, TypeError) as e:
        logger.warning(f"Failed to parse timestamp '{timestamp_str}': {e}")
        return None

    return transform_track_to_observation(track, radar_station)


async def _get_stale_vessel_ids(
    state_manager: IntegrationStateManager,
    integration_id: str,
    active_track_ids: set[str],
) -> set[str]:
    """Return vessel IDs known from the last run that are no longer active.

    # ToDo: Use state manager Groups (redis set) as in the ATS integration, once available in the template repo
    """
    known_vessels_state = await state_manager.get_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        source_id="known_vessels",
    )
    known_vessel_ids = set(known_vessels_state.get("track_ids", []))
    return known_vessel_ids - active_track_ids


async def _delete_stale_vessels_from_er(
    stale_vessel_ids: set[str],
    er_base_url: str,
    er_token: str,
    remember_kept_subject: Optional[Callable[[str], Awaitable[None]]] = None,
) -> list[str]:
    """Delete stale vessels from a single EarthRanger destination.

    Returns the list of track_ids successfully deleted. Subjects kept because other
    sources still use them are passed to remember_kept_subject when it is given.
    """
    deleted_track_ids: list[str] = []
    for track_id in stale_vessel_ids:
        logger.info(f"Vessel '{track_id}' is stale, removing from EarthRanger at {er_base_url}")
        deleted = await delete_vessel_from_earthranger(
            track_id=track_id,
            er_base_url=er_base_url,
            er_token=er_token,
            remember_kept_subject=remember_kept_subject,
        )
        if deleted:
            deleted_track_ids.append(track_id)
            logger.info(f"Requested deletion of vessel '{track_id}' from EarthRanger and removed from Redis")
    return deleted_track_ids


KEPT_SUBJECTS_STATE_ID = "kept_subjects"


async def _remember_kept_subject(
    state_manager: IntegrationStateManager,
    integration_id: str,
    er_base_url: str,
    subject_id: str,
) -> None:
    """Store a kept subject id for this destination so later runs recheck it."""
    state = await state_manager.get_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        source_id=KEPT_SUBJECTS_STATE_ID,
    )
    pending = state.get(er_base_url, [])
    if subject_id in pending:
        return
    state[er_base_url] = pending + [subject_id]
    await state_manager.set_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        state=state,
        source_id=KEPT_SUBJECTS_STATE_ID,
    )


async def _cleanup_kept_subjects(
    state_manager: IntegrationStateManager,
    integration_id: str,
    er_base_url: str,
    er_token: str,
) -> list[str]:
    """Delete subjects kept during earlier cleanups once no source uses them anymore.

    A subject shared by several sources is kept when one of them goes stale. If the
    other sources go stale at about the same time (e.g. two feeds lose the same AIS
    vessel together), every cleanup sees another source and keeps the subject. The
    subject ids are stored per destination before their source is deleted and
    rechecked on every run, so the subject is deleted once its last source is gone,
    even if an earlier run was interrupted.

    Returns the ids of the subjects deleted.
    """
    state = await state_manager.get_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        source_id=KEPT_SUBJECTS_STATE_ID,
    )
    pending = list(dict.fromkeys(state.get(er_base_url, [])))
    if not pending:
        return []

    still_pending: list[str] = []
    deleted_subject_ids: list[str] = []
    try:
        async with AsyncERClient(
            service_root=f"{er_base_url}/api/v1.0",
            token=er_token,
        ) as client:
            for subject_id in pending:
                try:
                    subject_sources = await client.get_subject_sources(subject_id) or []
                    if isinstance(subject_sources, dict):
                        subject_sources = subject_sources.get("data", [])
                    if subject_sources:
                        still_pending.append(subject_id)
                        continue
                    await client.delete_subject(subject_id)
                    deleted_subject_ids.append(subject_id)
                    logger.info(f"Deleted subject {subject_id} from {er_base_url}: no source uses it anymore")
                except ERClientNotFound:
                    logger.info(f"Kept subject {subject_id} no longer exists at {er_base_url}, forgetting it")
                except Exception as e:
                    logger.warning(f"Couldn't recheck kept subject {subject_id} at {er_base_url}: {e}")
                    still_pending.append(subject_id)
    except Exception as e:
        logger.warning(f"Couldn't recheck kept subjects at {er_base_url}: {e}")
        remaining = set(deleted_subject_ids)
        still_pending = [sid for sid in pending if sid not in remaining]

    if still_pending:
        state[er_base_url] = still_pending
    else:
        state.pop(er_base_url, None)
    await state_manager.set_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        state=state,
        source_id=KEPT_SUBJECTS_STATE_ID,
    )
    return deleted_subject_ids


async def _update_vessel_state(
    state_manager: IntegrationStateManager,
    integration_id: str,
    active_track_ids: set[str],
    deleted_track_ids: list[str],
    now: datetime,
) -> None:
    """Update Redis state after all ER deletions are done.

    Removes per-vessel keys for deleted vessels, updates known_vessels index,
    and refreshes last_seen for all active vessels.
    """
    for track_id in deleted_track_ids:
        await state_manager.delete_state(
            integration_id=integration_id,
            action_id="pull_vessel_tracking",
            source_id=track_id,
        )

    await state_manager.set_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        state={"track_ids": list(active_track_ids), "last_run": now.isoformat()},
        source_id="known_vessels",
    )

    for track_id in active_track_ids:
        existing = await state_manager.get_state(
            integration_id=integration_id,
            action_id="pull_vessel_tracking",
            source_id=track_id,
        )
        await state_manager.set_state(
            integration_id=integration_id,
            action_id="pull_vessel_tracking",
            state={**existing, "last_seen": now.isoformat()},
            source_id=track_id,
        )



def _is_permanent_er_error(e: Exception) -> bool:
    return isinstance(e, (ERClientBadCredentials, ERClientPermissionDenied))


@backoff.on_exception(backoff.expo, Exception, max_tries=5, jitter=backoff.full_jitter, giveup=_is_permanent_er_error)
async def _post_observation_to_er(client: AsyncERClient, observation: dict, subject_group_name: Optional[str] = None, subject_subtype_id: Optional[str] = None) -> None:
    payload = {
        "manufacturer_id": observation["source"],
        "subject_name": observation["subject_name"],
        "recorded_at": observation["recorded_at"],
        "location": observation["location"],
        "additional": observation.get("additional", {}),
    }
    if subject_group_name:
        payload["subject_groups"] = [subject_group_name]
    if subject_subtype_id:
        payload["subject_subtype"] = subject_subtype_id
    await client.post_sensor_observation(payload)


PULL_ACTION_ID = "pull_vessel_tracking"
PULL_LOCK_STATE_ID = "run_lock"
# Longer than the runner's own execution cap, so a lock left by a crashed run
# expires on its own soon after any run could still be going.
PULL_LOCK_TTL_SECONDS = settings.MAX_ACTION_EXECUTION_TIME + 60
# Deletes the lock only if it still holds this run's token, in one step, so a
# retried release can never remove a lock another run has taken since.
_RELEASE_PULL_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)


def _pull_lock_key(integration_id: str) -> str:
    # Same key layout as IntegrationStateManager uses for state.
    return f"integration_state.{integration_id}.{PULL_ACTION_ID}.{PULL_LOCK_STATE_ID}"


async def _acquire_pull_lock(state_manager: IntegrationStateManager, integration_id: str) -> Optional[str]:
    """Take the pull lock with a token unique to this run. Returns the token, or None if another run holds it."""
    key = _pull_lock_key(integration_id)
    token = uuid.uuid4().hex
    async for attempt in stamina.retry_context(**REDIS_RETRY):
        with attempt:
            if await state_manager.db_client.set(key, token, ex=PULL_LOCK_TTL_SECONDS, nx=True):
                return token
            # A retried SET whose first reply was lost finds our own token.
            current = await state_manager.db_client.get(key)
    if current is not None and (current.decode() if isinstance(current, bytes) else current) == token:
        return token
    return None


async def _release_pull_lock(state_manager: IntegrationStateManager, integration_id: str, token: str) -> None:
    async for attempt in stamina.retry_context(**REDIS_RETRY):
        with attempt:
            await state_manager.db_client.eval(_RELEASE_PULL_LOCK_SCRIPT, 1, _pull_lock_key(integration_id), token)


def get_auth_config(integration) -> AuthenticateConfiguration:
    """Read the Marine Monitor API URL and key from the integration's auth section."""
    auth_config = find_config_for_action(integration.configurations or [], "auth")
    try:
        return AuthenticateConfiguration.parse_obj((auth_config.data if auth_config else None) or {})
    except pydantic.ValidationError:
        raise IntegrationConfigurationError(
            "The Marine Monitor API URL and key aren't set in the Authentication section"
        ) from None


async def _check_draft_api_url(api_url: str) -> None:
    """On a draft (ephemeral) run, refuse an API URL that points at a private address.

    The runner checks only the draft's base_url, and this connector calls api_url instead.
    """
    if not (ephemeral_run.get() and settings.EPHEMERAL_BASE_URL_BLOCK_PRIVATE_ADDRESSES):
        return
    try:
        await validate_outbound_url(
            api_url, allowlist=settings.EPHEMERAL_BASE_URL_ALLOWLIST, what="Marine Monitor API URL"
        )
    except ValueError as e:
        # The policy's messages name only the host and resolved address, never the path or query.
        raise IntegrationConfigurationError(str(e)) from None


async def action_auth(integration, action_config: AuthenticateConfiguration) -> dict[str, Any]:
    """Check the Marine Monitor API URL and key by fetching the current tracks once."""
    await _check_draft_api_url(action_config.api_url)
    try:
        async with MarineMonitorClient(
            api_url=action_config.api_url,
            api_key=action_config.api_key.get_secret_value(),
        ) as client:
            await client.get_track_markers()
    except MarineMonitorAuthenticationError:
        return {"valid_credentials": False}
    return {"valid_credentials": True}


@crontab_schedule("*/5 * * * *")  # Run every 5 minutes
@activity_logger()
async def action_pull_vessel_tracking(
    integration,
    action_config: PullVesselTrackingConfiguration,
) -> dict[str, Any]:
    """Pull vessel tracking data from Marine Monitor API and send to Gundi.

    Fetches radar station data with vessel tracks and transforms them to
    Gundi observations. Uses state management to track which observations
    have been processed. Optionally deletes stale vessels from EarthRanger.
    """
    state_manager = IntegrationStateManager()
    integration_id = str(integration.id)

    # A failed run can be redelivered while the next scheduled run starts, and
    # two runs at once would overwrite each other's vessel state in Redis.
    # Ephemeral runs write no state, so they need no lock.
    use_lock = not ephemeral_run.get()
    lock_token = None
    if use_lock:
        lock_token = await _acquire_pull_lock(state_manager, integration_id)
        if lock_token is None:
            logger.info(f"Skipping vessel pull for integration '{integration_id}': another run is still in progress")
            await log_action_activity(
                integration_id=integration_id,
                action_id=PULL_ACTION_ID,
                title="Vessel pull skipped because the previous run hasn't finished yet",
                level=logging.INFO,
            )
            return {"skipped": "another run is still in progress"}
    try:
        return await _pull_vessel_tracking(
            integration_id, get_auth_config(integration), action_config, state_manager
        )
    finally:
        if lock_token is not None:
            try:
                await _release_pull_lock(state_manager, integration_id, lock_token)
            except Exception:
                # The lock's TTL frees it anyway; never let the release hide
                # the run's own result or error.
                logger.exception(f"Could not release the vessel pull lock for integration '{integration_id}'")


async def _pull_vessel_tracking(
    integration_id: str,
    auth_config: AuthenticateConfiguration,
    action_config: PullVesselTrackingConfiguration,
    state_manager: IntegrationStateManager,
) -> dict[str, int]:
    results = {
        "observations_extracted": 0,
        "radar_stations_processed": 0,
        "tracks_processed": 0,
        "vessels_deleted": 0,
        "radar_stations_failed": 0,
    }

    await _check_draft_api_url(auth_config.api_url)
    async with MarineMonitorClient(
        api_url=auth_config.api_url,
        api_key=auth_config.api_key.get_secret_value(),
    ) as client:
        radar_stations = await client.get_track_markers()
        now = datetime.now(timezone.utc)
        all_observations: list[dict[str, Any]] = []
        active_track_ids: set[str] = set()

        for radar_station in radar_stations:
            radar_id = radar_station.get("id")
            if not radar_id:
                logger.warning("Skipping radar station without ID")
                continue

            try:
                for track in radar_station.get("tracks", []):
                    observation = _process_track(
                        track, radar_station, action_config.minimal_confidence
                    )
                    if observation:
                        all_observations.append(observation)
                        active_track_ids.add(observation["source"])
                        results["tracks_processed"] += 1

                results["radar_stations_processed"] += 1

            except Exception as e:
                logger.exception(f"Failed to process radar station {radar_id}: {e}")
                results["radar_stations_failed"] += 1

        async with GundiClient() as gundi:
            async for attempt in stamina.retry_context(on=is_transient_gundi_error, wait_initial=1.0, wait_jitter=5.0, wait_max=32.0):
                with attempt:
                    connection = await gundi.get_connection_details(integration_id)
        if not connection.destinations:
            logger.warning(f"No destinations configured for integration '{integration_id}', skipping vessel deletion and group assignment")

        # Compute stale IDs once before iterating destinations so all destinations
        # see the same stale set regardless of Redis updates during the loop
        stale_vessel_ids = await _get_stale_vessel_ids(state_manager, integration_id, active_track_ids)
        all_deleted_track_ids: list[str] = []

        for destination in (connection.destinations or []):
            dest_base_url = destination.base_url
            async with GundiClient() as gundi:
                async for attempt in stamina.retry_context(on=is_transient_gundi_error, wait_initial=1.0, wait_jitter=5.0, wait_max=32.0):
                    with attempt:
                        dest_integration = await gundi.get_integration_details(str(destination.id))
            auth_config = dest_integration.get_action_config("auth")
            if not auth_config or not dest_base_url:
                logger.warning(f"Destination {destination.id} missing base_url or auth config, skipping")
                continue
            dest_token = auth_config.data.get("token")
            if not dest_token:
                logger.warning(f"Destination {destination.id} auth config missing token, skipping")
                continue

            if all_observations:
                logger.info(f"Sending {len(all_observations)} vessel observations to EarthRanger at {dest_base_url}")
                await log_action_activity(
                    integration_id=integration_id,
                    action_id="pull_vessel_tracking",
                    title=f"Sending {len(all_observations)} vessel observations to EarthRanger",
                    level=logging.INFO,
                    data={"vessels": [o["subject_name"] for o in all_observations]},
                )
                async with AsyncERClient(
                    service_root=f"{dest_base_url}/api/v1.0",
                    token=dest_token,
                    provider_key=f"gundi_marine_monitor_{integration_id}",
                ) as er_client:
                    for observation in all_observations:
                        await _post_observation_to_er(er_client, observation, action_config.earthranger_subject_group_name, action_config.earthranger_subject_subtype_id)
                results["observations_extracted"] = len(all_observations)
                logger.info(f"Sent {len(all_observations)} observations to EarthRanger at {dest_base_url}")

            async def remember_kept_subject(subject_id: str, er_base_url: str = dest_base_url) -> None:
                await _remember_kept_subject(state_manager, integration_id, er_base_url, subject_id)

            deleted = await _delete_stale_vessels_from_er(
                stale_vessel_ids=stale_vessel_ids,
                er_base_url=dest_base_url,
                er_token=dest_token,
                remember_kept_subject=remember_kept_subject,
            )
            await _cleanup_kept_subjects(
                state_manager=state_manager,
                integration_id=integration_id,
                er_base_url=dest_base_url,
                er_token=dest_token,
            )
            # Accumulate unique deleted IDs across all destinations
            all_deleted_track_ids = list(set(all_deleted_track_ids) | set(deleted))

        # Update Redis once after all destinations have been processed
        await _update_vessel_state(
            state_manager=state_manager,
            integration_id=integration_id,
            active_track_ids=active_track_ids,
            deleted_track_ids=all_deleted_track_ids,
            now=now,
        )
        if all_deleted_track_ids:
            await log_action_activity(
                integration_id=integration_id,
                action_id="pull_vessel_tracking",
                title=f"Removed {len(all_deleted_track_ids)} stale vessels from EarthRanger",
                level=logging.INFO,
                data={"removed_vessels": all_deleted_track_ids},
            )
        results["vessels_deleted"] = len(all_deleted_track_ids)

    updated_vessels = list({o["subject_name"] for o in all_observations})
    await log_action_activity(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        title=f"Finished: {results['observations_extracted']} observations sent, {results['vessels_deleted']} stale vessels removed",
        level=logging.INFO,
        data={"updated_vessels": updated_vessels},
    )

    return results


@activity_logger()
async def action_view_cached_vessel_data(
    integration,
    action_config: ViewCachedVesselDataConfiguration,
) -> dict:
    state_manager = IntegrationStateManager()
    integration_id = str(integration.id)

    known_vessels_state = await state_manager.get_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        source_id="known_vessels",
    )
    track_ids = known_vessels_state.get("track_ids", [])

    vessels = []
    for track_id in track_ids:
        vessel_state = await state_manager.get_state(
            integration_id=integration_id,
            action_id="pull_vessel_tracking",
            source_id=track_id,
        )
        vessels.append({
            "track_id": track_id,
            "last_seen": vessel_state.get("last_seen"),
        })

    return {
        "total": len(vessels),
        "last_updated": known_vessels_state.get("last_run"),
        "known_vessels": vessels,
    }



@activity_logger()
async def action_reset_cached_vessel_data(
    integration,
    action_config: ResetCachedVesselDataConfiguration,
) -> dict:
    state_manager = IntegrationStateManager()
    integration_id = str(integration.id)

    known_vessels_state = await state_manager.get_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        source_id="known_vessels",
    )
    track_ids = known_vessels_state.get("track_ids", [])

    for track_id in track_ids:
        await state_manager.delete_state(
            integration_id=integration_id,
            action_id="pull_vessel_tracking",
            source_id=track_id,
        )

    await state_manager.delete_state(
        integration_id=integration_id,
        action_id="pull_vessel_tracking",
        source_id="known_vessels",
    )

    return {"vessels_cleared": len(track_ids)}
