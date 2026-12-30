"""Tests for the power, local PID and the room's auto mode of the climate entity."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext as does_not_raise
from datetime import timedelta
from functools import partial
from itertools import pairwise
import logging
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.tion.api import (
    TionAccount,
    TionCommandError,
    TionConnectionError,
)
from custom_components.tion.api.datapoints import DPKind
from custom_components.tion.const import (
    CONF_CO2_SENSOR_ENTITY_ID,
    CONF_PID_BREEZERS,
    CONF_PID_ENABLED,
    CONF_PID_KI,
    DOMAIN,
)
from homeassistant.components.climate import (
    ClimateEntityCapabilityAttribute,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACMode,
)
from homeassistant.components.number import (
    DOMAIN as NUMBER_DOMAIN,
    NumberService,
    NumberServiceArgument,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ..api.payloads import PROFILE_3S, PROFILE_4S  # noqa: TID251, TID252
from ..common import PID_SENSOR, entity_id, pid_options  # noqa: TID251, TID252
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
    RENAMED_CLIMATE,
    RUNNING,
    THREE,
    call_climate,
    climate_attributes,
    command_call,
    current_preset,
    pid_state,
    powered_off,
    push_room_auto,
    restored_climate,
    set_fan_mode,
    shown_climate,
    stopped_by_the_room_auto,
    take_steps,
    without_power,
)

TWO_IN_A_ROOM = replace_device(AUTO_ON, BREEZER_3S, room_id=BEDROOM_ID)
PID_MAY_TURN_OFF = pytest.mark.parametrize(
    "options", [pytest.param(pid_options(pid_min_speed=0), id="may_turn_off")]
)
ON_AT_6 = command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 6))
FOUR = ("4", False, "inactive")
ROOM_AUTO_WAITS = ("auto", False, "inactive")
PRESET_OF = {"pid": "none", "eco": "eco"}
RENAMED_SENSOR = "sensor.living_room_co2"
OTHER_SENSOR = "sensor.other_co2"


def _room_auto_on(cloud: FakeTionCloud) -> bool:
    room = cloud.account.room(BEDROOM_ID)
    assert room is not None and room.auto is not None
    return room.auto.enabled


async def _on_in_ha(hass: HomeAssistant) -> None:
    await call_climate(hass, ClimateService.TURN_ON, BREEZER_4S)


async def _heat_in_ha(hass: HomeAssistant) -> None:
    await call_climate(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
    )


async def _hvac_mode_off(hass: HomeAssistant) -> None:
    await call_climate(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
    )


async def _toggle(hass: HomeAssistant) -> None:
    await call_climate(hass, ClimateService.TOGGLE, BREEZER_4S)


async def _temperature_and_mode(hass: HomeAssistant, hvac_mode: HVACMode) -> None:
    await call_climate(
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


async def _new_pid_target(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        NUMBER_DOMAIN,
        NumberService.SET_VALUE,
        {
            ATTR_ENTITY_ID: entity_id(
                hass, Platform.NUMBER, f"{BREEZER_4S}_external_target_co2"
            ),
            NumberServiceArgument.VALUE: 820,
        },
        blocking=True,
    )


async def _restart_pid(hass: HomeAssistant) -> None:
    await take_steps(hass, "off", "on")


async def _pick_pid_again(hass: HomeAssistant) -> None:
    await take_steps(hass, "pid")


def _without_speed(account: TionAccount) -> TionAccount:
    device = account.device(BREEZER_4S)
    assert device is not None
    (speed,) = dps(PROFILE_4S, fan_speed_level=1)
    return replace_device(
        account,
        BREEZER_4S,
        dps={code: value for code, value in device.dps.items() if code != speed},
    )


@pytest.mark.parametrize("account", [pytest.param(AUTO_ON, id="room_auto_on")])
@pytest.mark.usefixtures("init_integration")
async def test_turn_off_stops_when_leaving_auto_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """If the room's auto mode cannot be left, the breezer is not touched."""
    cloud.auto_control_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)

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

    attributes = climate_attributes(hass, BREEZER_4S)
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
        pytest.param(
            pid_options(**{CONF_PID_ENABLED: False}),
            ["auto", "1", "2", "3", "4", "5", "6"],
            id="disabled",
        ),
        pytest.param(
            pid_options(**{CONF_CO2_SENSOR_ENTITY_ID: None}),
            ["auto", "1", "2", "3", "4", "5", "6"],
            id="no_sensor",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_fan_mode_offered(
    hass: HomeAssistant, fan_modes: list[str]
) -> None:
    """Local PID is a fan mode of breezers that have it set up.

    disabled and no_sensor are a guard.
    """
    assert (
        climate_attributes(hass, BREEZER_4S)[ClimateEntityCapabilityAttribute.FAN_MODES]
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

    await set_fan_mode(hass, "local_pid")

    assert cloud.calls == [
        LEAVE_ROOM_AUTO,
        command_call(BREEZER_4S, (140, DPKind.INT, 6)),
    ]
    assert pid_state(hass) == RUNNING


@pytest.mark.parametrize(
    ("service", "data", "calls", "fan_mode"),
    [
        pytest.param(
            ClimateService.SET_FAN_MODE,
            {ClimateServiceArgument.FAN_MODE: "2"},
            [command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 2))],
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
    await set_fan_mode(hass, "local_pid")

    await call_climate(hass, service, BREEZER_4S, **data)

    assert cloud.calls == calls
    attributes = climate_attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
    ) == (fan_mode, False)


@pytest.mark.parametrize(
    ("account", "co2", "command_error", "status"),
    [
        pytest.param(
            default_account(),
            "abc",
            None,
            "paused_sensor_unavailable",
            id="sensor_not_a_number",
        ),
        pytest.param(
            default_account(),
            "inf",
            None,
            "paused_sensor_unavailable",
            id="sensor_infinite",
        ),
        pytest.param(
            _without_speed(default_account()),
            "1200",
            None,
            "paused_invalid_device_data",
            id="no_speed",
        ),
        pytest.param(
            default_account(),
            "1200",
            TionCommandError(1, "refused"),
            "send_failed",
            id="command_refused",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_status(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    command_error: TionCommandError | None,
    status: str,
) -> None:
    """PID runs on and tells why its step changed nothing; a guard."""
    cloud.command_error = command_error

    await set_fan_mode(hass, "local_pid")

    assert pid_state(hass) == ("local_pid", True, status)


def _pid_lines(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        message
        for name, record_level, message in caplog.record_tuples
        if name == "custom_components.tion.pid_manager" and record_level == level
    ]


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_send_failure_is_warned_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused command is warned once per streak of failed steps.

    The line names the model and the error type, not the breezer's id or the
    cloud's text. The fake's device is named after its model, so leaving out the
    name cannot be checked here.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.tion.pid_manager")
    send_failed = (
        "Local PID could not command a Breezer 4S (TionCommandError); "
        "it retries at its next step"
    )
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.command_error = TionCommandError(1, "refused")

    await set_fan_mode(hass, "local_pid")
    await _pid_interval_passes(hass, freezer)
    await _pid_interval_passes(hass, freezer)
    assert _pid_lines(caplog, logging.WARNING) == [send_failed]

    cloud.command_error = None
    await _pid_interval_passes(hass, freezer)
    assert pid_state(hass) == RUNNING
    # 860 ppm asks for speed 3 of the 4S, now at 6, so the next step sends.
    hass.states.async_set(PID_SENSOR, "860")
    cloud.command_error = TionCommandError(1, "refused")
    await _pid_interval_passes(hass, freezer)

    assert _pid_lines(caplog, logging.WARNING) == [send_failed, send_failed]


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_step_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A step writes what its speed comes from at the debug level.

    At 1200 ppm, target 800: P = 0.5 · 400 = 200 and the output 20 + 200 = 220 %,
    over 100 %, so the 4S runs at its top speed 6.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.tion.pid_manager")
    hass.states.async_set(PID_SENSOR, "1200")

    await set_fan_mode(hass, "local_pid")

    assert _pid_lines(caplog, logging.DEBUG) == [
        f"Local PID step of {BREEZER_4S}: CO2 1200 ppm, target 800 ppm, "
        "speed limits 1-6, P 200.0, I 0.0, D 0.0, output 220.0%, speed 6"
    ]


@pytest.mark.parametrize(
    "offline",
    [
        pytest.param(BREEZER_4S, id="breezer_offline"),
        pytest.param(MAGICAIR, id="gateway_offline"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_pauses_while_the_breezer_is_offline(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    offline: str,
) -> None:
    """PID sends nothing while the breezer or its gateway is offline; a guard."""
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")
    cloud.push(replace_device(cloud.account, offline, is_online=False))
    hass.states.async_set(PID_SENSOR, "1200")

    await _pid_interval_passes(hass, freezer)
    assert cloud.calls == []

    cloud.push(replace_device(cloud.account, offline, is_online=True))
    await _pid_interval_passes(hass, freezer)
    assert cloud.calls == [command_call(BREEZER_4S, (140, DPKind.INT, 6))]


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_skips_a_step_while_the_previous_waits(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """A step that comes while a command of PID waits is skipped, not queued.

    A guard. At 900 ppm PID wants speed 4, neither the 3 the 4S reports during the
    wait nor the 6 it runs at after it, so that step would send 4 whenever it ran;
    the next step does.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.hold = asyncio.Event()
    await set_fan_mode(hass, "local_pid")
    hass.states.async_set(PID_SENSOR, "900")

    await _pid_interval_passes(hass, freezer)
    cloud.hold.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.calls == [command_call(BREEZER_4S, (140, DPKind.INT, 6))]

    await _pid_interval_passes(hass, freezer)
    assert cloud.calls == [
        command_call(BREEZER_4S, (140, DPKind.INT, 6)),
        command_call(BREEZER_4S, (140, DPKind.INT, 4)),
    ]


@pytest.mark.parametrize(
    ("change", "speed"),
    [
        pytest.param(_new_pid_target, 2, id="new_target"),
        pytest.param(_restart_pid, 3, id="restart"),
        pytest.param(_pick_pid_again, 6, id="start_while_running"),
    ],
)
@pytest.mark.parametrize(
    ("platforms", "options", "co2"),
    [
        pytest.param(
            [Platform.CLIMATE, Platform.NUMBER],
            pid_options(**{CONF_PID_KI: 0.02}),
            "860",
            id="integral",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_pid_integral_restarts_with_a_new_target_or_start(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    change: Callable[[HomeAssistant], Awaitable[None]],
    speed: int,
) -> None:
    """A new target or a new start clears the integral, picking PID again keeps it.

    A guard. A step runs the 4S, top speed 6, at 20 + 0.5 · (860 - target) + I
    percent, rounded to a speed of 1-6; I grows by 0.02 · (860 - target) · seconds
    since the last step. Target 800:
    - the first step, I = 0: 50 % · 6 = 3.0 → 3, the 4S's speed, so nothing is sent;
    - 29 s later no step; at 30 s I = 0.02 · 60 · 30 = 36: 86 % · 6 = 5.16 → 5.
    The change comes 10 s later, before the next step:
    - new_target 820, I cleared: 20 + 0.5 · 40 = 40 % · 6 = 2.4 → 2
      (kept, I = 36 + 0.02 · 40 · 10 = 44: 84 % → 5.04 → 5);
    - restart, I cleared: 50 % → 3 (kept, I = 36 + 0.02 · 60 · 10 = 48: 98 % → 6);
    - start_while_running steps with I kept, 48: 98 % · 6 = 5.88 → 6
      (cleared: 3; no step: 5 stays).
    """
    await take_steps(hass, "pid")
    freezer.tick(timedelta(seconds=29))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 3

    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 5

    freezer.tick(timedelta(seconds=10))
    await change(hass)
    await hass.async_block_till_done()

    assert climate_attributes(hass, BREEZER_4S)["speed"] == speed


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
    await set_fan_mode(hass, "local_pid")

    await call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)
    assert (pid_state(hass), cloud.calls) == (HELD, [OFF])

    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)
    assert (pid_state(hass), cloud.calls) == (HELD, [OFF])

    await turn_on(hass)
    await hass.async_block_till_done()
    assert pid_state(hass) == RUNNING
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 6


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
    await take_steps(hass, pick, "off")
    cloud.push(
        set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=3))
    )
    assert (pid_state(hass), current_preset(hass)) == (HELD, PRESET_OF[pick])

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, **changes))
    assert (pid_state(hass), current_preset(hass)) == (
        (speed, False, "inactive"),
        "none",
    )

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, on_off=False))
    assert hass.states.get(CLIMATE_4S).state == "off"
    assert (pid_state(hass), current_preset(hass)) == (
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
    await take_steps(hass, pick, "off")
    cloud.calls.clear()

    cloud.push(
        set_values(
            cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=True, fan_speed_level=3)
        )
    )
    await _pid_interval_passes(hass, freezer)
    assert (pid_state(hass), current_preset(hass)) == (THREE, "none")

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    assert (pid_state(hass), current_preset(hass)) == (HELD, PRESET_OF[pick])
    assert cloud.calls == []

    await take_steps(hass, "on")
    assert (pid_state(hass), current_preset(hass)) == (RUNNING, PRESET_OF[pick])


@pytest.mark.parametrize("offline", [BREEZER_4S, MAGICAIR], ids=["breezer", "gateway"])
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_held_pid_outlives_an_offline_breezer(
    hass: HomeAssistant, cloud: FakeTionCloud, offline: str
) -> None:
    """The breezer comes back off, and PID is still picked."""
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "pid", "off")
    cloud.calls.clear()

    cloud.push(replace_device(cloud.account, offline, is_online=False))
    assert hass.states.get(CLIMATE_4S).state == STATE_UNAVAILABLE
    cloud.push(replace_device(cloud.account, offline, is_online=True))

    assert (pid_state(hass), cloud.calls) == (HELD, [])


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_another_breezer_turned_on_in_the_app(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The app's command concerns only the breezer it was sent to."""
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "pid", "off")

    cloud.app_command(BREEZER_3S, dps(PROFILE_3S, on_off=True))

    assert pid_state(hass) == HELD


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
    await set_fan_mode(hass, "local_pid")

    await turn_off(hass)

    assert (pid_state(hass), cloud.calls) == (HELD, [OFF])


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
    pick = asyncio.create_task(set_fan_mode(hass, "local_pid"))
    await asyncio.sleep(0)
    off = asyncio.create_task(call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S))
    await asyncio.sleep(0)

    cloud.hold.set()
    await asyncio.gather(pick, off)
    await hass.async_block_till_done()

    assert pid_state(hass) == HELD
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
    pick = asyncio.create_task(set_fan_mode(hass, "local_pid"))
    await asyncio.sleep(0)
    speed = asyncio.create_task(set_fan_mode(hass, "4"))
    await asyncio.sleep(0)

    cloud.hold.set()
    await asyncio.gather(pick, speed)
    await hass.async_block_till_done()

    assert pid_state(hass) == FOUR


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_other_settings_keep_pid_held(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Preparing a breezer that is off does not start PID."""
    hass.states.async_set(PID_SENSOR, "1200")
    await set_fan_mode(hass, "local_pid")
    await call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)
    cloud.calls.clear()

    await call_climate(
        hass, ClimateService.SET_TEMPERATURE, BREEZER_4S, **{ATTR_TEMPERATURE: 20}
    )
    await call_climate(
        hass,
        ClimateService.SET_SWING_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.SWING_MODE: "inside"},
    )
    await hass.async_block_till_done()

    assert pid_state(hass) == HELD
    assert cloud.calls == [
        command_call(BREEZER_4S, (130, DPKind.INT, 200)),
        command_call(BREEZER_4S, (195, DPKind.INT, 1)),
    ]


@pytest.mark.parametrize(
    ("account", "sensor", "command_error", "turn_on", "calls", "state"),
    [
        pytest.param(
            default_account(), "400", None, _on_in_ha, [], RUNNING, id="fresh_air"
        ),
        pytest.param(
            default_account(),
            "1200",
            None,
            _on_in_ha,
            [ON_AT_6],
            RUNNING,
            id="stale_air",
        ),
        pytest.param(
            default_account(),
            "1200",
            TionCommandError(1, "refused"),
            _on_in_ha,
            [ON_AT_6],
            ("local_pid", True, "send_failed"),
            id="stale_air_step_fails",
        ),
        pytest.param(
            default_account(),
            "400",
            None,
            _heat_in_ha,
            [command_call(BREEZER_4S, (84, DPKind.INT, 0))],
            RUNNING,
            id="heat_in_fresh_air",
        ),
        pytest.param(
            default_account(),
            STATE_UNAVAILABLE,
            None,
            _on_in_ha,
            [ON],
            ("local_pid", True, "paused_sensor_unavailable"),
            id="no_co2",
        ),
        pytest.param(
            _without_speed(default_account()),
            "860",
            None,
            _on_in_ha,
            [ON],
            ("local_pid", True, "paused_invalid_device_data"),
            id="no_speed",
        ),
    ],
)
@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_waiting_pid(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    sensor: str,
    command_error: TionCommandError | None,
    turn_on: Callable[[HomeAssistant], Awaitable[None]],
    calls: list[tuple[str, Any]],
    state: tuple[str, bool, str],
) -> None:
    """A waiting PID that can step decides whether the fan runs.

    A failed first step is a PID status, not a service error.
    no_co2 and no_speed are a guard.
    """
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid", "off")
    cloud.calls.clear()
    hass.states.async_set(PID_SENSOR, sensor)
    cloud.command_error = command_error

    await turn_on(hass)
    await hass.async_block_till_done()

    assert (cloud.calls, pid_state(hass)) == (calls, state)


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_off_a_breezer_pid_has_turned_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """After PID's own off PID runs on; turning off sends the command and holds it."""
    hass.states.async_set(PID_SENSOR, "400")
    await set_fan_mode(hass, "local_pid")
    assert pid_state(hass) == RUNNING

    await call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)
    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)

    assert (pid_state(hass), cloud.calls) == (HELD, [OFF, OFF])


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_in_fresh_air(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The climate is on with the fan still, and PID starts the fan later."""
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")
    await call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)
    hass.states.async_set(PID_SENSOR, "400")

    await call_climate(hass, ClimateService.TURN_ON, BREEZER_4S)
    await hass.async_block_till_done()
    assert shown_climate(hass) == ("heat", "idle", "local_pid", 0)

    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 6


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_breezer_turned_off_elsewhere_is_turned_back_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """Only turning off in Home Assistant stops PID; a guard."""
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    await _pid_interval_passes(hass, freezer)

    assert cloud.calls == [ON]
    assert pid_state(hass) == RUNNING


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_from_the_app_takes_the_breezer_from_held_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID does not come back after the room's auto mode."""
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")
    await call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)
    assert pid_state(hass) == HELD

    push_room_auto(cloud, enabled=True)
    assert pid_state(hass) == ("auto", False, "inactive")

    push_room_auto(cloud, enabled=False)
    assert pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_from_the_app_wins_over_local_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode turned on elsewhere takes the breezer from PID."""
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")

    push_room_auto(cloud, enabled=True)
    await hass.async_block_till_done()

    attributes = climate_attributes(hass, BREEZER_4S)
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
    await take_steps(hass, *before)
    cloud.calls.clear()

    await take_steps(hass, step)
    assert (pid_state(hass), current_preset(hass)) == (HELD, PRESET_OF[step])
    assert cloud.calls == []

    await take_steps(hass, "on")
    assert (pid_state(hass), current_preset(hass)) == (RUNNING, PRESET_OF[step])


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
    await take_steps(hass, *steps)
    speed = climate_attributes(hass, BREEZER_4S)["speed"]
    cloud.command_error = TionConnectionError("down")
    cloud.auto_control_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await take_steps(hass, change)
    cloud.push(cloud.account)
    await hass.async_block_till_done()

    assert (pid_state(hass), current_preset(hass)) == (pid, preset_mode)
    assert climate_attributes(hass, BREEZER_4S)["speed"] == speed


@pytest.mark.parametrize(
    ("pick", "change", "error", "outcome", "fan_mode"),
    [
        pytest.param("eco", "off", None, does_not_raise(), "2", id="eco_off"),
        pytest.param(
            "pid",
            "4",
            TionConnectionError("down"),
            pytest.raises(HomeAssistantError),
            "6",
            id="pid_speed_fails",
        ),
        pytest.param(
            "eco",
            "4",
            TionConnectionError("down"),
            pytest.raises(HomeAssistantError),
            "2",
            id="eco_speed_fails",
        ),
        pytest.param("pid", "sleep", None, does_not_raise(), "1", id="pid_sleep"),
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
    fan_mode: str,
) -> None:
    """The room's auto mode has the breezer once the change ends; nothing waits.

    A guard. In pid_sleep the change picks the preset after the auto mode came on.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, pick)
    cloud.hold = asyncio.Event()
    cloud.command_error = error
    pressed = asyncio.create_task(take_steps(hass, change))
    await asyncio.sleep(0)

    push_room_auto(cloud, enabled=True)
    cloud.hold.set()
    with outcome:
        await pressed

    assert (pid_state(hass), current_preset(hass)) == (
        ("auto", False, "inactive"),
        "none",
    )

    push_room_auto(cloud, enabled=False)
    assert (pid_state(hass), current_preset(hass)) == (
        (fan_mode, False, "inactive"),
        "none",
    )


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_stops_running_pid_during_a_change(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """The room's auto mode stops local PID at once, even during a change; a guard."""
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid")
    cloud.calls.clear()
    cloud.hold = asyncio.Event()
    heat = asyncio.create_task(_heat_in_ha(hass))
    await asyncio.sleep(0)

    push_room_auto(cloud, enabled=True)
    # A PID still running would step to speed 6.
    hass.states.async_set(PID_SENSOR, "1200")
    freezer.tick(timedelta(seconds=30))
    # Not async_block_till_done: it would wait for the held service call.
    async_fire_time_changed(hass)
    await asyncio.sleep(0)
    assert cloud.calls == [command_call(BREEZER_4S, (84, DPKind.INT, 0))]

    cloud.hold.set()
    await heat
    assert pid_state(hass) == ("auto", False, "inactive")


@pytest.mark.parametrize(
    ("step", "fan_mode"),
    [
        pytest.param("pid", "3", id="held_pid"),
        pytest.param("sleep", "1", id="manual_preset"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_that_came_and_went_during_a_change_ends_the_wait(
    hass: HomeAssistant, cloud: FakeTionCloud, step: str, fan_mode: str
) -> None:
    """The room's auto mode takes the breezer at once, even during a change."""
    await take_steps(hass, "off", step)
    cloud.calls.clear()
    cloud.hold = asyncio.Event()
    pressed = asyncio.create_task(take_steps(hass, "off"))
    await asyncio.sleep(0)
    assert cloud.calls == [OFF]

    push_room_auto(cloud, enabled=True)
    push_room_auto(cloud, enabled=False)
    cloud.hold.set()
    await pressed

    assert (pid_state(hass), current_preset(hass)) == (
        (fan_mode, False, "inactive"),
        "none",
    )


@pytest.mark.parametrize(
    "account", [pytest.param(powered_off(default_account()), id="off")]
)
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_waiting_auto_after_the_app_turned_it_on(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The auto mode the app turned on while "on" was on its way is not set again."""
    await take_steps(hass, "auto")
    cloud.hold = asyncio.Event()
    pressed = asyncio.create_task(take_steps(hass, "on"))
    await asyncio.sleep(0)
    assert cloud.calls == [ON]

    push_room_auto(cloud, enabled=True)
    cloud.hold.set()
    await pressed

    assert (cloud.calls, shown_climate(hass)[2]) == ([ON], "auto")


@pytest.mark.parametrize(
    ("account", "options"),
    [
        pytest.param(
            replace_device(default_account(), BREEZER_3S, room_id=BEDROOM_ID),
            {
                CONF_PID_BREEZERS: {
                    **pid_options()[CONF_PID_BREEZERS],
                    **pid_options(BREEZER_3S)[CONF_PID_BREEZERS],
                }
            },
            id="two_with_pid",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_takes_every_breezer_of_the_room(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode stops PID of every breezer and ends its wait; a guard.

    PID waits on the 4S, which is off, and runs on the 3S.
    """

    def regimes() -> list[tuple[str, bool]]:
        climates = [
            climate_attributes(hass, breezer) for breezer in (BREEZER_4S, BREEZER_3S)
        ]
        return [
            (attributes[ClimateEntityStateAttribute.FAN_MODE], attributes["pid_active"])
            for attributes in climates
        ]

    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "off", "pid")
    await call_climate(hass, ClimateService.TURN_ON, BREEZER_3S)
    await call_climate(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_3S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )
    assert regimes() == [("local_pid", False), ("local_pid", True)]

    push_room_auto(cloud, enabled=True)
    await hass.async_block_till_done()
    assert regimes() == [("auto", False), ("auto", False)]

    push_room_auto(cloud, enabled=False)
    await hass.async_block_till_done()
    assert (shown_climate(hass)[0], regimes()) == (
        "off",
        [("3", False), ("6", False)],
    )


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_change_after_room_auto_came_and_went_restores_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID that ran before the failed change runs again.

    No trace of the auto mode that came and went is left; a guard of the known
    limit, spec §6.2.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "pid")
    cloud.hold = asyncio.Event()
    cloud.command_error = TionConnectionError("down")
    pressed = asyncio.create_task(take_steps(hass, "4"))
    await asyncio.sleep(0)

    push_room_auto(cloud, enabled=True)
    push_room_auto(cloud, enabled=False)
    cloud.hold.set()
    with pytest.raises(HomeAssistantError):
        await pressed
    await hass.async_block_till_done()

    assert pid_state(hass) == RUNNING


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_turned_on_while_turning_on_held_pid(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """A held PID does not start under the room's auto mode; a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "pid", "off")
    cloud.calls.clear()
    cloud.hold = asyncio.Event()
    heat = asyncio.create_task(_heat_in_ha(hass))
    await asyncio.sleep(0)

    push_room_auto(cloud, enabled=True)
    cloud.hold.set()
    await heat
    await _pid_interval_passes(hass, freezer)

    assert pid_state(hass) == ("auto", False, "inactive")
    # Only the turning on, with or without is_on.
    assert [name for name, _ in cloud.calls] == ["command"]


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_turning_off_during_a_change_that_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The off waits for the change to fail, and stops the PID it brings back."""
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid")
    cloud.hold = asyncio.Event()
    cloud.command_error = TionConnectionError("lost")
    change = asyncio.create_task(set_fan_mode(hass, "4"))
    await asyncio.sleep(0)
    cloud.command_error = None
    off = asyncio.create_task(call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S))
    await asyncio.sleep(0)

    cloud.hold.set()
    with pytest.raises(HomeAssistantError):
        await change
    await off
    await hass.async_block_till_done()

    assert (pid_state(hass), cloud.calls) == (
        HELD,
        [command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 4)), OFF],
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
    await take_steps(hass, "pid")
    pid = config_entry.runtime_data.pid
    cloud.hold = asyncio.Event()
    cloud.command_error = TionConnectionError("lost")
    change = asyncio.create_task(set_fan_mode(hass, "4"))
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


def _remove_climate(hass: HomeAssistant) -> None:
    er.async_get(hass).async_remove(CLIMATE_4S)


def _disable_climate(hass: HomeAssistant) -> None:
    er.async_get(hass).async_update_entity(
        CLIMATE_4S, disabled_by=er.RegistryEntryDisabler.USER
    )


@pytest.mark.parametrize(
    "remove",
    [
        pytest.param(_remove_climate, id="removed"),
        pytest.param(_disable_climate, id="disabled"),
    ],
)
@pytest.mark.parametrize(
    "options", [pytest.param(pid_options(pid_interval=10), id="pid")]
)
@pytest.mark.usefixtures("init_integration")
async def test_removing_the_climate_stops_its_pid(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    remove: Callable[[HomeAssistant], None],
) -> None:
    """A removed or disabled climate stops its breezer's PID.

    HA does not reload the entry when an entity is disabled, so a PID left running
    would send a speed for 1200 ppm at its next step, 10 s later.
    """
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")
    cloud.calls.clear()

    remove(hass)
    await hass.async_block_till_done()
    hass.states.async_set(PID_SENSOR, "1200")
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert cloud.calls == []


@pytest.mark.parametrize(
    "remove",
    [
        pytest.param(_remove_climate, id="removed"),
        pytest.param(_disable_climate, id="disabled"),
    ],
)
@pytest.mark.parametrize(
    ("steps", "change", "error", "outcome"),
    [
        pytest.param(("pid", "off"), _heat_in_ha, None, does_not_raise(), id="on"),
        pytest.param(
            ("pid",),
            partial(set_fan_mode, fan_mode="4"),
            TionConnectionError("lost"),
            pytest.raises(HomeAssistantError),
            id="failed",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_change_ending_after_the_removal_does_not_start_pid(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    remove: Callable[[HomeAssistant], None],
    steps: tuple[str, ...],
    change: Callable[[HomeAssistant], Awaitable[None]],
    error: TionConnectionError | None,
    outcome: AbstractContextManager[object],
) -> None:
    """Turning on or a failed change's rollback starts no PID after the removal.

    Nor does the change write the state of the removed climate: Home Assistant
    warns of an integration's bug when a disabled entity does.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, *steps)
    pid = config_entry.runtime_data.pid
    cloud.hold = asyncio.Event()
    cloud.command_error = error
    pending = asyncio.create_task(change(hass))
    await asyncio.sleep(0)
    cloud.command_error = None
    remove(hass)
    cloud.calls.clear()

    cloud.hold.set()
    with outcome:
        await pending
    # A PID that came back would have a new speed to send.
    hass.states.async_set(PID_SENSOR, "860")
    await _pid_interval_passes(hass, freezer)

    assert (pid.is_active(BREEZER_4S), cloud.calls) == (False, [])
    assert not [
        message
        for name, level, message in caplog.record_tuples
        if name == "homeassistant.helpers.entity" and level >= logging.WARNING
    ]


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_renaming_the_climate_keeps_its_pid(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cloud: FakeTionCloud
) -> None:
    """A new entity_id leaves PID running on its own schedule."""
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid")
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.calls.clear()

    er.async_get(hass).async_update_entity(CLIMATE_4S, new_entity_id=RENAMED_CLIMATE)
    await hass.async_block_till_done()

    # A PID started afresh would step at once.
    assert (cloud.calls, hass.states.get(CLIMATE_4S), pid_state(hass)) == (
        [],
        None,
        RUNNING,
    )

    await _pid_interval_passes(hass, freezer)

    assert cloud.calls == [command_call(BREEZER_4S, (140, DPKind.INT, 6))]


def _register_pid_sensor(hass: HomeAssistant) -> None:
    entry = er.async_get(hass).async_get_or_create(
        Platform.SENSOR, "test", "room_co2", suggested_object_id="room_co2"
    )
    assert entry.entity_id == PID_SENSOR


@pytest.mark.parametrize(
    "renames",
    [
        pytest.param((RENAMED_SENSOR,), id="once"),
        pytest.param((RENAMED_SENSOR, "sensor.co2"), id="twice"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_follows_its_renamed_sensor(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    renames: tuple[str, ...],
) -> None:
    """Running PID reads its sensor under the new entity_id, which the options keep."""
    _register_pid_sensor(hass)
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid")
    registry = er.async_get(hass)
    for old, new in pairwise((PID_SENSOR, *renames)):
        registry.async_update_entity(old, new_entity_id=new)
        # Core removes the old state itself only for an entity that is loaded.
        hass.states.async_remove(old)
        await hass.async_block_till_done()
    hass.states.async_set(renames[-1], "1200")
    cloud.calls.clear()

    await _pid_interval_passes(hass, freezer)

    assert (
        cloud.calls,
        pid_state(hass),
        config_entry.options[CONF_PID_BREEZERS][BREEZER_4S][CONF_CO2_SENSOR_ENTITY_ID],
    ) == ([command_call(BREEZER_4S, (140, DPKind.INT, 6))], RUNNING, renames[-1])


async def _leave_as_set_up(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    """Change nothing before the rename."""


async def _unload_entry(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    await hass.config_entries.async_unload(config_entry.entry_id)


async def _add_other_entry(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id="other", options=pid_options()
    ).add_to_hass(hass)


@pytest.mark.parametrize(
    ("options", "prepare"),
    [
        pytest.param(
            {
                CONF_PID_BREEZERS: {
                    **pid_options()[CONF_PID_BREEZERS],
                    **pid_options(BREEZER_3S)[CONF_PID_BREEZERS],
                }
            },
            _leave_as_set_up,
            id="two_breezers",
        ),
        pytest.param(
            pid_options(pid_enabled=False), _leave_as_set_up, id="pid_turned_off"
        ),
        pytest.param(pid_options(), _unload_entry, id="entry_not_loaded"),
        pytest.param(pid_options(), _add_other_entry, id="other_entry"),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_stored_pid_settings_follow_the_renamed_sensor(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    prepare: Callable[[HomeAssistant, MockConfigEntry], Awaitable[None]],
) -> None:
    """The PID settings of every breezer and entry, on or off, loaded or not, follow."""
    _register_pid_sensor(hass)
    await prepare(hass, config_entry)

    er.async_get(hass).async_update_entity(PID_SENSOR, new_entity_id=RENAMED_SENSOR)
    await hass.async_block_till_done()

    assert {
        pid[CONF_CO2_SENSOR_ENTITY_ID]
        for entry in hass.config_entries.async_entries(DOMAIN)
        for pid in entry.options[CONF_PID_BREEZERS].values()
    } == {RENAMED_SENSOR}


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_without_its_settings_pauses(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
) -> None:
    """Running PID whose settings the options lost has no sensor to read.

    The options form that removes PID saves the options before the reload.
    """
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid")
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.calls.clear()
    hass.config_entries.async_update_entry(config_entry, options={})

    await _pid_interval_passes(hass, freezer)

    assert (cloud.calls, pid_state(hass)) == (
        [],
        ("local_pid", True, "paused_sensor_unavailable"),
    )


def _rename_the_climate(hass: HomeAssistant) -> None:
    er.async_get(hass).async_update_entity(CLIMATE_4S, new_entity_id=RENAMED_CLIMATE)


def _remove_the_sensor(hass: HomeAssistant) -> None:
    er.async_get(hass).async_remove(PID_SENSOR)


def _rename_the_other_sensor(hass: HomeAssistant) -> None:
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        Platform.SENSOR, "test", "other_co2", suggested_object_id="other_co2"
    )
    assert entry.entity_id == OTHER_SENSOR
    registry.async_update_entity(OTHER_SENSOR, new_entity_id=RENAMED_SENSOR)


@pytest.mark.parametrize(
    ("options", "change", "sensors"),
    [
        pytest.param(
            pid_options(),
            _rename_the_climate,
            {BREEZER_4S: PID_SENSOR},
            id="other_renamed",
        ),
        pytest.param(
            pid_options(),
            _remove_the_sensor,
            {BREEZER_4S: PID_SENSOR},
            id="sensor_removed",
        ),
        pytest.param(
            {
                CONF_PID_BREEZERS: {
                    **pid_options()[CONF_PID_BREEZERS],
                    **pid_options(BREEZER_3S, co2_sensor_entity_id=OTHER_SENSOR)[
                        CONF_PID_BREEZERS
                    ],
                }
            },
            _rename_the_other_sensor,
            {BREEZER_4S: PID_SENSOR, BREEZER_3S: RENAMED_SENSOR},
            id="other_breezer_sensor_renamed",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_registry_changes_that_leave_the_pid_options(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    change: Callable[[HomeAssistant], None],
    sensors: dict[str, str],
) -> None:
    """Another entity renamed or the sensor removed keeps the sensor; a guard."""
    _register_pid_sensor(hass)

    change(hass)
    await hass.async_block_till_done()

    assert {
        breezer_id: pid[CONF_CO2_SENSOR_ENTITY_ID]
        for breezer_id, pid in config_entry.options[CONF_PID_BREEZERS].items()
    } == sensors
    # A listener that fails on the event also leaves the options.
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_fan_mode_does_not_flicker(hass: HomeAssistant) -> None:
    """Turning off and on writes no state in which PID is not picked."""
    hass.states.async_set(PID_SENSOR, "860")
    await take_steps(hass, "pid")
    states = async_capture_events(hass, EVENT_STATE_CHANGED)

    await take_steps(hass, "off", "on")

    fan_modes = {
        event.data["new_state"].attributes[ClimateEntityStateAttribute.FAN_MODE]
        for event in states
        if event.data["entity_id"] == CLIMATE_4S
    }
    assert fan_modes == {"local_pid"}


@pytest.mark.parametrize(
    "restore_data",
    [
        pytest.param(restored_climate(HVACMode.OFF, HELD_PID), id="held"),
        pytest.param(
            restored_climate(HVACMode.OFF, {**HELD_PID, "held": None}), id="not_held"
        ),
    ],
)
@pytest.mark.parametrize("pick", ["pid", "eco"])
@pytest.mark.parametrize(
    ("account", "options", "co2"),
    [pytest.param(without_power(default_account()), PID_PRESETS, "1200", id="unknown")],
)
@pytest.mark.usefixtures("init_integration")
async def test_picking_pid_while_the_power_is_unknown(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    pick: str,
) -> None:
    """Picked PID waits until the breezer is known to be on; held is a guard."""
    await take_steps(hass, pick)
    assert (pid_state(hass), current_preset(hass)) == (HELD, PRESET_OF[pick])

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    await _pid_interval_passes(hass, freezer)
    assert (pid_state(hass), current_preset(hass)) == (HELD, PRESET_OF[pick])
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
    await take_steps(hass, "eco", "off")

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, **values))

    assert (pid_state(hass), current_preset(hass)) == (HELD, "eco")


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
    await take_steps(hass, "pid")
    assert shown_climate(hass) == ("heat", "idle", "local_pid", 0)
    hass.states.async_set(PID_SENSOR, "1200")

    await take_steps(hass, pick)

    assert pid_state(hass) == RUNNING
    assert climate_attributes(hass, BREEZER_4S)["speed"] == speed


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_cancelled_change_keeps_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """An automation stopped in the middle of a change leaves PID running."""
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "eco")
    cloud.hold = asyncio.Event()
    change = asyncio.create_task(set_fan_mode(hass, "4"))
    await asyncio.sleep(0)

    change.cancel()
    with pytest.raises(asyncio.CancelledError):
        await change

    assert (pid_state(hass), current_preset(hass)) == (RUNNING, "eco")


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
    await take_steps(hass, steps[0])
    cloud.hold = asyncio.Event()
    pressed = []
    for step in steps[1:]:
        pressed.append(asyncio.create_task(take_steps(hass, step)))
        await asyncio.sleep(0)
    cloud.hold.set()
    await asyncio.gather(*pressed)

    assert hass.states.get(CLIMATE_4S).state == power
    assert (pid_state(hass), current_preset(hass)) == (pid, preset_mode)


@pytest.mark.parametrize(
    ("account", "options"),
    [pytest.param(powered_off(AUTO_ON), pid_options(), id="room_auto")],
)
@pytest.mark.usefixtures("init_integration")
async def test_picking_pid_after_the_room_auto_turned_the_breezer_off(
    hass: HomeAssistant,
) -> None:
    """The cloud turned the breezer off, not the user, so PID starts; a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    assert pid_state(hass) == ("auto", False, "inactive")

    await take_steps(hass, "pid")

    assert pid_state(hass) == RUNNING
    assert hass.states.get(CLIMATE_4S).state == "heat"


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_setting_the_temperature_and_the_mode_at_once(
    hass: HomeAssistant,
) -> None:
    """The mode given with a temperature holds and starts PID too."""
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "pid")

    await _temperature_and_mode(hass, HVACMode.OFF)
    assert pid_state(hass) == HELD

    await _temperature_and_mode(hass, HVACMode.HEAT)
    assert pid_state(hass) == RUNNING


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_pid_that_stops_the_fan_leaves_the_climate_on(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Speed 0 is PID's business: only the user turns the climate off."""
    hass.states.async_set(PID_SENSOR, "400")
    await take_steps(hass, "pid")
    assert cloud.calls == [OFF]
    assert shown_climate(hass) == ("heat", "idle", "local_pid", 0)
    cloud.calls.clear()

    await call_climate(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
    )
    await hass.async_block_till_done()
    assert cloud.calls == [command_call(BREEZER_4S, (84, DPKind.INT, 1))]
    assert shown_climate(hass) == ("fan_only", "idle", "local_pid", 0)

    await take_steps(hass, "off")
    assert shown_climate(hass)[:2] == ("off", "off")
    assert pid_state(hass) == HELD


@pytest.mark.parametrize(
    "account", [pytest.param(powered_off(AUTO_ON), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_that_stops_the_fan_leaves_the_climate_on(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode may keep the fan still, and turning on leaves it so."""
    assert shown_climate(hass) == ("heat", "idle", "auto", 0)

    await take_steps(hass, "on")
    assert cloud.calls == []

    await call_climate(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
    )
    await hass.async_block_till_done()
    assert cloud.calls == [command_call(BREEZER_4S, (84, DPKind.INT, 1))]
    assert shown_climate(hass) == ("fan_only", "idle", "auto", 0)


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_speed_over_a_fan_stopped_by_pid(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The climate is on, so the breezer runs at the picked speed."""
    hass.states.async_set(PID_SENSOR, "400")
    await take_steps(hass, "pid")
    cloud.calls.clear()

    await take_steps(hass, "4")

    assert cloud.calls == [
        command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 4))
    ]
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert pid_state(hass) == FOUR


@pytest.mark.parametrize(
    "account", [pytest.param(powered_off(AUTO_ON), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_speed_over_a_fan_stopped_by_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The climate is on, so the breezer runs at the picked speed."""
    await take_steps(hass, "4")

    assert cloud.calls == [
        LEAVE_ROOM_AUTO,
        command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 4)),
    ]
    assert hass.states.get(CLIMATE_4S).state == "heat"


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_lets_pid_step_at_once(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The climate is on already; PID does not wait for its interval."""
    hass.states.async_set(PID_SENSOR, "400")
    await take_steps(hass, "pid")
    cloud.calls.clear()
    hass.states.async_set(PID_SENSOR, "1200")

    await take_steps(hass, "on")

    assert cloud.calls == [ON_AT_6]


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
    await take_steps(hass, *steps)
    await _pid_interval_passes(hass, freezer)

    assert shown_climate(hass) == ("off", "off", fan_mode, 0)
    assert current_preset(hass) == preset_mode
    assert not _room_auto_on(cloud)

    await take_steps(hass, "on")

    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert shown_climate(hass)[2:] == (fan_mode, speed)
    assert current_preset(hass) == preset_mode


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_auto_waits_while_the_breezer_is_off(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Turning on here brings the room's auto mode back; in the app it does not."""
    await take_steps(hass, "auto")
    cloud.calls.clear()

    await take_steps(hass, "off")
    assert cloud.calls == [LEAVE_ROOM_AUTO, OFF]
    cloud.calls.clear()

    await take_steps(hass, "on")
    assert cloud.calls == [ON, ENTER_ROOM_AUTO]

    await take_steps(hass, "off")
    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, on_off=True))
    assert pid_state(hass) == THREE

    await take_steps(hass, "off", "on")
    assert pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_waiting_auto_of_a_room_without_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The auto mode removed in the app has nothing to come back to."""
    await take_steps(hass, "auto", "off")
    assert pid_state(hass) == ROOM_AUTO_WAITS
    cloud.push(set_room_auto(cloud.account, BEDROOM_ID, None))
    assert pid_state(hass) == THREE
    cloud.calls.clear()

    await take_steps(hass, "on")

    assert cloud.calls == [ON]

    push_room_auto(cloud, enabled=False)
    await take_steps(hass, "off")
    assert pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_off_under_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The auto mode is left but 'off' fails: turning off again makes auto wait."""
    await take_steps(hass, "auto")
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await take_steps(hass, "off")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert pid_state(hass) == THREE

    cloud.command_error = None
    await take_steps(hass, "off")

    assert hass.states.get(CLIMATE_4S).state == "off"
    assert pid_state(hass) == ROOM_AUTO_WAITS


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_auto_waits_on_when_the_room_does_not_take_it(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The breezer is on, the auto mode is not: auto waits for the next turn-on."""
    await take_steps(hass, "auto", "off")
    cloud.auto_control_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await take_steps(hass, "on")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert pid_state(hass) == THREE

    cloud.auto_control_error = None
    await take_steps(hass, "off")
    assert hass.states.get(CLIMATE_4S).state == "off"
    assert pid_state(hass) == ROOM_AUTO_WAITS

    await take_steps(hass, "on")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert pid_state(hass) == ("auto", False, "inactive")


@pytest.mark.parametrize("change", ["4", "sleep", "on"])
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_change_keeps_waiting_auto(
    hass: HomeAssistant, cloud: FakeTionCloud, change: str
) -> None:
    """The breezer did not take the new regime, so auto still waits."""
    await take_steps(hass, "auto", "off")
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await take_steps(hass, change)

    assert hass.states.get(CLIMATE_4S).state == "off"
    assert (pid_state(hass), current_preset(hass)) == (ROOM_AUTO_WAITS, "none")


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
    await take_steps(hass, "off")
    cloud.calls.clear()

    await take_steps(hass, pick)
    assert cloud.calls == [command_call(BREEZER_4S, (140, DPKind.INT, speed))]
    assert shown_climate(hass) == ("off", "off", str(speed), 0)
    cloud.calls.clear()

    await take_steps(hass, "on")
    assert cloud.calls == [ON]
    assert climate_attributes(hass, BREEZER_4S)["speed"] == speed


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_turning_on_while_pid_has_no_co2(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID that cannot step would not start the fan it has stopped; a guard."""
    hass.states.async_set(PID_SENSOR, "400")
    await take_steps(hass, "pid")
    hass.states.async_set(PID_SENSOR, STATE_UNAVAILABLE)
    cloud.calls.clear()

    await take_steps(hass, "on")

    assert cloud.calls == [ON]
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 3


@pytest.mark.parametrize(
    ("account", "options", "co2", "restore_data"),
    [
        pytest.param(
            without_power(default_account()),
            pid_options(),
            "1200",
            restored_climate(
                HVACMode.HEAT,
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

    await take_steps(hass, "on")

    assert cloud.calls[0] == ON


@pytest.mark.parametrize("account", [pytest.param(TWO_IN_A_ROOM, id="two")])
@pytest.mark.usefixtures("init_integration")
async def test_waiting_auto_is_the_auto_of_the_whole_room(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Turned on again, a breezer brings the auto mode back to every breezer."""

    def fan_modes() -> list[str]:
        return [
            climate_attributes(hass, breezer)[ClimateEntityStateAttribute.FAN_MODE]
            for breezer in (BREEZER_4S, BREEZER_3S)
        ]

    assert fan_modes() == ["auto", "auto"]

    await take_steps(hass, "off")
    assert fan_modes() == ["auto", "2"]

    await take_steps(hass, "on")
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
    await take_steps(hass, *steps)
    await hass.services.async_call(
        "scene",
        "create",
        {"scene_id": "night", "snapshot_entities": [CLIMATE_4S]},
        blocking=True,
    )
    await take_steps(hass, "on", "4")

    await hass.services.async_call(
        "scene", "turn_on", {ATTR_ENTITY_ID: "scene.night"}, blocking=True
    )
    await hass.async_block_till_done()

    assert shown_climate(hass) == ("off", "off", fan_mode, 0)
    assert current_preset(hass) == "none"


@pytest.mark.parametrize(
    "account", [pytest.param(stopped_by_the_room_auto(AUTO_ON), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_left_while_the_fan_stands(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The cloud leaves speed 0 behind; a 4S that is turned on then runs at 1."""
    assert shown_climate(hass) == ("heat", "idle", "auto", 0)

    push_room_auto(cloud, enabled=False)
    await hass.async_block_till_done()

    assert shown_climate(hass) == ("off", "off", "1", 0)

    cloud.calls.clear()
    await call_climate(hass, ClimateService.TURN_ON, BREEZER_4S)

    assert cloud.calls == [ON]
