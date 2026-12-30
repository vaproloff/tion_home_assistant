"""Tests for the climate regime across restarts and reloads."""

from dataclasses import replace
from datetime import timedelta
import json
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.tion.api import TionConnectionError
from custom_components.tion.api.datapoints import DPKind
from homeassistant.components.climate import ClimateEntityStateAttribute, HVACMode
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, restore_state

from ..api.payloads import PROFILE_4S  # noqa: TID251, TID252
from ..common import PID_SENSOR, pid_options, setup_entry  # noqa: TID251, TID252
from ..fake_cloud import (  # noqa: TID251, TID252
    BREEZER_4S,
    FakeAuth,
    FakeTionCloud,
    default_account,
    dps,
    set_values,
)
from .common import (  # noqa: TID251
    AUTO_ON,
    CLIMATE_4S,
    HELD,
    HELD_PID,
    PID_PRESETS,
    PRESETS,
    RENAMED_CLIMATE,
    RUNNING,
    THREE,
    climate_attributes,
    command_call,
    current_preset,
    pid_state,
    powered_off,
    push_room_auto,
    restored_climate,
    take_steps,
    without_power,
)

AT_SPEED_1 = set_values(
    default_account(), BREEZER_4S, dps(PROFILE_4S, fan_speed_level=1)
)
AT_SPEED_3_ON = {"type": "manual", "speed": 3, "is_on": True}
HELD_ECO = {**HELD_PID, "preset_mode": "eco", "preset_baseline": AT_SPEED_3_ON}
# Restore data as 2026.12.1 stores it.
STORED_HELD_PID = {
    "pid_active": False,
    "held": "local_pid",
    "preset_mode": "none",
    "preset_baseline": None,
}
STORED_ECO_OVER_SPEED = {
    "pid_active": True,
    "held": None,
    "preset_mode": "eco",
    "preset_baseline": {"type": "manual", "speed": 3},
}
STORED_SLEEP_OVER_PID = {
    "pid_active": False,
    "held": None,
    "preset_mode": "sleep",
    "preset_baseline": {"type": "local_pid"},
}
STORED_RUNNING_PID = {
    "pid_active": True,
    "held": None,
    "preset_mode": "none",
    "preset_baseline": None,
}


@pytest.mark.parametrize(
    ("account", "restore_data", "fan_mode", "preset_mode", "pid_active"),
    [
        pytest.param(
            default_account(),
            restored_climate(
                HVACMode.HEAT,
                {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            ),
            "local_pid",
            "none",
            True,
            id="local_pid",
        ),
        pytest.param(
            AUTO_ON,
            restored_climate(
                HVACMode.HEAT,
                {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            ),
            "auto",
            "none",
            False,
            id="local_pid_under_room_auto",
        ),
        pytest.param(
            AT_SPEED_1,
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": False,
                    "preset_mode": "sleep",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            ),
            "1",
            "sleep",
            False,
            id="manual_preset",
        ),
        pytest.param(
            default_account(),
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": False,
                    "preset_mode": "sleep",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            ),
            "3",
            "none",
            False,
            id="manual_preset_changed_meanwhile",
        ),
        pytest.param(
            default_account(),
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": True,
                    "preset_mode": "eco",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            ),
            "local_pid",
            "eco",
            True,
            id="pid_preset",
        ),
        pytest.param(
            AT_SPEED_1,
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": False,
                    "preset_mode": "boost",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            ),
            "1",
            "none",
            False,
            id="unknown_preset",
        ),
        pytest.param(
            AT_SPEED_1,
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": False,
                    "preset_mode": "sleep",
                    "preset_baseline": {"type": "auto"},
                },
            ),
            "1",
            "none",
            False,
            id="old_baseline",
        ),
    ],
)
@pytest.mark.parametrize(
    ("options", "co2"), [pytest.param(PID_PRESETS, "1200", id="presets")]
)
@pytest.mark.usefixtures("init_integration")
async def test_restore(
    hass: HomeAssistant, fan_mode: str, preset_mode: str, pid_active: bool
) -> None:
    """Local PID and the preset come back after a restart, if still valid."""
    attributes = climate_attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
        attributes["pid_active"],
    ) == (fan_mode, preset_mode, pid_active)


@pytest.mark.parametrize(
    ("account", "restore_data", "pid", "preset_mode", "stored"),
    [
        pytest.param(
            powered_off(default_account()),
            restored_climate(HVACMode.OFF, STORED_HELD_PID),
            HELD,
            "none",
            STORED_HELD_PID,
            id="held_pid",
        ),
        pytest.param(
            default_account(),
            restored_climate(HVACMode.HEAT, STORED_ECO_OVER_SPEED),
            RUNNING,
            "eco",
            STORED_ECO_OVER_SPEED,
            id="eco_over_speed",
        ),
        pytest.param(
            AT_SPEED_1,
            restored_climate(HVACMode.HEAT, STORED_SLEEP_OVER_PID),
            ("1", False, "inactive"),
            "sleep",
            STORED_SLEEP_OVER_PID,
            id="sleep_over_pid",
        ),
        pytest.param(
            default_account(),
            restored_climate(HVACMode.HEAT, STORED_RUNNING_PID),
            RUNNING,
            "none",
            STORED_RUNNING_PID,
            id="running_pid",
        ),
        pytest.param(
            default_account(),
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": True,
                    "preset_mode": "eco",
                    "preset_baseline": {"type": "manual", "speed": 3, "is_on": True},
                },
            ),
            RUNNING,
            "eco",
            STORED_ECO_OVER_SPEED,
            id="stored_by_2026_11_0",
        ),
    ],
)
@pytest.mark.parametrize(
    ("options", "co2"), [pytest.param(PID_PRESETS, "1200", id="presets")]
)
@pytest.mark.usefixtures("init_integration")
async def test_restore_data_is_stored_as_before(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    pid: tuple[str, bool, str],
    preset_mode: str,
    stored: dict[str, Any],
) -> None:
    """The climate stores its regime and preset as 2026.12.1 stored them; a guard.

    running_pid also pins that core stores the data before
    async_will_remove_from_hass.
    """
    assert (pid_state(hass), current_preset(hass)) == (pid, preset_mode)

    assert await hass.config_entries.async_unload(config_entry.entry_id)

    last = restore_state.async_get(hass).async_get_stored_state(CLIMATE_4S)
    assert json.dumps(last.extra_data.as_dict(), sort_keys=True) == json.dumps(
        stored, sort_keys=True
    )


@pytest.mark.parametrize(
    ("account", "restore_data", "pid", "preset_mode", "calls"),
    [
        pytest.param(
            powered_off(default_account()),
            restored_climate(HVACMode.OFF, HELD_PID),
            HELD,
            "none",
            [],
            id="off",
        ),
        pytest.param(
            powered_off(default_account()),
            restored_climate(HVACMode.OFF, HELD_ECO),
            HELD,
            "eco",
            [],
            id="preset_off",
        ),
        pytest.param(
            without_power(default_account()),
            restored_climate(HVACMode.OFF, HELD_PID),
            HELD,
            "none",
            [],
            id="unknown",
        ),
        pytest.param(
            powered_off(default_account()),
            restored_climate(
                HVACMode.OFF,
                {
                    "pid_active": True,
                    "preset_mode": "eco",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            ),
            RUNNING,
            "eco",
            [command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 2))],
            id="stored_by_2026_11_0",
        ),
    ],
)
@pytest.mark.parametrize(
    ("options", "co2"), [pytest.param(PID_PRESETS, "1200", id="presets")]
)
@pytest.mark.usefixtures("init_integration")
async def test_restore_held_pid(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    pid: tuple[str, bool, str],
    preset_mode: str,
    calls: list[tuple[str, Any]],
) -> None:
    """Held PID outlives a restart; stored_by_2026_11_0 is a guard."""
    assert (pid_state(hass), cloud.calls) == (pid, calls)
    assert current_preset(hass) == preset_mode


@pytest.mark.parametrize(
    ("options", "co2", "restore_data"),
    [
        pytest.param(
            PID_PRESETS,
            "1200",
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": True,
                    "preset_mode": "eco",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            ),
            id="presets",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_restore_pid_preset_keeps_its_limits(cloud: FakeTionCloud) -> None:
    """A restored PID preset keeps PID within the preset's limits."""
    assert cloud.calls == [command_call(BREEZER_4S, (140, DPKind.INT, 2))]


@pytest.mark.parametrize(
    ("account", "options", "restore_data"),
    [
        pytest.param(
            set_values(
                default_account(), BREEZER_4S, dps(PROFILE_4S, fan_speed_level=1)
            ),
            PRESETS,
            restored_climate(
                HVACMode.HEAT,
                {
                    "pid_active": False,
                    "preset_mode": "sleep",
                    "preset_baseline": {"type": "local_pid"},
                },
            ),
            id="without_pid",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_restore_drops_a_pid_baseline_once_pid_is_gone(
    hass: HomeAssistant,
) -> None:
    """A preset that would return to PID is not restored when PID is gone."""
    assert current_preset(hass) == "none"


@pytest.mark.parametrize(
    ("options", "co2", "restore_data"),
    [
        pytest.param(
            PID_PRESETS, "1200", restored_climate(HVACMode.OFF, HELD_ECO), id="presets"
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_breezer_turned_on_during_the_restart(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The speed shows; turning on here starts PID within the preset's limits."""
    assert (pid_state(hass), current_preset(hass), cloud.calls) == (THREE, "none", [])

    await take_steps(hass, "on")

    assert (pid_state(hass), current_preset(hass)) == (RUNNING, "eco")
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 2


@pytest.mark.parametrize(
    "restore_data",
    [
        pytest.param(
            restored_climate(HVACMode.OFF, {"pid_active": True}), id="running"
        ),
        pytest.param(restored_climate(HVACMode.OFF, HELD_PID), id="held"),
    ],
)
@pytest.mark.parametrize(
    ("account", "options", "co2"),
    [pytest.param(powered_off(AUTO_ON), PID_PRESETS, "1200", id="room_auto")],
)
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_turned_on_during_the_restart(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode wins over PID, running or held."""
    assert (pid_state(hass), cloud.calls) == (("auto", False, "inactive"), [])

    push_room_auto(cloud, enabled=False)

    assert pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
async def test_unconfirmed_off_outlives_a_reload(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """The breezer obeyed, and Home Assistant learns it only after the reload."""
    hass.states.async_set(PID_SENSOR, "1200")
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
        await take_steps(hass, "pid")
        cloud.command_error = TionConnectionError("down")
        with pytest.raises(HomeAssistantError):
            await take_steps(hass, "off")
        await hass.config_entries.async_unload(config_entry.entry_id)
        reloaded = FakeTionCloud(powered_off(replace(cloud.account, connected=True)))

        await setup_entry(hass, config_entry, reloaded, auth)

    assert (pid_state(hass), reloaded.calls) == (HELD, [])


@pytest.mark.parametrize(
    ("account", "options", "restore_data"),
    [
        pytest.param(
            powered_off(default_account()),
            {},
            restored_climate(HVACMode.OFF, HELD_PID),
            id="no_pid",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_restore_held_pid_once_pid_is_gone(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Removing local PID while it is held leaves the breezer off."""
    attributes = climate_attributes(hass, BREEZER_4S)
    assert attributes[ClimateEntityStateAttribute.FAN_MODE] == "3"
    assert cloud.calls == []


@pytest.mark.parametrize(
    ("options", "restore_data"),
    [
        pytest.param(
            pid_options(),
            restored_climate(
                HVACMode.HEAT,
                {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            ),
            id="pid",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_restored_local_pid_waits_for_its_sensor(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After a restart PID keeps waiting for a sensor that loads later."""
    attributes = climate_attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_status"],
    ) == (
        "local_pid",
        "paused_sensor_unavailable",
    )

    hass.states.async_set(PID_SENSOR, "1200")
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    attributes = climate_attributes(hass, BREEZER_4S)
    assert (attributes["pid_status"], attributes["speed"]) == ("running", 6)


@pytest.mark.parametrize(
    ("steps", "pid", "preset_mode"),
    [
        pytest.param(["eco"], RUNNING, "eco", id="running"),
        pytest.param(["eco", "off"], HELD, "eco", id="held"),
        pytest.param(["auto", "off"], ("auto", False, "inactive"), "none", id="auto"),
        pytest.param(["sleep", "off"], ("1", False, "inactive"), "sleep", id="sleep"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
async def test_regime_survives_a_reload(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    steps: list[str],
    pid: tuple[str, bool, str],
    preset_mode: str,
) -> None:
    """Saving options reloads the entry; the regime and the preset carry over.

    The running case is a guard.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
        await take_steps(hass, *steps)
        # The stopped fake stays disconnected; the reload gets a new cloud.
        reloaded = FakeTionCloud(replace(cloud.account, connected=True))

        with patch(
            "custom_components.tion.async_create_cloud",
            return_value=(auth, reloaded),
        ):
            assert await hass.config_entries.async_reload(config_entry.entry_id)
            await hass.async_block_till_done()

    assert (pid_state(hass), current_preset(hass)) == (pid, preset_mode)


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
async def test_renamed_climate_survives_a_reload(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """The restore data follows the new entity_id, so PID runs again; a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
        await take_steps(hass, "pid")
        er.async_get(hass).async_update_entity(
            CLIMATE_4S, new_entity_id=RENAMED_CLIMATE
        )
        await hass.async_block_till_done()
        # The stopped fake stays disconnected; the reload gets a new cloud.
        reloaded = FakeTionCloud(replace(cloud.account, connected=True))

        with patch(
            "custom_components.tion.async_create_cloud",
            return_value=(auth, reloaded),
        ):
            assert await hass.config_entries.async_reload(config_entry.entry_id)
            await hass.async_block_till_done()

    assert pid_state(hass) == RUNNING
