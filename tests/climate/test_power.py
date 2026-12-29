"""Tests for the power, local PID and the room's auto mode of the climate entity."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext as does_not_raise
from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.tion.api import TionConnectionError
from custom_components.tion.api.datapoints import DPKind
from homeassistant.components.climate import (
    ClimateEntityCapabilityAttribute,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from ..api.payloads import PROFILE_3S, PROFILE_4S  # noqa: TID251, TID252
from ..common import PID_SENSOR, pid_options  # noqa: TID251, TID252
from ..fake_cloud import (  # noqa: TID251, TID252
    BEDROOM_ID,
    BREEZER_3S,
    BREEZER_4S,
    MAGICAIR,
    FakeTionCloud,
    default_account,
    dps,
    replace_device,
    set_room_auto,
    set_values,
)
from .common import (  # noqa: TID251
    AUTO_ON,
    CLIMATE_4S,
    ENTER_ROOM_AUTO,
    HELD,
    HELD_PID,
    LEAVE_ROOM_AUTO,
    OFF,
    ON,
    PID_PRESETS,
    PID_PRESETS_MAY_TURN_OFF,
    RUNNING,
    THREE,
    _attributes,
    _call,
    _command,
    _fan_mode,
    _off,
    _pid_state,
    _power_unknown,
    _preset_mode,
    _restored,
    _room_auto,
    _shown,
    _stopped_by_the_room_auto,
    _take,
)

TWO_IN_A_ROOM = replace_device(AUTO_ON, BREEZER_3S, room_id=BEDROOM_ID)
PID_MAY_TURN_OFF = pytest.mark.parametrize(
    "options", [pytest.param(pid_options(pid_min_speed=0), id="may_turn_off")]
)
FOUR = ("4", False, "inactive")
ROOM_AUTO_WAITS = ("auto", False, "inactive")
PRESET_OF = {"pid": "none", "eco": "eco"}


def _room_auto_on(cloud: FakeTionCloud) -> bool:
    room = cloud.account.room(BEDROOM_ID)
    assert room is not None and room.auto is not None
    return room.auto.enabled


async def _on_in_ha(hass: HomeAssistant) -> None:
    await _call(hass, ClimateService.TURN_ON, BREEZER_4S)


async def _heat_in_ha(hass: HomeAssistant) -> None:
    await _call(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
    )


async def _hvac_mode_off(hass: HomeAssistant) -> None:
    await _call(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
    )


async def _toggle(hass: HomeAssistant) -> None:
    await _call(hass, ClimateService.TOGGLE, BREEZER_4S)


async def _temperature_and_mode(hass: HomeAssistant, hvac_mode: HVACMode) -> None:
    await _call(
        hass,
        ClimateService.SET_TEMPERATURE,
        BREEZER_4S,
        **{ATTR_TEMPERATURE: 20, ClimateServiceArgument.HVAC_MODE: hvac_mode},
    )
    await hass.async_block_till_done()


async def _pid_interval_passes(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.mark.parametrize("account", [pytest.param(AUTO_ON, id="room_auto_on")])
@pytest.mark.usefixtures("init_integration")
async def test_turn_off_stops_when_leaving_auto_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """If the room's auto mode cannot be left, the breezer is not touched."""
    cloud.auto_control_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)

    assert cloud.calls == [LEAVE_ROOM_AUTO]
    assert hass.states.get(CLIMATE_4S).state == "heat"


@pytest.mark.parametrize("account", [pytest.param(AUTO_ON, id="room_auto_on")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_removed_in_the_app(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Without the room's auto mode the fan shows the breezer's own speed."""
    cloud.push(set_room_auto(cloud.account, BEDROOM_ID, None))
    await hass.async_block_till_done()

    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityCapabilityAttribute.FAN_MODES],
        attributes[ClimateEntityStateAttribute.FAN_MODE],
    ) == (
        ["1", "2", "3", "4", "5", "6"],
        "3",
    )


@pytest.mark.parametrize(
    ("options", "fan_modes"),
    [
        pytest.param({}, ["auto", "1", "2", "3", "4", "5", "6"], id="without_pid"),
        pytest.param(
            pid_options(),
            ["auto", "local_pid", "1", "2", "3", "4", "5", "6"],
            id="with_pid",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_fan_mode_offered(
    hass: HomeAssistant, fan_modes: list[str]
) -> None:
    """Local PID is a fan mode of breezers that have it set up."""
    assert (
        _attributes(hass, BREEZER_4S)[ClimateEntityCapabilityAttribute.FAN_MODES]
        == fan_modes
    )


@pytest.mark.parametrize(
    ("account", "options"),
    [pytest.param(AUTO_ON, pid_options(), id="room_auto_on")],
)
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_fan_mode(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    """Picking local PID leaves the room's auto mode, then PID sets the speed."""
    hass.states.async_set(PID_SENSOR, "1200")

    await _fan_mode(hass, "local_pid")

    assert cloud.calls == [LEAVE_ROOM_AUTO, _command(BREEZER_4S, (140, DPKind.INT, 6))]
    assert _pid_state(hass) == RUNNING


@pytest.mark.parametrize(
    ("service", "data", "calls", "fan_mode"),
    [
        pytest.param(
            ClimateService.SET_FAN_MODE,
            {ClimateServiceArgument.FAN_MODE: "2"},
            [_command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 2))],
            "2",
            id="speed",
        ),
        pytest.param(
            ClimateService.SET_FAN_MODE,
            {ClimateServiceArgument.FAN_MODE: "auto"},
            [ENTER_ROOM_AUTO],
            "auto",
            id="room_auto",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_leaving_local_pid_stops_it(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    service: str,
    data: dict[str, Any],
    calls: list[tuple[str, Any]],
    fan_mode: str,
) -> None:
    """Another fan mode stops local PID."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")

    await _call(hass, service, BREEZER_4S, **data)

    assert cloud.calls == calls
    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
    ) == (fan_mode, False)


@pytest.mark.parametrize(
    "turn_on",
    [
        pytest.param(_on_in_ha, id="turn_on"),
        pytest.param(_heat_in_ha, id="hvac_mode"),
        pytest.param(_toggle, id="toggle"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_is_held_while_the_breezer_is_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    turn_on: Callable[[HomeAssistant], Awaitable[None]],
) -> None:
    """Turning off stops PID but keeps it picked, turning on starts it at once."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")

    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF])

    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)
    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF])

    await turn_on(hass)
    await hass.async_block_till_done()
    assert _pid_state(hass) == RUNNING
    assert _attributes(hass, BREEZER_4S)["speed"] == 6


@pytest.mark.parametrize("pick", ["pid", "eco"])
@pytest.mark.parametrize(
    ("changes", "speed"),
    [
        pytest.param({"on_off": True}, "3", id="on"),
        pytest.param({"on_off": True, "fan_speed_level": 2}, "2", id="on_with_speed"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_in_the_app_ends_held_pid(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    pick: str,
    changes: dict[str, Any],
    speed: str,
) -> None:
    """The breezer runs as set in the app, and PID does not come back."""
    hass.states.async_set(PID_SENSOR, "860")
    await _take(hass, pick, "off")
    cloud.push(
        set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=3))
    )
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, **changes))
    assert (_pid_state(hass), _preset_mode(hass)) == (
        (speed, False, "inactive"),
        "none",
    )

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, on_off=False))
    assert hass.states.get(CLIMATE_4S).state == "off"
    assert (_pid_state(hass), _preset_mode(hass)) == (
        (speed, False, "inactive"),
        "none",
    )


@pytest.mark.parametrize("pick", ["pid", "eco"])
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_breezer_seen_on_while_pid_is_held(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    pick: str,
) -> None:
    """A stale report or the remote: the speed shows, PID neither starts nor goes."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, pick, "off")
    cloud.calls.clear()

    cloud.push(
        set_values(
            cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=True, fan_speed_level=3)
        )
    )
    await _pid_interval_passes(hass, freezer)
    assert (_pid_state(hass), _preset_mode(hass)) == (THREE, "none")

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])
    assert cloud.calls == []

    await _take(hass, "on")
    assert (_pid_state(hass), _preset_mode(hass)) == (RUNNING, PRESET_OF[pick])


@pytest.mark.parametrize("offline", [BREEZER_4S, MAGICAIR], ids=["breezer", "gateway"])
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_held_pid_outlives_an_offline_breezer(
    hass: HomeAssistant, cloud: FakeTionCloud, offline: str
) -> None:
    """The breezer comes back off, and PID is still picked."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "pid", "off")
    cloud.calls.clear()

    cloud.push(replace_device(cloud.account, offline, is_online=False))
    assert hass.states.get(CLIMATE_4S).state == STATE_UNAVAILABLE
    cloud.push(replace_device(cloud.account, offline, is_online=True))

    assert (_pid_state(hass), cloud.calls) == (HELD, [])


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_another_breezer_turned_on_in_the_app(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The app's command concerns only the breezer it was sent to."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "pid", "off")

    cloud.app_command(BREEZER_3S, dps(PROFILE_3S, on_off=True))

    assert _pid_state(hass) == HELD


@pytest.mark.parametrize(
    "turn_off",
    [
        pytest.param(_hvac_mode_off, id="hvac_mode"),
        pytest.param(_toggle, id="toggle"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_every_way_of_turning_off_holds_pid(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    turn_off: Callable[[HomeAssistant], Awaitable[None]],
) -> None:
    """The mode "off" and toggling do what turning off does."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")

    await turn_off(hass)

    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF])


@pytest.mark.parametrize(
    ("account", "options"), [pytest.param(AUTO_ON, pid_options(), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_turning_off_while_pid_is_being_picked(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID picked during the wait for the room's auto mode is held too."""
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.hold = asyncio.Event()
    pick = asyncio.create_task(_fan_mode(hass, "local_pid"))
    await asyncio.sleep(0)
    off = asyncio.create_task(_call(hass, ClimateService.TURN_OFF, BREEZER_4S))
    await asyncio.sleep(0)

    cloud.hold.set()
    await asyncio.gather(pick, off)
    await hass.async_block_till_done()

    assert _pid_state(hass) == HELD
    assert cloud.calls[-1] == OFF


@pytest.mark.parametrize(
    ("account", "options"), [pytest.param(AUTO_ON, pid_options(), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_speed_pressed_while_pid_is_being_picked(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The later press has the last word."""
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.hold = asyncio.Event()
    pick = asyncio.create_task(_fan_mode(hass, "local_pid"))
    await asyncio.sleep(0)
    speed = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)

    cloud.hold.set()
    await asyncio.gather(pick, speed)
    await hass.async_block_till_done()

    assert _pid_state(hass) == FOUR


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_other_settings_keep_pid_held(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Preparing a breezer that is off does not start PID."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _fan_mode(hass, "local_pid")
    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    cloud.calls.clear()

    await _call(
        hass, ClimateService.SET_TEMPERATURE, BREEZER_4S, **{ATTR_TEMPERATURE: 20}
    )
    await _call(
        hass,
        ClimateService.SET_SWING_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.SWING_MODE: "inside"},
    )
    await hass.async_block_till_done()

    assert _pid_state(hass) == HELD
    assert cloud.calls == [
        _command(BREEZER_4S, (130, DPKind.INT, 200)),
        _command(BREEZER_4S, (195, DPKind.INT, 1)),
    ]


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_without_the_co2_sensor(hass: HomeAssistant) -> None:
    """PID is picked and says what it waits for."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")
    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    assert _pid_state(hass) == HELD
    hass.states.async_set(PID_SENSOR, "unavailable")

    await _call(hass, ClimateService.TURN_ON, BREEZER_4S)
    await hass.async_block_till_done()

    assert _pid_state(hass) == ("local_pid", True, "paused_sensor_unavailable")


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_off_a_breezer_pid_has_turned_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """After PID's own off PID runs on; turning off sends the command and holds it."""
    hass.states.async_set(PID_SENSOR, "400")
    await _fan_mode(hass, "local_pid")
    assert _pid_state(hass) == RUNNING

    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)

    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF, OFF])


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_in_fresh_air(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """PID may turn the breezer off again at once, and runs on."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")
    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    hass.states.async_set(PID_SENSOR, "400")

    await _call(hass, ClimateService.TURN_ON, BREEZER_4S)
    await hass.async_block_till_done()
    assert _pid_state(hass) == RUNNING
    assert _shown(hass) == ("heat", "idle", "local_pid", 0)

    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)
    assert _attributes(hass, BREEZER_4S)["speed"] == 6


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_breezer_turned_off_elsewhere_is_turned_back_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """Only turning off in Home Assistant stops PID; a guard."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    await _pid_interval_passes(hass, freezer)

    assert cloud.calls == [ON]
    assert _pid_state(hass) == RUNNING


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_from_the_app_takes_the_breezer_from_held_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID does not come back after the room's auto mode."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")
    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    assert _pid_state(hass) == HELD

    _room_auto(cloud, enabled=True)
    assert _pid_state(hass) == ("auto", False, "inactive")

    _room_auto(cloud, enabled=False)
    assert _pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_from_the_app_wins_over_local_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode turned on elsewhere takes the breezer from PID."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")

    _room_auto(cloud, enabled=True)
    await hass.async_block_till_done()

    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
    ) == ("auto", False)


@pytest.mark.parametrize(
    "before",
    [pytest.param(["pid", "off"], id="held"), pytest.param(["off"], id="speed")],
)
@pytest.mark.parametrize("step", ["pid", "eco"])
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_picking_pid_for_a_breezer_that_is_off(
    hass: HomeAssistant, cloud: FakeTionCloud, before: list[str], step: str
) -> None:
    """PID waits for the breezer to be turned on."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, *before)
    cloud.calls.clear()

    await _take(hass, step)
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[step])
    assert cloud.calls == []

    await _take(hass, "on")
    assert (_pid_state(hass), _preset_mode(hass)) == (RUNNING, PRESET_OF[step])


@pytest.mark.parametrize(
    ("steps", "change", "pid", "preset_mode"),
    [
        pytest.param(["pid"], "4", RUNNING, "none", id="pid_speed"),
        pytest.param(["pid"], "auto", RUNNING, "none", id="pid_auto"),
        pytest.param(["pid"], "sleep", RUNNING, "none", id="pid_sleep"),
        pytest.param(["eco"], "4", RUNNING, "eco", id="eco_speed"),
        pytest.param(["eco"], "sleep", RUNNING, "eco", id="eco_sleep"),
        pytest.param(["eco"], "none", RUNNING, "eco", id="eco_none"),
        pytest.param(["pid", "off"], "sleep", HELD, "none", id="held_sleep"),
        pytest.param(["pid", "off"], "4", HELD, "none", id="held_speed"),
        pytest.param(["eco", "off"], "4", HELD, "eco", id="held_eco_speed"),
        pytest.param(["eco", "off"], "none", HELD, "eco", id="held_eco_none"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_change_keeps_pid(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    steps: list[str],
    change: str,
    pid: tuple[str, bool, str],
    preset_mode: str,
) -> None:
    """The breezer did not take the new regime, so the old one stays."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, *steps)
    speed = _attributes(hass, BREEZER_4S)["speed"]
    cloud.command_error = TionConnectionError("down")
    cloud.auto_control_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _take(hass, change)
    cloud.push(cloud.account)
    await hass.async_block_till_done()

    assert (_pid_state(hass), _preset_mode(hass)) == (pid, preset_mode)
    assert _attributes(hass, BREEZER_4S)["speed"] == speed


@pytest.mark.parametrize(
    ("pick", "change", "error", "outcome"),
    [
        pytest.param("eco", "off", None, does_not_raise(), id="eco_off"),
        pytest.param(
            "pid",
            "4",
            TionConnectionError("down"),
            pytest.raises(HomeAssistantError),
            id="pid_speed_fails",
        ),
        pytest.param(
            "eco",
            "4",
            TionConnectionError("down"),
            pytest.raises(HomeAssistantError),
            id="eco_speed_fails",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_turned_on_in_the_app_during_a_change(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    pick: str,
    change: str,
    error: TionConnectionError | None,
    outcome: AbstractContextManager[object],
) -> None:
    """The room's auto mode has the breezer once the change ends."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, pick)
    cloud.hold = asyncio.Event()
    cloud.command_error = error
    pressed = asyncio.create_task(_take(hass, change))
    await asyncio.sleep(0)

    _room_auto(cloud, enabled=True)
    cloud.hold.set()
    with outcome:
        await pressed

    assert (_pid_state(hass), _preset_mode(hass)) == (
        ("auto", False, "inactive"),
        "none",
    )


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_turning_off_during_a_change_that_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The off waits for the change to fail, and stops the PID it brings back."""
    hass.states.async_set(PID_SENSOR, "860")
    await _take(hass, "pid")
    cloud.hold = asyncio.Event()
    cloud.command_error = TionConnectionError("lost")
    change = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)
    cloud.command_error = None
    off = asyncio.create_task(_call(hass, ClimateService.TURN_OFF, BREEZER_4S))
    await asyncio.sleep(0)

    cloud.hold.set()
    with pytest.raises(HomeAssistantError):
        await change
    await off
    await hass.async_block_till_done()

    assert (_pid_state(hass), cloud.calls) == (
        HELD,
        [_command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 4)), OFF],
    )


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_unloading_during_a_change(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
) -> None:
    """A change that fails after the unload does not restart PID; a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "pid")
    pid = config_entry.runtime_data.pid
    cloud.hold = asyncio.Event()
    cloud.command_error = TionConnectionError("lost")
    change = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)
    cloud.command_error = None
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    cloud.calls.clear()
    # A PID that came back would have a new speed to send.
    hass.states.async_set(PID_SENSOR, "860")

    cloud.hold.set()
    with pytest.raises(HomeAssistantError):
        await change
    await _pid_interval_passes(hass, freezer)

    assert not pid.is_active(BREEZER_4S)
    assert cloud.calls == []


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_fan_mode_does_not_flicker(hass: HomeAssistant) -> None:
    """Turning off and on writes no state in which PID is not picked."""
    hass.states.async_set(PID_SENSOR, "860")
    await _take(hass, "pid")
    states = async_capture_events(hass, EVENT_STATE_CHANGED)

    await _take(hass, "off", "on")

    fan_modes = {
        event.data["new_state"].attributes[ClimateEntityStateAttribute.FAN_MODE]
        for event in states
        if event.data["entity_id"] == CLIMATE_4S
    }
    assert fan_modes == {"local_pid"}


@pytest.mark.parametrize(
    "restore_data",
    [
        pytest.param(_restored("off", HELD_PID), id="held"),
        pytest.param(_restored("off", {**HELD_PID, "held": None}), id="not_held"),
    ],
)
@pytest.mark.parametrize("pick", ["pid", "eco"])
@pytest.mark.parametrize(
    ("account", "options", "co2"),
    [
        pytest.param(
            _power_unknown(default_account()), PID_PRESETS, "1200", id="unknown"
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_picking_pid_while_the_power_is_unknown(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    pick: str,
) -> None:
    """Picked PID waits until the breezer is known to be on; held is a guard."""
    await _take(hass, pick)
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    await _pid_interval_passes(hass, freezer)
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])
    assert cloud.calls == []


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"fan_speed_level": 2}, id="speed"),
        pytest.param({"target_temperature": 200}, id="temperature"),
        pytest.param({"on_off": False}, id="off"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_other_commands_of_the_app_keep_pid_held(
    hass: HomeAssistant, cloud: FakeTionCloud, values: dict[str, Any]
) -> None:
    """Only turning on in the app ends the wait."""
    hass.states.async_set(PID_SENSOR, "860")
    await _take(hass, "eco", "off")

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, **values))

    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, "eco")


@pytest.mark.parametrize(
    ("pick", "speed"),
    [pytest.param("pid", 6, id="pid"), pytest.param("eco", 2, id="eco")],
)
@PID_PRESETS_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_picking_pid_again_over_a_breezer_pid_has_turned_off(
    hass: HomeAssistant, pick: str, speed: int
) -> None:
    """PID runs on: it turned the breezer off, not the user."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid")
    assert _shown(hass) == ("heat", "idle", "local_pid", 0)
    hass.states.async_set(PID_SENSOR, "1200")

    await _take(hass, pick)

    assert _pid_state(hass) == RUNNING
    assert _attributes(hass, BREEZER_4S)["speed"] == speed


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_cancelled_change_keeps_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """An automation stopped in the middle of a change leaves PID running."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "eco")
    cloud.hold = asyncio.Event()
    change = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)

    change.cancel()
    with pytest.raises(asyncio.CancelledError):
        await change

    assert (_pid_state(hass), _preset_mode(hass)) == (RUNNING, "eco")


@pytest.mark.parametrize(
    ("steps", "power", "pid", "preset_mode"),
    [
        pytest.param(["eco", "4", "eco"], "heat", RUNNING, "eco", id="preset_again"),
        pytest.param(
            ["pid", "sleep", "off"],
            "off",
            ("1", False, "inactive"),
            "sleep",
            id="sleep_off",
        ),
        pytest.param(
            ["pid", "4", "off", "on"], "heat", FOUR, "none", id="speed_off_on"
        ),
        pytest.param(
            ["pid", "sleep", "sleep", "none"], "heat", RUNNING, "none", id="twice_none"
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_changes_pressed_at_once(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    steps: list[str],
    power: str,
    pid: tuple[str | None, bool, str],
    preset_mode: str,
) -> None:
    """Each waits for the one before; all but twice_none and sleep_off are a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, steps[0])
    cloud.hold = asyncio.Event()
    pressed = []
    for step in steps[1:]:
        pressed.append(asyncio.create_task(_take(hass, step)))
        await asyncio.sleep(0)
    cloud.hold.set()
    await asyncio.gather(*pressed)

    assert hass.states.get(CLIMATE_4S).state == power
    assert (_pid_state(hass), _preset_mode(hass)) == (pid, preset_mode)


@pytest.mark.parametrize(
    ("account", "options"),
    [pytest.param(_off(AUTO_ON), pid_options(), id="room_auto")],
)
@pytest.mark.usefixtures("init_integration")
async def test_picking_pid_after_the_room_auto_turned_the_breezer_off(
    hass: HomeAssistant,
) -> None:
    """The cloud turned the breezer off, not the user, so PID starts; a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    assert _pid_state(hass) == ("auto", False, "inactive")

    await _take(hass, "pid")

    assert _pid_state(hass) == RUNNING
    assert hass.states.get(CLIMATE_4S).state == "heat"


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_setting_the_temperature_and_the_mode_at_once(
    hass: HomeAssistant,
) -> None:
    """The mode given with a temperature holds and starts PID too."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "pid")

    await _temperature_and_mode(hass, HVACMode.OFF)
    assert _pid_state(hass) == HELD

    await _temperature_and_mode(hass, HVACMode.HEAT)
    assert _pid_state(hass) == RUNNING


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_pid_that_stops_the_fan_leaves_the_climate_on(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Speed 0 is PID's business: only the user turns the climate off."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid")
    assert cloud.calls == [OFF]
    assert _shown(hass) == ("heat", "idle", "local_pid", 0)
    cloud.calls.clear()

    await _call(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
    )
    await hass.async_block_till_done()
    assert cloud.calls == [_command(BREEZER_4S, (84, DPKind.INT, 1))]
    assert _shown(hass) == ("fan_only", "idle", "local_pid", 0)

    await _take(hass, "off")
    assert _shown(hass)[:2] == ("off", "off")
    assert _pid_state(hass) == HELD


@pytest.mark.parametrize("account", [pytest.param(_off(AUTO_ON), id="room_auto")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_that_stops_the_fan_leaves_the_climate_on(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode may keep the fan still, and turning on leaves it so."""
    assert _shown(hass) == ("heat", "idle", "auto", 0)

    await _take(hass, "on")
    assert cloud.calls == []

    await _call(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
    )
    await hass.async_block_till_done()
    assert cloud.calls == [_command(BREEZER_4S, (84, DPKind.INT, 1))]
    assert _shown(hass) == ("fan_only", "idle", "auto", 0)


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_speed_over_a_fan_stopped_by_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The climate is on, so the breezer runs at the picked speed."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid")
    cloud.calls.clear()

    await _take(hass, "4")

    assert cloud.calls == [
        _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 4))
    ]
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _pid_state(hass) == FOUR


@pytest.mark.parametrize("account", [pytest.param(_off(AUTO_ON), id="room_auto")])
@pytest.mark.usefixtures("init_integration")
async def test_speed_over_a_fan_stopped_by_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The climate is on, so the breezer runs at the picked speed."""
    await _take(hass, "4")

    assert cloud.calls == [
        LEAVE_ROOM_AUTO,
        _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 4)),
    ]
    assert hass.states.get(CLIMATE_4S).state == "heat"


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_lets_pid_step_at_once(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The climate is on already; PID does not wait for its interval."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid")
    cloud.calls.clear()
    hass.states.async_set(PID_SENSOR, "1200")

    await _take(hass, "on")

    assert cloud.calls == [
        _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 6))
    ]


@pytest.mark.parametrize(
    ("steps", "fan_mode", "preset_mode", "speed"),
    [
        pytest.param(["off"], "3", "none", 3, id="speed"),
        pytest.param(["auto", "off"], "auto", "none", 3, id="auto"),
        pytest.param(["pid", "off"], "local_pid", "none", 6, id="pid"),
        pytest.param(["eco", "off"], "local_pid", "eco", 2, id="eco"),
        pytest.param(["sleep", "off"], "1", "sleep", 1, id="sleep"),
        pytest.param(["off", "4"], "4", "none", 4, id="off_speed"),
        pytest.param(["off", "auto"], "auto", "none", 3, id="off_auto"),
        pytest.param(["off", "sleep"], "1", "sleep", 1, id="off_sleep"),
        pytest.param(["off", "sleep", "none"], "3", "none", 3, id="off_sleep_none"),
        pytest.param(
            ["off", "4", "sleep", "none"], "4", "none", 4, id="off_speed_sleep_none"
        ),
        pytest.param(
            ["pid", "off", "sleep", "none"],
            "local_pid",
            "none",
            6,
            id="held_sleep_none",
        ),
        pytest.param(
            ["pid", "sleep", "off", "none"], "local_pid", "none", 6, id="pid_sleep_none"
        ),
        pytest.param(["sleep", "off", "none"], "3", "none", 3, id="sleep_none"),
        pytest.param(["auto", "off", "4"], "4", "none", 4, id="auto_off_speed"),
        pytest.param(["pid", "off", "auto"], "auto", "none", 6, id="held_auto"),
        pytest.param(["auto", "off", "pid"], "local_pid", "none", 6, id="auto_off_pid"),
        pytest.param(
            ["auto", "off", "eco", "none"], "3", "none", 3, id="auto_eco_none"
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_regime_is_kept_while_the_breezer_is_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    steps: list[str],
    fan_mode: str,
    preset_mode: str,
    speed: int,
) -> None:
    """The regime shows while the breezer is off and runs once it is on.

    pid, eco, held_sleep_none and auto_off_pid are a guard.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, *steps)
    await _pid_interval_passes(hass, freezer)

    assert _shown(hass) == ("off", "off", fan_mode, 0)
    assert _preset_mode(hass) == preset_mode
    assert not _room_auto_on(cloud)

    await _take(hass, "on")

    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _shown(hass)[2:] == (fan_mode, speed)
    assert _preset_mode(hass) == preset_mode


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_auto_waits_while_the_breezer_is_off(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Turning on here brings the room's auto mode back; in the app it does not."""
    await _take(hass, "auto")
    cloud.calls.clear()

    await _take(hass, "off")
    assert cloud.calls == [LEAVE_ROOM_AUTO, OFF]
    cloud.calls.clear()

    await _take(hass, "on")
    assert cloud.calls == [ON, ENTER_ROOM_AUTO]

    await _take(hass, "off")
    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, on_off=True))
    assert _pid_state(hass) == THREE

    await _take(hass, "off", "on")
    assert _pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_waiting_auto_of_a_room_without_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The auto mode removed in the app has nothing to come back to."""
    await _take(hass, "auto", "off")
    assert _pid_state(hass) == ROOM_AUTO_WAITS
    cloud.push(set_room_auto(cloud.account, BEDROOM_ID, None))
    assert _pid_state(hass) == THREE
    cloud.calls.clear()

    await _take(hass, "on")

    assert cloud.calls == [ON]

    _room_auto(cloud, enabled=False)
    await _take(hass, "off")
    assert _pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_off_under_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The auto mode is left but 'off' fails: turning off again makes auto wait."""
    await _take(hass, "auto")
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _take(hass, "off")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _pid_state(hass) == THREE

    cloud.command_error = None
    await _take(hass, "off")

    assert hass.states.get(CLIMATE_4S).state == "off"
    assert _pid_state(hass) == ROOM_AUTO_WAITS


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_auto_waits_on_when_the_room_does_not_take_it(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The breezer is on, the auto mode is not: auto waits for the next turn-on."""
    await _take(hass, "auto", "off")
    cloud.auto_control_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _take(hass, "on")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _pid_state(hass) == THREE

    cloud.auto_control_error = None
    await _take(hass, "off")
    assert hass.states.get(CLIMATE_4S).state == "off"
    assert _pid_state(hass) == ROOM_AUTO_WAITS

    await _take(hass, "on")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _pid_state(hass) == ("auto", False, "inactive")


@pytest.mark.parametrize("change", ["4", "sleep", "on"])
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_change_keeps_waiting_auto(
    hass: HomeAssistant, cloud: FakeTionCloud, change: str
) -> None:
    """The breezer did not take the new regime, so auto still waits."""
    await _take(hass, "auto", "off")
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _take(hass, change)

    assert hass.states.get(CLIMATE_4S).state == "off"
    assert (_pid_state(hass), _preset_mode(hass)) == (ROOM_AUTO_WAITS, "none")


@pytest.mark.parametrize(
    ("pick", "speed"),
    [pytest.param("4", 4, id="speed"), pytest.param("sleep", 1, id="preset")],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_speed_picked_while_the_breezer_is_off(
    hass: HomeAssistant, cloud: FakeTionCloud, pick: str, speed: int
) -> None:
    """The breezer keeps the speed itself and stays off."""
    await _take(hass, "off")
    cloud.calls.clear()

    await _take(hass, pick)
    assert cloud.calls == [_command(BREEZER_4S, (140, DPKind.INT, speed))]
    assert _shown(hass) == ("off", "off", str(speed), 0)
    cloud.calls.clear()

    await _take(hass, "on")
    assert cloud.calls == [ON]
    assert _attributes(hass, BREEZER_4S)["speed"] == speed


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_while_pid_has_no_co2(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID that cannot step would not start the fan it has stopped; a guard."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid")
    hass.states.async_set(PID_SENSOR, STATE_UNAVAILABLE)
    cloud.calls.clear()

    await _take(hass, "on")

    assert cloud.calls == [ON]
    assert _attributes(hass, BREEZER_4S)["speed"] == 3


@pytest.mark.parametrize(
    ("account", "options", "co2", "restore_data"),
    [
        pytest.param(
            _power_unknown(default_account()),
            pid_options(),
            "1200",
            _restored(
                "heat",
                {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            ),
            id="unknown",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_while_the_power_is_unknown(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID cannot step without the power, so turning on is sent from here."""
    state = hass.states.get(CLIMATE_4S)
    assert state is not None
    assert state.state == STATE_UNKNOWN
    assert state.attributes.get(ClimateEntityStateAttribute.HVAC_ACTION) is None

    await _take(hass, "on")

    assert cloud.calls[0] == ON


@pytest.mark.parametrize("account", [pytest.param(TWO_IN_A_ROOM, id="two")])
@pytest.mark.usefixtures("init_integration")
async def test_waiting_auto_is_the_auto_of_the_whole_room(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Turned on again, a breezer brings the auto mode back to every breezer."""

    def fan_modes() -> list[str]:
        return [
            _attributes(hass, breezer)[ClimateEntityStateAttribute.FAN_MODE]
            for breezer in (BREEZER_4S, BREEZER_3S)
        ]

    assert fan_modes() == ["auto", "auto"]

    await _take(hass, "off")
    assert fan_modes() == ["auto", "2"]

    await _take(hass, "on")
    assert fan_modes() == ["auto", "auto"]


@pytest.mark.parametrize(
    ("steps", "fan_mode"),
    [
        pytest.param(["pid", "off"], "local_pid", id="pid"),
        pytest.param(["eco", "off"], "local_pid", id="eco"),
        pytest.param(["auto", "off"], "auto", id="auto"),
        pytest.param(["sleep", "off"], "1", id="sleep"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_scene_of_a_breezer_turned_off(
    hass: HomeAssistant, steps: list[str], fan_mode: str
) -> None:
    """The scene picks the regime again, but the breezer stays off.

    pid and eco are a guard.
    """
    assert await async_setup_component(hass, "scene", {})
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, *steps)
    await hass.services.async_call(
        "scene",
        "create",
        {"scene_id": "night", "snapshot_entities": [CLIMATE_4S]},
        blocking=True,
    )
    await _take(hass, "on", "4")

    await hass.services.async_call(
        "scene", "turn_on", {ATTR_ENTITY_ID: "scene.night"}, blocking=True
    )
    await hass.async_block_till_done()

    assert _shown(hass) == ("off", "off", fan_mode, 0)
    assert _preset_mode(hass) == "none"


@pytest.mark.parametrize(
    "account", [pytest.param(_stopped_by_the_room_auto(AUTO_ON), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_left_while_the_fan_stands(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The cloud leaves speed 0 behind; a 4S that is turned on then runs at 1."""
    assert _shown(hass) == ("heat", "idle", "auto", 0)

    _room_auto(cloud, enabled=False)
    await hass.async_block_till_done()

    assert _shown(hass) == ("off", "off", "1", 0)

    cloud.calls.clear()
    await _call(hass, ClimateService.TURN_ON, BREEZER_4S)

    assert cloud.calls == [ON]
