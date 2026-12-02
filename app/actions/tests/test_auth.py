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
