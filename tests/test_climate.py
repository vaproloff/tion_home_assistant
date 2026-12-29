"""Tests for the Tion breezer climate entity."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, nullcontext as does_not_raise
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import Any
from unittest.mock import patch
from uuid import UUID

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from custom_components.tion.api import DeviceCommand, TionAccount, TionConnectionError
from custom_components.tion.api.datapoints import DPKind, DPValue
from custom_components.tion.const import CONF_PRESETS
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
    ClimateEntityCapabilityAttribute,
    ClimateEntityFeature,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .api.payloads import PROFILE_3S, PROFILE_4S  # noqa: TID251
from .common import PID_SENSOR, entity_id, pid_options, setup_entry  # noqa: TID251
from .fake_cloud import (  # noqa: TID251
    BEDROOM_AUTO,
    BEDROOM_ID,
    BREEZER_3S,
    BREEZER_4S,
    BREEZER_O2,
    MAGICAIR,
    FakeAuth,
    FakeTionCloud,
    default_account,
    dps,
    replace_device,
    set_room_auto,
    set_values,
)

AUTO_ON = set_room_auto(
    default_account(), BEDROOM_ID, replace(BEDROOM_AUTO, enabled=True)
)


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up only the climate entities."""
    return [Platform.CLIMATE]


def _attributes(hass: HomeAssistant, device_id: str) -> dict[str, Any]:
    return dict(
        hass.states.get(entity_id(hass, Platform.CLIMATE, device_id)).attributes
    )


async def _call(hass: HomeAssistant, service: str, device_id: str, **data: Any) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        service,
        {ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, device_id), **data},
        blocking=True,
    )


def _command(device_id: str, *values: tuple[int, DPKind, Any]) -> tuple[str, Any]:
    return (
        "command",
        DeviceCommand(device_id, tuple(DPValue(*value) for value in values)),
    )


@pytest.mark.usefixtures("init_integration")
async def test_climate(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    config_entry: MockConfigEntry,
) -> None:
    """Every breezer gets a climate entity named after it."""
    await snapshot_platform(hass, entity_registry, snapshot, config_entry.entry_id)


@pytest.mark.parametrize(
    ("device_id", "hvac_modes", "features"),
    [
        pytest.param(
            BREEZER_4S,
            [HVACMode.OFF, HVACMode.FAN_ONLY, HVACMode.HEAT],
            ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.SWING_MODE,
            id="4s_with_heater",
        ),
        pytest.param(
            BREEZER_O2,
            [HVACMode.OFF, HVACMode.FAN_ONLY],
            ClimateEntityFeature(0),
            id="o2_without_heater",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_heater_decides_modes(
    hass: HomeAssistant,
    device_id: str,
    hvac_modes: list[HVACMode],
    features: ClimateEntityFeature,
) -> None:
    """Heating and the target temperature exist only with a heater."""
    attributes = _attributes(hass, device_id)

    assert attributes["hvac_modes"] == hvac_modes
    assert attributes[ATTR_SUPPORTED_FEATURES] == (
        ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
        | features
    )


@pytest.mark.parametrize(
    ("account", "device_id", "hvac_mode", "hvac_action"),
    [
        pytest.param(
            default_account(),
            BREEZER_4S,
            HVACMode.HEAT,
            HVACAction.HEATING,
            id="4s_heater_working",
        ),
        pytest.param(
            set_values(
                default_account(),
                BREEZER_4S,
                dps(PROFILE_4S, sensor_heater_power_percent=0),
            ),
            BREEZER_4S,
            HVACMode.HEAT,
            HVACAction.FAN,
            id="4s_heater_idle",
        ),
        pytest.param(
            set_values(
                default_account(),
                BREEZER_3S,
                dps(PROFILE_3S, on_off=True, heater_on_off=True),
            ),
            BREEZER_3S,
            HVACMode.HEAT,
            HVACAction.HEATING,
            id="3s_heating",
        ),
        pytest.param(
            set_values(default_account(), BREEZER_3S, dps(PROFILE_3S, on_off=True)),
            BREEZER_3S,
            HVACMode.FAN_ONLY,
            HVACAction.FAN,
            id="3s_fan",
        ),
        pytest.param(
            default_account(), BREEZER_3S, HVACMode.OFF, HVACAction.OFF, id="3s_off"
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_hvac_mode_and_action(
    hass: HomeAssistant,
    account: TionAccount,
    device_id: str,
    hvac_mode: HVACMode,
    hvac_action: HVACAction,
) -> None:
    """The 4S heats by its heater power, the others whenever heating is on."""
    state = hass.states.get(entity_id(hass, Platform.CLIMATE, device_id))

    assert (state.state, state.attributes[ClimateEntityStateAttribute.HVAC_ACTION]) == (
        hvac_mode,
        hvac_action,
    )


@pytest.mark.parametrize(
    ("account", "device_id", "fan_modes", "fan_mode"),
    [
        pytest.param(
            default_account(),
            BREEZER_4S,
            ["auto", "1", "2", "3", "4", "5", "6"],
            "3",
            id="room_auto_off",
        ),
        pytest.param(
            AUTO_ON,
            BREEZER_4S,
            ["auto", "1", "2", "3", "4", "5", "6"],
            "auto",
            id="room_auto_on",
        ),
        pytest.param(
            default_account(),
            BREEZER_O2,
            ["1", "2", "3", "4"],
            "1",
            id="no_room",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_fan_modes(
    hass: HomeAssistant,
    account: TionAccount,
    device_id: str,
    fan_modes: list[str],
    fan_mode: str,
) -> None:
    """Auto is offered only where the room has an auto mode."""
    attributes = _attributes(hass, device_id)

    assert (
        attributes[ClimateEntityCapabilityAttribute.FAN_MODES],
        attributes[ClimateEntityStateAttribute.FAN_MODE],
    ) == (
        fan_modes,
        fan_mode,
    )


@pytest.mark.parametrize(
    ("device_id", "swing_modes", "swing_mode"),
    [
        pytest.param(BREEZER_4S, ["outside", "inside"], "outside", id="4s"),
        pytest.param(BREEZER_3S, ["outside", "inside", "mixed"], "outside", id="3s"),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_swing_modes(
    hass: HomeAssistant, device_id: str, swing_modes: list[str], swing_mode: str
) -> None:
    """Each model offers the flap positions it can take."""
    attributes = _attributes(hass, device_id)

    assert (
        attributes[ClimateEntityCapabilityAttribute.SWING_MODES],
        attributes[ClimateEntityStateAttribute.SWING_MODE],
    ) == (
        swing_modes,
        swing_mode,
    )


@pytest.mark.usefixtures("init_integration")
async def test_o2_offers_no_swing_modes(hass: HomeAssistant) -> None:
    """An O2 shows no flap, though it reports a flap code."""
    attributes = _attributes(hass, BREEZER_O2)

    assert (
        ClimateEntityCapabilityAttribute.SWING_MODES in attributes,
        ClimateEntityStateAttribute.SWING_MODE in attributes,
    ) == (
        False,
        False,
    )


@pytest.mark.usefixtures("init_integration")
async def test_o2_refuses_swing_mode(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    """Setting the flap of an O2 is refused and sends nothing."""
    with pytest.raises(ServiceValidationError):
        await _call(
            hass,
            ClimateService.SET_SWING_MODE,
            BREEZER_O2,
            **{ClimateServiceArgument.SWING_MODE: "inside"},
        )

    assert cloud.calls == []


@pytest.mark.parametrize(
    ("account", "service", "device_id", "data", "calls"),
    [
        pytest.param(
            default_account(),
            ClimateService.TURN_ON,
            BREEZER_3S,
            {},
            [_command(BREEZER_3S, (70, DPKind.BOOL, True))],
            id="turn_on",
        ),
        pytest.param(
            default_account(),
            ClimateService.TURN_OFF,
            BREEZER_4S,
            {},
            [_command(BREEZER_4S, (70, DPKind.BOOL, False))],
            id="turn_off",
        ),
        pytest.param(
            AUTO_ON,
            ClimateService.TURN_OFF,
            BREEZER_4S,
            {},
            [
                ("auto_control", (BEDROOM_ID, {"enabled": False})),
                _command(BREEZER_4S, (70, DPKind.BOOL, False)),
            ],
            id="turn_off_leaves_room_auto",
        ),
        pytest.param(
            AUTO_ON,
            ClimateService.SET_HVAC_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
            [
                ("auto_control", (BEDROOM_ID, {"enabled": False})),
                _command(BREEZER_4S, (70, DPKind.BOOL, False)),
            ],
            id="hvac_off_leaves_room_auto",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_HVAC_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
            [_command(BREEZER_4S, (70, DPKind.BOOL, True), (84, DPKind.INT, 1))],
            id="fan_only_forbids_heating",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_HVAC_MODE,
            BREEZER_3S,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
            [_command(BREEZER_3S, (70, DPKind.BOOL, True), (72, DPKind.BOOL, True))],
            id="heat",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_HVAC_MODE,
            BREEZER_O2,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
            [_command(BREEZER_O2, (70, DPKind.BOOL, True))],
            id="fan_only_without_heater",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_TEMPERATURE,
            BREEZER_4S,
            {ATTR_TEMPERATURE: 20},
            [_command(BREEZER_4S, (130, DPKind.INT, 200))],
            id="temperature",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_TEMPERATURE,
            BREEZER_3S,
            {ATTR_TEMPERATURE: 22, ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
            [
                _command(BREEZER_3S, (70, DPKind.BOOL, True), (72, DPKind.BOOL, True)),
                _command(BREEZER_3S, (130, DPKind.INT, 220)),
            ],
            id="temperature_with_mode",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_FAN_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.FAN_MODE: "2"},
            [_command(BREEZER_4S, (140, DPKind.INT, 2))],
            id="speed",
        ),
        pytest.param(
            AUTO_ON,
            ClimateService.SET_FAN_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.FAN_MODE: "2"},
            [
                ("auto_control", (BEDROOM_ID, {"enabled": False})),
                _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 2)),
            ],
            id="speed_leaves_room_auto",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_FAN_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.FAN_MODE: "auto"},
            [("auto_control", (BEDROOM_ID, {"enabled": True}))],
            id="room_auto",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_SWING_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.SWING_MODE: "inside"},
            [_command(BREEZER_4S, (195, DPKind.INT, 1))],
            id="swing",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_SWING_MODE,
            BREEZER_3S,
            {ClimateServiceArgument.SWING_MODE: "outside"},
            [_command(BREEZER_3S, (195, DPKind.INT, 2))],
            id="3s_swing",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_commands(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    account: TionAccount,
    service: str,
    device_id: str,
    data: dict[str, Any],
    calls: list[tuple[str, Any]],
) -> None:
    """Each action sends its commands, leaving the room's auto mode first."""
    await _call(hass, service, device_id, **data)

    assert cloud.calls == calls


@pytest.mark.usefixtures("init_integration")
async def test_4s_cannot_mix_air(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    """The 4S does not offer mixed air, so Home Assistant refuses it."""
    with pytest.raises(ServiceValidationError):
        await _call(
            hass,
            ClimateService.SET_SWING_MODE,
            BREEZER_4S,
            **{ClimateServiceArgument.SWING_MODE: "mixed"},
        )

    assert cloud.calls == []


@pytest.mark.parametrize("account", [pytest.param(AUTO_ON, id="room_auto_on")])
@pytest.mark.usefixtures("init_integration")
async def test_turn_off_stops_when_leaving_auto_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """If the room's auto mode cannot be left, the breezer is not touched."""
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)

    assert cloud.calls == [("auto_control", (BEDROOM_ID, {"enabled": False}))]
    assert (
        hass.states.get(entity_id(hass, Platform.CLIMATE, BREEZER_4S)).state == "heat"
    )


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


CLIMATE_4S = "climate.bedroom_breezer_4s"
PRESETS = {
    CONF_PRESETS: {
        BREEZER_4S: {
            "sleep": {"type": "manual", "speed": 1},
            "eco": {"type": "local_pid", "min_speed": 1, "max_speed": 2},
            "away": {"type": "unsupported", "min_speed": 1, "max_speed": 3},
        }
    }
}
PID_PRESETS = {**pid_options(), **PRESETS}
ECO_MAY_TURN_OFF = {
    CONF_PRESETS: {
        BREEZER_4S: {"eco": {"type": "local_pid", "min_speed": 0, "max_speed": 2}}
    }
}
AT_1 = _command(BREEZER_4S, (140, DPKind.INT, 1))
AT_3 = _command(BREEZER_4S, (140, DPKind.INT, 3))
ON_AT_1 = _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 1))
ON_AT_3 = _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 3))
LEAVE_ROOM_AUTO = ("auto_control", (BEDROOM_ID, {"enabled": False}))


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

    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )

    assert cloud.calls == [LEAVE_ROOM_AUTO, _command(BREEZER_4S, (140, DPKind.INT, 6))]
    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
        attributes["pid_status"],
    ) == RUNNING


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_fan_mode_again_ends_the_pid_preset(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Picking local PID while a PID preset runs publishes the end of the preset."""
    hass.states.async_set(PID_SENSOR, "400")
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )
    await _preset(hass, "eco")
    cloud.calls.clear()

    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )

    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
        attributes[ClimateEntityStateAttribute.FAN_MODE],
    ) == (
        "none",
        "local_pid",
    )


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
            [("auto_control", (BEDROOM_ID, {"enabled": True}))],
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
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )

    await _call(hass, service, BREEZER_4S, **data)

    assert cloud.calls == calls
    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
    ) == (fan_mode, False)


OFF = _command(BREEZER_4S, (70, DPKind.BOOL, False))
HELD = ("local_pid", False, "inactive")
RUNNING = ("local_pid", True, "running")
THREE = ("3", False, "inactive")
FOUR = ("4", False, "inactive")


def _pid_state(hass: HomeAssistant) -> tuple[str | None, bool, str]:
    attributes = _attributes(hass, BREEZER_4S)
    return (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
        attributes["pid_status"],
    )


async def _fan_mode(hass: HomeAssistant, fan_mode: str) -> None:
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: fan_mode},
    )


async def _pid_interval_passes(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


PRESET_OF = {"pid": "none", "eco": "eco"}


async def _take(hass: HomeAssistant, *steps: str) -> None:
    actions: dict[str, Callable[[], Awaitable[None]]] = {
        "pid": lambda: _fan_mode(hass, "local_pid"),
        "off": lambda: _call(hass, ClimateService.TURN_OFF, BREEZER_4S),
        "on": lambda: _call(hass, ClimateService.TURN_ON, BREEZER_4S),
        "1": lambda: _fan_mode(hass, "1"),
        "4": lambda: _fan_mode(hass, "4"),
        "auto": lambda: _fan_mode(hass, "auto"),
    }
    for step in steps:
        await actions.get(step, partial(_preset, hass, step))()
        await hass.async_block_till_done()


def _seen(cloud: FakeTionCloud, device_id: str, values: Mapping[int, DPValue]) -> None:
    cloud.push(set_values(cloud.account, device_id, values))


async def _never(command: DeviceCommand) -> None:
    await asyncio.Event().wait()


async def _temperature_and_mode(hass: HomeAssistant, hvac_mode: HVACMode) -> None:
    await _call(
        hass,
        ClimateService.SET_TEMPERATURE,
        BREEZER_4S,
        **{ATTR_TEMPERATURE: 20, ClimateServiceArgument.HVAC_MODE: hvac_mode},
    )
    await hass.async_block_till_done()


def _room_auto(cloud: FakeTionCloud, *, enabled: bool) -> None:
    cloud.push(
        set_room_auto(cloud.account, BEDROOM_ID, replace(BEDROOM_AUTO, enabled=enabled))
    )


async def _on_in_ha(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    await _call(hass, ClimateService.TURN_ON, BREEZER_4S)


async def _heat_in_ha(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    await _call(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
    )


async def _toggle_in_ha(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    await _call(hass, ClimateService.TOGGLE, BREEZER_4S)


@pytest.mark.parametrize(
    "turn_on",
    [
        pytest.param(_on_in_ha, id="turn_on"),
        pytest.param(_heat_in_ha, id="hvac_mode"),
        pytest.param(_toggle_in_ha, id="toggle"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_is_held_while_the_breezer_is_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    cloud: FakeTionCloud,
    turn_on: Callable[[HomeAssistant, FakeTionCloud], Awaitable[None]],
) -> None:
    """Turning off stops PID but keeps it picked, turning on starts it at once."""
    hass.states.async_set(PID_SENSOR, "860")
    await _fan_mode(hass, "local_pid")

    await _call(hass, ClimateService.TURN_OFF, BREEZER_4S)
    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF])

    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass, freezer)
    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF])

    await turn_on(hass, cloud)
    await hass.async_block_till_done()
    assert _pid_state(hass) == RUNNING
    assert _attributes(hass, BREEZER_4S)["speed"] == 6


def _preset_mode(hass: HomeAssistant) -> str:
    return _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE]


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
    assert (_pid_state(hass), _preset_mode(hass)) == (("3", False, "inactive"), "none")

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])
    assert cloud.calls == []

    await _take(hass, "on")
    assert (_pid_state(hass), _preset_mode(hass)) == (RUNNING, PRESET_OF[pick])


@pytest.mark.parametrize(
    ("steps", "calls"),
    [
        pytest.param(["none"], [], id="none"),
        pytest.param(["sleep", "none"], [AT_1, AT_3], id="sleep_none"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_presets_over_a_breezer_seen_on(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    steps: list[str],
    calls: list[tuple[str, Any]],
) -> None:
    """A preset returns to the regime before it, not the held one; none is a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "pid", "eco", "off")
    cloud.push(
        set_values(
            cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=True, fan_speed_level=3)
        )
    )
    cloud.calls.clear()

    await _take(hass, *steps)

    assert (_pid_state(hass), _preset_mode(hass)) == (("3", False, "inactive"), "none")
    assert cloud.calls == calls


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


async def _hvac_mode_off(hass: HomeAssistant) -> None:
    await _call(
        hass,
        ClimateService.SET_HVAC_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
    )


async def _toggle(hass: HomeAssistant) -> None:
    await _call(hass, ClimateService.TOGGLE, BREEZER_4S)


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
    hass: HomeAssistant, cloud: FakeTionCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PID picked during the wait for the room's auto mode is held too."""
    hass.states.async_set(PID_SENSOR, "1200")
    release = asyncio.Event()
    leave_auto = cloud.async_set_auto_control

    async def slow_leave_auto(room_id: UUID, **changes: Any) -> None:
        await release.wait()
        await leave_auto(room_id, **changes)

    monkeypatch.setattr(cloud, "async_set_auto_control", slow_leave_auto)
    pick = asyncio.create_task(_fan_mode(hass, "local_pid"))
    await asyncio.sleep(0)
    off = asyncio.create_task(_call(hass, ClimateService.TURN_OFF, BREEZER_4S))
    await asyncio.sleep(0)

    release.set()
    await asyncio.gather(pick, off)
    await hass.async_block_till_done()

    assert _pid_state(hass) == HELD
    assert cloud.calls[-1] == OFF


@pytest.mark.parametrize(
    ("account", "options"), [pytest.param(AUTO_ON, pid_options(), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_speed_pressed_while_pid_is_being_picked(
    hass: HomeAssistant, cloud: FakeTionCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later press has the last word."""
    hass.states.async_set(PID_SENSOR, "1200")
    release = asyncio.Event()
    leave_auto = cloud.async_set_auto_control

    async def slow_leave_auto(room_id: UUID, **changes: Any) -> None:
        await release.wait()
        await leave_auto(room_id, **changes)

    monkeypatch.setattr(cloud, "async_set_auto_control", slow_leave_auto)
    pick = asyncio.create_task(_fan_mode(hass, "local_pid"))
    await asyncio.sleep(0)
    speed = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)

    release.set()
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


@pytest.mark.parametrize(
    "options", [pytest.param(pid_options(pid_min_speed=0), id="may_turn_off")]
)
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


@pytest.mark.parametrize(
    "options", [pytest.param(pid_options(pid_min_speed=0), id="may_turn_off")]
)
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

    assert cloud.calls == [_command(BREEZER_4S, (70, DPKind.BOOL, True))]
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
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )

    cloud.push(
        set_room_auto(cloud.account, BEDROOM_ID, replace(BEDROOM_AUTO, enabled=True))
    )
    await hass.async_block_till_done()

    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
    ) == ("auto", False)


@pytest.mark.parametrize(
    ("options", "preset_modes"),
    [
        pytest.param(PRESETS, ["none", "sleep"], id="without_pid"),
        pytest.param(PID_PRESETS, ["none", "sleep", "eco"], id="with_pid"),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_presets_offered(hass: HomeAssistant, preset_modes: list[str]) -> None:
    """PID presets show only with PID set up; presets of unknown types never."""
    attributes = _attributes(hass, BREEZER_4S)

    assert attributes[ClimateEntityCapabilityAttribute.PRESET_MODES] == preset_modes
    assert attributes[ClimateEntityStateAttribute.PRESET_MODE] == "none"
    assert ClimateEntityFeature.PRESET_MODE in ClimateEntityFeature(
        attributes[ATTR_SUPPORTED_FEATURES]
    )


async def _preset(hass: HomeAssistant, preset_mode: str) -> None:
    await _call(
        hass, ClimateService.SET_PRESET_MODE, BREEZER_4S, preset_mode=preset_mode
    )


@pytest.mark.parametrize(
    ("account", "preset", "enter_calls", "leave_calls"),
    [
        pytest.param(
            default_account(), "sleep", [AT_1], [AT_3], id="manual_from_speed"
        ),
        pytest.param(
            set_values(default_account(), BREEZER_4S, dps(PROFILE_4S, on_off=False)),
            "sleep",
            [AT_1],
            [AT_3],
            id="manual_from_off",
        ),
        pytest.param(
            AUTO_ON,
            "sleep",
            [LEAVE_ROOM_AUTO, ON_AT_1],
            [AT_3],
            id="manual_from_room_auto",
        ),
        pytest.param(
            default_account(),
            "eco",
            [_command(BREEZER_4S, (140, DPKind.INT, 2))],
            [ON_AT_3],
            id="pid_from_speed",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_enter_and_leave(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    preset: str,
    enter_calls: list[tuple[str, Any]],
    leave_calls: list[tuple[str, Any]],
) -> None:
    """A preset runs its regime; leaving it returns to the regime before it."""
    hass.states.async_set(PID_SENSOR, "1200")

    await _preset(hass, preset)
    assert cloud.calls == enter_calls
    assert (
        _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE] == preset
    )

    cloud.calls.clear()
    await _preset(hass, "none")
    assert cloud.calls == leave_calls
    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
        attributes["pid_active"],
    ) == ("none", False)


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_switching_presets_keeps_first_baseline(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Going from preset to preset still returns to the regime before the first."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _preset(hass, "sleep")
    await _preset(hass, "eco")
    cloud.calls.clear()

    await _preset(hass, "none")

    assert cloud.calls == [ON_AT_3]


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_from_local_pid_returns_to_it(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """A preset taken from local PID hands the breezer back to PID."""
    hass.states.async_set(PID_SENSOR, "860")
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "local_pid"},
    )
    await _preset(hass, "sleep")
    assert _attributes(hass, BREEZER_4S)["pid_active"] is False
    cloud.calls.clear()

    await _preset(hass, "none")

    assert cloud.calls == [_command(BREEZER_4S, (140, DPKind.INT, 3))]
    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
    ) == (
        "local_pid",
        "none",
    )


async def _pick_speed(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: "2"},
    )


async def _room_auto_in_the_app(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    cloud.push(
        set_room_auto(cloud.account, BEDROOM_ID, replace(BEDROOM_AUTO, enabled=True))
    )
    await hass.async_block_till_done()


async def _speed_in_the_app(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    cloud.push(
        set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=4))
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("preset", "bypass"),
    [
        pytest.param("sleep", _pick_speed, id="manual_fan_mode"),
        pytest.param("sleep", _room_auto_in_the_app, id="manual_room_auto"),
        pytest.param("sleep", _speed_in_the_app, id="manual_speed_in_the_app"),
        pytest.param("eco", _pick_speed, id="pid_fan_mode"),
        pytest.param("eco", _room_auto_in_the_app, id="pid_room_auto"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_regime_change_ends_preset(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    preset: str,
    bypass: Callable[[HomeAssistant, FakeTionCloud], Awaitable[None]],
) -> None:
    """Changing the regime past the preset ends it without restoring."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _preset(hass, preset)

    await bypass(hass, cloud)
    cloud.calls.clear()
    await _preset(hass, "none")

    assert (
        _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE] == "none"
    )
    assert cloud.calls == []


@pytest.mark.parametrize(
    ("service", "data", "calls"),
    [
        pytest.param(
            ClimateService.SET_PRESET_MODE,
            {ClimateServiceArgument.PRESET_MODE: "sleep"},
            [ON_AT_1],
            id="manual_preset",
        ),
        pytest.param(
            ClimateService.SET_FAN_MODE,
            {ClimateServiceArgument.FAN_MODE: "3"},
            [ON_AT_3],
            id="fan_mode",
        ),
        pytest.param(
            ClimateService.TURN_OFF,
            {},
            [_command(BREEZER_4S, (70, DPKind.BOOL, False))],
            id="turn_off",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_leaving_a_pid_preset_sends_only_the_new_command(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    service: str,
    data: dict[str, Any],
    calls: list[tuple[str, Any]],
) -> None:
    """PID stops before the preset limits go, so it sends no stray speed."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _preset(hass, "eco")
    cloud.calls.clear()

    await _call(hass, service, BREEZER_4S, **data)

    assert cloud.calls == calls


@pytest.mark.parametrize(
    ("steps", "calls", "state", "pid"),
    [
        pytest.param(["eco", "off"], [AT_3], "off", THREE, id="speed_eco_off"),
        pytest.param(["pid", "eco", "off"], [], "off", HELD, id="pid_eco_off"),
        pytest.param(["pid", "off", "sleep"], [], "off", HELD, id="held_sleep"),
        pytest.param(["pid", "off", "eco"], [], "off", HELD, id="held_eco"),
        pytest.param(
            ["pid", "off", "eco", "on"],
            [_command(BREEZER_4S, (140, DPKind.INT, 6))],
            "heat",
            RUNNING,
            id="held_eco_on",
        ),
        pytest.param(
            ["off", "eco", "on"],
            [ON_AT_3],
            "heat",
            ("3", False, "inactive"),
            id="off_eco_on",
        ),
        pytest.param(
            ["eco", "off", "on"],
            [ON_AT_3],
            "heat",
            ("3", False, "inactive"),
            id="speed_eco_off_on",
        ),
        pytest.param(
            ["eco", "off", "eco"], [AT_3], "off", THREE, id="speed_eco_off_eco"
        ),
        pytest.param(
            ["pid", "eco", "off", "sleep"],
            [],
            "off",
            HELD,
            id="pid_eco_off_sleep",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_leaving_a_preset_keeps_a_breezer_turned_off_off(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    steps: list[str],
    calls: list[tuple[str, Any]],
    state: str,
    pid: tuple[str | None, bool, str],
) -> None:
    """Leaving a preset returns to the regime before it, not to its power."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, *steps)
    cloud.calls.clear()

    await _take(hass, "none")

    assert cloud.calls == calls
    assert hass.states.get(CLIMATE_4S).state == state
    assert _pid_state(hass) == pid
    assert (
        _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE] == "none"
    )


@pytest.mark.parametrize(
    ("steps", "speed"),
    [
        pytest.param(["eco", "off", "on"], 2, id="preset"),
        pytest.param(["pid", "eco", "off", "none", "on"], 6, id="own"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_limits_after_turning_on(
    hass: HomeAssistant, cloud: FakeTionCloud, steps: list[str], speed: int
) -> None:
    """A PID preset outlives turning off with its limits; leaving it returns the own."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, *steps[:-1])
    hass.states.async_set(PID_SENSOR, "1200")

    await _take(hass, steps[-1])

    assert _pid_state(hass) == RUNNING
    assert _attributes(hass, BREEZER_4S)["speed"] == speed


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
    monkeypatch: pytest.MonkeyPatch,
    pick: str,
    change: str,
    error: TionConnectionError | None,
    outcome: AbstractContextManager[object],
) -> None:
    """The room's auto mode has the breezer once the change ends."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, pick)
    release = asyncio.Event()
    send = cloud.async_command

    async def answer_late(command: DeviceCommand) -> None:
        await release.wait()
        await send(command)

    monkeypatch.setattr(cloud, "async_command", answer_late)
    cloud.command_error = error
    pressed = asyncio.create_task(_take(hass, change))
    await asyncio.sleep(0)

    _room_auto(cloud, enabled=True)
    release.set()
    with outcome:
        await pressed

    assert (_pid_state(hass), _preset_mode(hass)) == (
        ("auto", False, "inactive"),
        "none",
    )


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_turning_off_during_a_change_that_fails(
    hass: HomeAssistant, cloud: FakeTionCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The off waits for the change to fail, and stops the PID it brings back."""
    hass.states.async_set(PID_SENSOR, "860")
    await _take(hass, "pid")
    fail = asyncio.Event()
    send = cloud.async_command

    async def fail_late(command: DeviceCommand) -> None:
        monkeypatch.setattr(cloud, "async_command", send)
        await fail.wait()
        raise TionConnectionError("lost")

    monkeypatch.setattr(cloud, "async_command", fail_late)
    change = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)
    off = asyncio.create_task(_call(hass, ClimateService.TURN_OFF, BREEZER_4S))
    await asyncio.sleep(0)

    fail.set()
    with pytest.raises(HomeAssistantError):
        await change
    await off
    await hass.async_block_till_done()

    assert (_pid_state(hass), cloud.calls) == (HELD, [OFF])


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
@pytest.mark.usefixtures("init_integration")
async def test_unloading_during_a_change(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change that fails after the unload does not restart PID; a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "pid")
    pid = config_entry.runtime_data.pid
    fail = asyncio.Event()
    send = cloud.async_command

    async def fail_late(command: DeviceCommand) -> None:
        monkeypatch.setattr(cloud, "async_command", send)
        await fail.wait()
        raise TionConnectionError("lost")

    monkeypatch.setattr(cloud, "async_command", fail_late)
    change = asyncio.create_task(_fan_mode(hass, "4"))
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    cloud.calls.clear()
    # A PID that came back would have a new speed to send.
    hass.states.async_set(PID_SENSOR, "860")

    fail.set()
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
    "options",
    [pytest.param({**pid_options(pid_min_speed=0), **PRESETS}, id="may_turn_off")],
)
@pytest.mark.usefixtures("init_integration")
async def test_preset_over_a_breezer_pid_has_turned_off(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID's own off does not hold PID: after the preset it runs on; a guard."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid", "sleep")
    hass.states.async_set(PID_SENSOR, "1200")

    await _take(hass, "none")

    assert _pid_state(hass) == RUNNING
    assert _attributes(hass, BREEZER_4S)["speed"] == 6


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_survives_other_settings(hass: HomeAssistant) -> None:
    """Temperature and the flap are not the fan regime: the preset stays."""
    await _preset(hass, "sleep")

    await _call(
        hass, ClimateService.SET_TEMPERATURE, BREEZER_4S, **{ATTR_TEMPERATURE: 20}
    )
    await _call(
        hass,
        ClimateService.SET_SWING_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.SWING_MODE: "inside"},
    )

    assert _preset_mode(hass) == "sleep"


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_unchanged_when_the_cloud_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """A preset the breezer did not take is not shown as active."""
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _preset(hass, "sleep")

    assert (
        _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE] == "none"
    )


AT_SPEED_1 = set_values(
    default_account(), BREEZER_4S, dps(PROFILE_4S, fan_speed_level=1)
)
AT_SPEED_3_ON = {"type": "manual", "speed": 3, "is_on": True}


@pytest.mark.parametrize(
    ("account", "extra", "fan_mode", "preset_mode", "pid_active"),
    [
        pytest.param(
            default_account(),
            {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            "local_pid",
            "none",
            True,
            id="local_pid",
        ),
        pytest.param(
            AUTO_ON,
            {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            "auto",
            "none",
            False,
            id="local_pid_under_room_auto",
        ),
        pytest.param(
            AT_SPEED_1,
            {
                "pid_active": False,
                "preset_mode": "sleep",
                "preset_baseline": AT_SPEED_3_ON,
            },
            "1",
            "sleep",
            False,
            id="manual_preset",
        ),
        pytest.param(
            default_account(),
            {
                "pid_active": False,
                "preset_mode": "sleep",
                "preset_baseline": AT_SPEED_3_ON,
            },
            "3",
            "none",
            False,
            id="manual_preset_changed_meanwhile",
        ),
        pytest.param(
            default_account(),
            {
                "pid_active": True,
                "preset_mode": "eco",
                "preset_baseline": AT_SPEED_3_ON,
            },
            "local_pid",
            "eco",
            True,
            id="pid_preset",
        ),
        pytest.param(
            AT_SPEED_1,
            {
                "pid_active": False,
                "preset_mode": "boost",
                "preset_baseline": AT_SPEED_3_ON,
            },
            "1",
            "none",
            False,
            id="unknown_preset",
        ),
        pytest.param(
            AT_SPEED_1,
            {
                "pid_active": False,
                "preset_mode": "sleep",
                "preset_baseline": {"type": "auto"},
            },
            "1",
            "none",
            False,
            id="old_baseline",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
async def test_restore(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    extra: dict[str, Any],
    fan_mode: str,
    preset_mode: str,
    pid_active: bool,
) -> None:
    """Local PID and the preset come back after a restart, if still valid."""
    hass.states.async_set(PID_SENSOR, "1200")
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "heat"), extra)])

    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)

    attributes = _attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
        attributes["pid_active"],
    ) == (fan_mode, preset_mode, pid_active)


def _off(account: TionAccount) -> TionAccount:
    return set_values(account, BREEZER_4S, dps(PROFILE_4S, on_off=False))


def _power_unknown(account: TionAccount) -> TionAccount:
    device = account.device(BREEZER_4S)
    assert device is not None
    (power,) = dps(PROFILE_4S, on_off=True)
    return replace_device(
        account,
        BREEZER_4S,
        dps={code: value for code, value in device.dps.items() if code != power},
    )


def _speed_unknown(account: TionAccount) -> TionAccount:
    device = account.device(BREEZER_4S)
    assert device is not None
    (speed,) = dps(PROFILE_4S, fan_speed_level=1)
    return replace_device(
        account,
        BREEZER_4S,
        dps={code: value for code, value in device.dps.items() if code != speed},
    )


HELD_PID = {
    "pid_active": False,
    "held": "local_pid",
    "preset_mode": None,
    "preset_baseline": None,
}
HELD_ECO = {**HELD_PID, "preset_mode": "eco", "preset_baseline": AT_SPEED_3_ON}


@pytest.mark.parametrize(
    ("account", "extra", "pid", "preset_mode", "calls"),
    [
        pytest.param(_off(default_account()), HELD_PID, HELD, "none", [], id="off"),
        pytest.param(
            _off(default_account()), HELD_ECO, HELD, "eco", [], id="preset_off"
        ),
        pytest.param(
            _power_unknown(default_account()),
            HELD_PID,
            HELD,
            "none",
            [],
            id="unknown",
        ),
        pytest.param(
            _off(default_account()),
            {
                "pid_active": True,
                "preset_mode": "eco",
                "preset_baseline": AT_SPEED_3_ON,
            },
            RUNNING,
            "eco",
            [_command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 2))],
            id="stored_by_2026_11_0",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
async def test_restore_held_pid(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    extra: dict[str, Any],
    pid: tuple[str, bool, str],
    preset_mode: str,
    calls: list[tuple[str, Any]],
) -> None:
    """Held PID outlives a restart; stored_by_2026_11_0 is a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "off"), extra)])

    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)

    assert (_pid_state(hass), cloud.calls) == (pid, calls)
    assert _preset_mode(hass) == preset_mode


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param(HELD_PID, id="held"),
        pytest.param({**HELD_PID, "held": None}, id="not_held"),
    ],
)
@pytest.mark.parametrize("pick", ["pid", "eco"])
@pytest.mark.parametrize(
    ("account", "options"),
    [pytest.param(_power_unknown(default_account()), PID_PRESETS, id="unknown")],
)
async def test_picking_pid_while_the_power_is_unknown(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    pick: str,
    extra: dict[str, Any],
) -> None:
    """Picked PID waits until the breezer is known to be on; held is a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "off"), extra)])
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)

    await _take(hass, pick)
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])

    cloud.push(set_values(cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=False)))
    await _pid_interval_passes(hass, freezer)
    assert (_pid_state(hass), _preset_mode(hass)) == (HELD, PRESET_OF[pick])
    assert cloud.calls == []


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
async def test_restore_pid_preset_keeps_its_limits(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """A restored PID preset keeps PID within the preset's limits."""
    hass.states.async_set(PID_SENSOR, "1200")
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(CLIMATE_4S, "heat"),
                {
                    "pid_active": True,
                    "preset_mode": "eco",
                    "preset_baseline": AT_SPEED_3_ON,
                },
            )
        ],
    )

    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)

    assert cloud.calls == [_command(BREEZER_4S, (140, DPKind.INT, 2))]


@pytest.mark.parametrize(
    ("account", "options"),
    [
        pytest.param(
            set_values(
                default_account(), BREEZER_4S, dps(PROFILE_4S, fan_speed_level=1)
            ),
            PRESETS,
            id="without_pid",
        )
    ],
)
async def test_restore_drops_a_pid_baseline_once_pid_is_gone(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """A preset that would return to PID is not restored when PID is gone."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(CLIMATE_4S, "heat"),
                {
                    "pid_active": False,
                    "preset_mode": "sleep",
                    "preset_baseline": {"type": "local_pid"},
                },
            )
        ],
    )

    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)

    assert (
        _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE] == "none"
    )


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
async def test_breezer_turned_on_during_the_restart(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """The speed shows; turning on here starts PID within the preset's limits."""
    hass.states.async_set(PID_SENSOR, "1200")
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "off"), HELD_ECO)])
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
    assert (_pid_state(hass), _preset_mode(hass), cloud.calls) == (
        ("3", False, "inactive"),
        "none",
        [],
    )

    await _take(hass, "on")

    assert (_pid_state(hass), _preset_mode(hass)) == (RUNNING, "eco")
    assert _attributes(hass, BREEZER_4S)["speed"] == 2


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"pid_active": True}, id="running"),
        pytest.param(HELD_PID, id="held"),
    ],
)
@pytest.mark.parametrize(
    ("account", "options"), [pytest.param(_off(AUTO_ON), PID_PRESETS, id="room_auto")]
)
async def test_room_auto_turned_on_during_the_restart(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    extra: dict[str, Any],
) -> None:
    """The room's auto mode wins over PID, running or held."""
    hass.states.async_set(PID_SENSOR, "1200")
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "off"), extra)])
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
    assert (_pid_state(hass), cloud.calls) == (("auto", False, "inactive"), [])

    _room_auto(cloud, enabled=False)

    assert _pid_state(hass) == THREE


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
        await _take(hass, "pid")
        cloud.command_error = TionConnectionError("down")
        with pytest.raises(HomeAssistantError):
            await _take(hass, "off")
        await hass.config_entries.async_unload(config_entry.entry_id)
        reloaded = FakeTionCloud(_off(replace(cloud.account, connected=True)))

        await setup_entry(hass, config_entry, reloaded, auth)

    assert (_pid_state(hass), reloaded.calls) == (HELD, [])


@pytest.mark.parametrize(
    ("account", "options"), [pytest.param(_off(default_account()), {}, id="no_pid")]
)
async def test_restore_held_pid_once_pid_is_gone(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """Removing local PID while it is held leaves the breezer off."""
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "off"), HELD_PID)])

    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)

    attributes = _attributes(hass, BREEZER_4S)
    assert attributes[ClimateEntityStateAttribute.FAN_MODE] == "3"
    assert cloud.calls == []


@pytest.mark.parametrize("options", [pytest.param(pid_options(), id="pid")])
async def test_restored_local_pid_waits_for_its_sensor(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """After a restart PID keeps waiting for a sensor that loads later."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(CLIMATE_4S, "heat"),
                {"pid_active": True, "preset_mode": None, "preset_baseline": None},
            )
        ],
    )
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
    attributes = _attributes(hass, BREEZER_4S)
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

    attributes = _attributes(hass, BREEZER_4S)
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
        await _take(hass, *steps)
        # The stopped fake stays disconnected; the reload gets a new cloud.
        reloaded = FakeTionCloud(replace(cloud.account, connected=True))

        with patch(
            "custom_components.tion.async_create_cloud",
            return_value=(auth, reloaded),
        ):
            assert await hass.config_entries.async_reload(config_entry.entry_id)
            await hass.async_block_till_done()

    assert (_pid_state(hass), _preset_mode(hass)) == (pid, preset_mode)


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


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_outlives_the_temperature_set_in_the_app(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Only the speed and the power are the preset's; a guard."""
    await _take(hass, "sleep")

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, target_temperature=200))

    assert _preset_mode(hass) == "sleep"


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param(["sleep", "4", "1"], id="speed"),
        pytest.param(["sleep", "auto", "1"], id="auto"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_ended_here_does_not_return(
    hass: HomeAssistant, steps: list[str]
) -> None:
    """The breezer runs at the preset's speed again, but not in the preset; a guard."""
    await _take(hass, *steps)

    assert _pid_state(hass) == ("1", False, "inactive")
    assert _preset_mode(hass) == "none"


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_does_not_return_after_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode turned on in the app ends the preset; a guard."""
    await _take(hass, "sleep")

    _room_auto(cloud, enabled=True)
    _room_auto(cloud, enabled=False)

    assert _preset_mode(hass) == "none"


@pytest.mark.parametrize(
    ("pick", "speed"),
    [pytest.param("pid", 6, id="pid"), pytest.param("eco", 2, id="eco")],
)
@pytest.mark.parametrize(
    "options",
    [pytest.param({**pid_options(pid_min_speed=0), **PRESETS}, id="may_turn_off")],
)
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


@pytest.mark.parametrize(
    "options",
    [pytest.param({**pid_options(), **ECO_MAY_TURN_OFF}, id="may_turn_off")],
)
@pytest.mark.usefixtures("init_integration")
async def test_leaving_a_pid_preset_that_turned_the_breezer_off(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The user did not turn the breezer off, so it runs at its old speed."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "eco", "eco")
    assert _shown(hass) == ("heat", "idle", "local_pid", 0)
    cloud.calls.clear()

    await _take(hass, "none")

    assert cloud.calls == [ON_AT_3]


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_steps_in_its_own_limits_after_a_preset(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The first step after leaving a PID preset skips the preset's limits; a guard."""
    hass.states.async_set(PID_SENSOR, "400")
    await _take(hass, "pid", "eco")
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.calls.clear()

    await _take(hass, "none")

    assert cloud.calls == [_command(BREEZER_4S, (140, DPKind.INT, 6))]


@pytest.mark.parametrize(
    ("elsewhere", "preset_mode"),
    [
        pytest.param(FakeTionCloud.app_command, "none", id="app"),
        pytest.param(_seen, "sleep", id="snapshot"),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_while_the_speed_changes_elsewhere(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    elsewhere: Callable[[FakeTionCloud, str, dict[int, DPValue]], None],
    preset_mode: str,
) -> None:
    """The app ends the preset (a guard); a stale report or the remote only hides it."""
    await _take(hass, "sleep")

    elsewhere(cloud, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=3))
    assert _preset_mode(hass) == "none"

    _seen(cloud, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=1))
    assert _preset_mode(hass) == preset_mode


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_cancelled_change_keeps_pid(
    hass: HomeAssistant, cloud: FakeTionCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automation stopped in the middle of a change leaves PID running."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "eco")
    monkeypatch.setattr(cloud, "async_command", _never)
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
    monkeypatch: pytest.MonkeyPatch,
    steps: list[str],
    power: str,
    pid: tuple[str | None, bool, str],
    preset_mode: str,
) -> None:
    """Each waits for the one before; all but twice_none and sleep_off are a guard."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, steps[0])
    send = cloud.async_command

    async def answer_late(command: DeviceCommand) -> None:
        for _ in range(20):
            await asyncio.sleep(0)
        await send(command)

    monkeypatch.setattr(cloud, "async_command", answer_late)
    pressed = []
    for step in steps[1:]:
        pressed.append(asyncio.create_task(_take(hass, step)))
        await asyncio.sleep(0)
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


ENTER_ROOM_AUTO = ("auto_control", (BEDROOM_ID, {"enabled": True}))
PID_MAY_TURN_OFF = pytest.mark.parametrize(
    "options", [pytest.param(pid_options(pid_min_speed=0), id="may_turn_off")]
)


def _shown(hass: HomeAssistant) -> tuple[str, str | None, str | None, int | None]:
    """Return the state, what the breezer does, the fan mode and the speed."""
    state = hass.states.get(CLIMATE_4S)
    assert state is not None
    return (
        state.state,
        state.attributes[ClimateEntityStateAttribute.HVAC_ACTION],
        state.attributes[ClimateEntityStateAttribute.FAN_MODE],
        state.attributes["speed"],
    )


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


ROOM_AUTO_WAITS = ("auto", False, "inactive")


def _room_auto_on(cloud: FakeTionCloud) -> bool:
    room = cloud.account.room(BEDROOM_ID)
    assert room is not None and room.auto is not None
    return room.auto.enabled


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
    assert cloud.calls == [
        _command(BREEZER_4S, (70, DPKind.BOOL, True)),
        ENTER_ROOM_AUTO,
    ]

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

    assert cloud.calls == [_command(BREEZER_4S, (70, DPKind.BOOL, True))]

    _room_auto(cloud, enabled=False)
    await _take(hass, "off")
    assert _pid_state(hass) == THREE


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_off_under_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The auto mode is left but 'off' fails: turning off again makes auto wait."""
    await _take(hass, "auto")
    send = cloud.async_command

    async def fail(command: DeviceCommand) -> None:
        raise TionConnectionError("down")

    monkeypatch.setattr(cloud, "async_command", fail)
    with pytest.raises(HomeAssistantError):
        await _take(hass, "off")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _pid_state(hass) == THREE

    monkeypatch.setattr(cloud, "async_command", send)
    await _take(hass, "off")

    assert hass.states.get(CLIMATE_4S).state == "off"
    assert _pid_state(hass) == ROOM_AUTO_WAITS


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_auto_waits_on_when_the_room_does_not_take_it(
    hass: HomeAssistant, cloud: FakeTionCloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The breezer is on, the auto mode is not: auto waits for the next turn-on."""
    await _take(hass, "auto", "off")
    write = cloud.async_set_auto_control

    async def fail(room_id: UUID, **changes: Any) -> None:
        raise TionConnectionError("down")

    monkeypatch.setattr(cloud, "async_set_auto_control", fail)
    with pytest.raises(HomeAssistantError):
        await _take(hass, "on")
    assert hass.states.get(CLIMATE_4S).state == "heat"
    assert _pid_state(hass) == THREE

    monkeypatch.setattr(cloud, "async_set_auto_control", write)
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
    assert cloud.calls == [_command(BREEZER_4S, (70, DPKind.BOOL, True))]
    assert _attributes(hass, BREEZER_4S)["speed"] == speed


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_leaving_of_a_manual_preset(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The breezer still runs as the preset says; a guard."""
    await _take(hass, "sleep")
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await _take(hass, "none")

    assert (_pid_state(hass)[0], _preset_mode(hass)) == ("1", "sleep")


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

    assert cloud.calls == [_command(BREEZER_4S, (70, DPKind.BOOL, True))]
    assert _attributes(hass, BREEZER_4S)["speed"] == 3


@pytest.mark.parametrize(
    ("account", "options"),
    [pytest.param(_power_unknown(default_account()), pid_options(), id="unknown")],
)
async def test_turning_on_while_the_power_is_unknown(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """PID cannot step without the power, so turning on is sent from here."""
    hass.states.async_set(PID_SENSOR, "1200")
    extra = {"pid_active": True, "preset_mode": None, "preset_baseline": None}
    mock_restore_cache_with_extra_data(hass, [(State(CLIMATE_4S, "heat"), extra)])
    with patch("custom_components.tion.PLATFORMS", [Platform.CLIMATE]):
        await setup_entry(hass, config_entry, cloud, auth)
    state = hass.states.get(CLIMATE_4S)
    assert state is not None
    assert state.state == STATE_UNKNOWN
    assert state.attributes.get(ClimateEntityStateAttribute.HVAC_ACTION) is None

    await _take(hass, "on")

    assert cloud.calls[0] == _command(BREEZER_4S, (70, DPKind.BOOL, True))


@pytest.mark.parametrize("account", [pytest.param(_off(AUTO_ON), id="room_auto")])
@pytest.mark.parametrize("options", [pytest.param(PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_over_a_fan_stopped_by_the_room_auto(hass: HomeAssistant) -> None:
    """The climate was on, so leaving the preset leaves the breezer running."""
    await _take(hass, "sleep", "none")

    assert _shown(hass) == ("heat", "heating", "3", 3)


TWO_IN_A_ROOM = replace_device(AUTO_ON, BREEZER_3S, room_id=BEDROOM_ID)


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
    "command",
    [
        pytest.param(dps(PROFILE_4S, on_off=False), id="off"),
        pytest.param(
            dps(PROFILE_4S, on_off=False, fan_speed_level=1), id="off_with_speed"
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_outlives_turning_off_in_the_app(
    hass: HomeAssistant, cloud: FakeTionCloud, command: Mapping[int, DPValue]
) -> None:
    """Off is not a regime; turning on in the app is, as before."""
    await _take(hass, "sleep")

    cloud.app_command(BREEZER_4S, command)
    assert _shown(hass)[0] == "off"
    assert (_pid_state(hass)[0], _preset_mode(hass)) == ("1", "sleep")

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, on_off=True))
    assert (_pid_state(hass)[0], _preset_mode(hass)) == ("1", "none")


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
    ("preset", "calls"),
    [
        pytest.param(
            "eco", [_command(BREEZER_4S, (70, DPKind.BOOL, True))], id="pid_preset"
        ),
        pytest.param("sleep", [], id="manual_preset"),
    ],
)
@pytest.mark.parametrize(
    ("account", "options"),
    [pytest.param(_speed_unknown(default_account()), PID_PRESETS, id="no_speed")],
)
@pytest.mark.usefixtures("init_integration")
async def test_leaving_a_preset_picked_at_an_unknown_speed(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    preset: str,
    calls: list[tuple[str, Any]],
) -> None:
    """There is no speed to return to; only PID may have left the fan stopped.

    pid_preset is a guard.
    """
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, preset)
    assert _preset_mode(hass) == preset
    cloud.calls.clear()

    await _take(hass, "none")

    assert cloud.calls == calls
    assert _preset_mode(hass) == "none"


def _stopped_by_the_room_auto(account: TionAccount) -> TionAccount:
    return set_values(
        account, BREEZER_4S, dps(PROFILE_4S, on_off=False, fan_speed_level=0)
    )


@pytest.mark.parametrize(
    "account", [pytest.param(_stopped_by_the_room_auto(AUTO_ON), id="room_auto")]
)
@pytest.mark.usefixtures("init_integration")
async def test_room_auto_left_while_the_fan_stands(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The cloud leaves speed 0 behind; a 4S that is turned on then runs at 1."""
    assert _shown(hass) == ("heat", "idle", "auto", 0)

    cloud.push(
        set_room_auto(cloud.account, BEDROOM_ID, replace(BEDROOM_AUTO, enabled=False))
    )
    await hass.async_block_till_done()

    assert _shown(hass) == ("off", "off", "1", 0)

    cloud.calls.clear()
    await _call(hass, "turn_on", BREEZER_4S)

    assert cloud.calls == [_command(BREEZER_4S, (70, DPKind.BOOL, True))]


@pytest.mark.parametrize(
    "account",
    [
        pytest.param(
            set_values(
                default_account(),
                BREEZER_4S,
                dps(PROFILE_4S, on_off=True, fan_speed_level=0),
            ),
            id="on_at_0",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_running_breezer_that_reports_speed_0(hass: HomeAssistant) -> None:
    """A 4S reports it for a moment after it is turned on, then goes to 1."""
    assert _shown(hass) == ("heat", "heating", "1", 0)


@pytest.mark.parametrize(
    "account", [pytest.param(_stopped_by_the_room_auto(AUTO_ON), id="room_auto")]
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_leaving_a_preset_picked_over_a_fan_the_room_auto_stopped(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Speed 0 is not a speed to return to."""
    hass.states.async_set(PID_SENSOR, "1200")
    await _take(hass, "eco")
    cloud.calls.clear()

    await _take(hass, "none")

    assert cloud.calls == [
        _command(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 1))
    ]
    assert _shown(hass)[2:] == ("1", 1)
