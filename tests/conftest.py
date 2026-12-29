"""Shared fixtures of the tests."""

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tion.api import TionAccount
from custom_components.tion.const import DOMAIN, PLATFORMS
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .common import DEPRECATION_REPORT, EMAIL, ENTRY_DATA, UNIQUE_ID, setup_entry  # noqa: TID251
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
async def init_integration(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    platforms: list[Platform],
) -> AsyncIterator[MockConfigEntry]:
    """Set up the config entry on the fake cloud."""
    with patch("custom_components.tion.PLATFORMS", platforms):
        await setup_entry(hass, config_entry, cloud, auth)
        yield config_entry
