"""Tests for the test credentials action and reading the Authentication section."""
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from app.actions.configurations import AuthenticateConfiguration
from app.actions.handlers import action_auth, get_auth_config
from app.services.errors import IntegrationConfigurationError

API_URL = "https://m2mobile.protectedseas.net/api/map/42/earthranger/trackmarkers"


def _auth_config(api_key="good-key"):
    return AuthenticateConfiguration(api_url=API_URL, api_key=api_key)


@pytest.mark.asyncio
@respx.mock
async def test_valid_key_reports_valid_credentials():
    route = respx.get(API_URL).mock(return_value=httpx.Response(200, json=[]))
    result = await action_auth(MagicMock(), _auth_config())
    assert result == {"valid_credentials": True}
    assert route.calls.last.request.headers["Authorization"] == "good-key"


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("status_code", [401, 403])
async def test_rejected_key_reports_invalid_credentials(status_code):
    respx.get(API_URL).mock(return_value=httpx.Response(status_code))
    result = await action_auth(MagicMock(), _auth_config("bad-key"))
    assert result == {"valid_credentials": False}


@pytest.mark.asyncio
@respx.mock
async def test_unreachable_service_is_raised_not_reported_as_invalid():
    respx.get(API_URL).mock(return_value=httpx.Response(503))
    with pytest.raises(Exception):
        await action_auth(MagicMock(), _auth_config())


def test_get_auth_config_reads_the_auth_section(mock_integration):
    config = get_auth_config(mock_integration)
    assert config.api_url == "https://m2mobile.protectedseas.net/api/map/42/earthranger"
    assert config.api_key.get_secret_value() == "test-api-key"


@pytest.mark.parametrize("configurations", [[], None])
def test_get_auth_config_without_auth_section_raises(mock_integration, configurations):
    mock_integration.configurations = configurations
    with pytest.raises(IntegrationConfigurationError):
        get_auth_config(mock_integration)


def test_get_auth_config_with_empty_auth_section_raises(mock_integration):
    mock_integration.configurations[0].data = {}
    with pytest.raises(IntegrationConfigurationError):
        get_auth_config(mock_integration)


@pytest.mark.parametrize("data", [{"api_url": API_URL}, {"api_key": "good-key"}])
def test_get_auth_config_with_partial_auth_section_raises(mock_integration, data):
    mock_integration.configurations[0].data = data
    with pytest.raises(IntegrationConfigurationError):
        get_auth_config(mock_integration)


@pytest.fixture
def draft_run_with_url_policy(monkeypatch):
    from app import settings
    from app.services.activity_logger import ephemeral_run
    monkeypatch.setattr(settings, "EPHEMERAL_BASE_URL_BLOCK_PRIVATE_ADDRESSES", True)
    monkeypatch.setattr(settings, "EPHEMERAL_BASE_URL_ALLOWLIST", [])
    token = ephemeral_run.set(True)
    yield
    ephemeral_run.reset(token)


@pytest.mark.asyncio
@respx.mock
async def test_draft_run_refuses_private_api_url(draft_run_with_url_policy):
    route = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, json=[]))
    config = AuthenticateConfiguration(api_url="https://127.0.0.1/api/map/1/earthranger", api_key="k")
    with pytest.raises(IntegrationConfigurationError):
        await action_auth(MagicMock(), config)
    assert not route.called


@pytest.mark.asyncio
@respx.mock
async def test_draft_run_allows_public_api_url(draft_run_with_url_policy, monkeypatch):
    from app.services import url_policy

    async def public_address(hostname):
        return ["8.8.8.8"]

    monkeypatch.setattr(url_policy, "_resolve_addresses", public_address)
    respx.get(API_URL).mock(return_value=httpx.Response(200, json=[]))
    assert await action_auth(MagicMock(), _auth_config()) == {"valid_credentials": True}


@pytest.mark.asyncio
@respx.mock
async def test_saved_integration_run_skips_the_draft_url_check(monkeypatch):
    from app import settings
    monkeypatch.setattr(settings, "EPHEMERAL_BASE_URL_BLOCK_PRIVATE_ADDRESSES", True)
    url = "https://127.0.0.1/api/map/1/earthranger/trackmarkers"
    respx.get(url).mock(return_value=httpx.Response(200, json=[]))
    config = AuthenticateConfiguration(api_url=url, api_key="k")
    assert await action_auth(MagicMock(), config) == {"valid_credentials": True}
