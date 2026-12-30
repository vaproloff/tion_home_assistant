"""Tests for the Tion filter replacement sensor."""

import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from pytest_homeassistant.typing import WebSocketGenerator
from syrupy.assertion import SnapshotAssertion

from homeassistant.const import STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .api.payloads import PROFILE_4S  # noqa: TID251
from .fake_cloud import BREEZER_4S, FakeTionCloud, dps, set_values  # noqa: TID251

FILTER_4S = "binary_sensor.bedroom_breezer_4s_filter_needs_replacement"
FILTER_O2 = "binary_sensor.breezer_o2_filter_needs_replacement"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up only the binary sensors."""
    return [Platform.BINARY_SENSOR]


@pytest.mark.usefixtures("init_integration")
async def test_binary_sensors(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    config_entry: MockConfigEntry,
) -> None:
    """Every breezer reports whether its filter is due."""
    await snapshot_platform(hass, entity_registry, snapshot, config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_filter_due_creates_no_notification(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    cloud: FakeTionCloud,
) -> None:
    """A filter due at setup or later only turns its problem sensor on."""
    assert await async_setup_component(hass, "persistent_notification", {})
    client = await hass_ws_client(hass)

    await client.send_json_auto_id({"type": "persistent_notification/get"})
    assert (await client.receive_json())["result"] == []

    cloud.push(
        set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, climatic_flags=0b111))
    )
    await hass.async_block_till_done()

    assert hass.states.get(FILTER_O2).state == STATE_ON
    assert hass.states.get(FILTER_4S).state == STATE_ON
    await client.send_json_auto_id({"type": "persistent_notification/get"})
    assert (await client.receive_json())["result"] == []
