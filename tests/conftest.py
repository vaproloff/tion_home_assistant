"""Shared fixtures of the tests."""

from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.tion import PLATFORMS
from custom_components.tion.api import TionAccount, TionDeviceKey
from custom_components.tion.const import DOMAIN
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, State

from .common import (  # noqa: TID251
    DEPRECATION_REPORT,
    EMAIL,
    ENTRY_DATA,
    PID_SENSOR,
    UNIQUE_ID,
    FakeLogin,
    patch_cloud,
)
from .fake_cloud import FakeAuth, FakeTionCloud, default_account  # noqa: TID251


@pytest.fixture(autouse=True)
def no_deprecation_reports(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail on HA deprecation reports about this integration; they only log."""
    yield
    reports = [
        record.getMessage()
        for when in ("setup", "call")
        for record in caplog.get_records(when)
        if DEPRECATION_REPORT.search(record.getMessage())
    ]
    assert not reports, reports


@pytest.fixture
def account() -> TionAccount:
    """The account the cloud starts with; tests parametrize it to change it."""
    return default_account()


@pytest.fixture
def cloud(account: TionAccount) -> FakeTionCloud:
    """The cloud the integration gets."""
    return FakeTionCloud(account)


@pytest.fixture
def auth() -> FakeAuth:
    """The session the integration gets."""
    return FakeAuth()


@pytest.fixture
def logins(enable_custom_integrations: None) -> Iterator[list[FakeLogin]]:
    """The logins the config flow starts, in order."""
    started: list[FakeLogin] = []

    async def start(hass: HomeAssistant, device_key: TionDeviceKey) -> FakeLogin:
        started.append(FakeLogin(device_key))
        return started[-1]

    with patch("custom_components.tion.config_flow.async_create_login", start):
        yield started


@pytest.fixture
def options() -> dict[str, Any]:
    """The entry's options; tests parametrize it to change them."""
    return {}


@pytest.fixture
def config_entry(
    hass: HomeAssistant, enable_custom_integrations: None, options: dict[str, Any]
) -> MockConfigEntry:
    """A config entry made by the v4 login."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=EMAIL,
        unique_id=UNIQUE_ID,
        data=ENTRY_DATA,
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def platforms() -> list[Platform]:
    """The platforms to set up; a platform's tests narrow it to their own."""
    return PLATFORMS


@pytest.fixture
def restore_data() -> list[tuple[State, Mapping[str, Any]]]:
    """The states and extra data restored at setup; tests parametrize them."""
    return []


@pytest.fixture
def co2() -> str | None:
    """The state of the local PID sensor at setup; tests parametrize it."""
    return None


@pytest.fixture
async def init_integration(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    platforms: list[Platform],
    restore_data: list[tuple[State, Mapping[str, Any]]],
    co2: str | None,
) -> AsyncIterator[MockConfigEntry]:
    """Set up the config entry on the fake cloud."""
    if co2 is not None:
        hass.states.async_set(PID_SENSOR, co2)
    if restore_data:
        mock_restore_cache_with_extra_data(hass, restore_data)
    # A reload, as after saving options, must get the same fake cloud.
    with patch("custom_components.tion.PLATFORMS", platforms), patch_cloud(cloud, auth):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        yield config_entry
