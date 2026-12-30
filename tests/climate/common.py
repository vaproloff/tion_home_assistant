"""Constants and helpers of the climate tests."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from custom_components.tion.api import DeviceCommand, TionAccount
from custom_components.tion.api.datapoints import DPKind, DPValue
from custom_components.tion.const import CONF_PRESETS
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, State

from ..api.payloads import PROFILE_4S  # noqa: TID251, TID252
from ..common import entity_id, pid_options  # noqa: TID251, TID252
from ..fake_cloud import (  # noqa: TID251, TID252
    BEDROOM_AUTO,
    BEDROOM_ID,
    BREEZER_4S,
    FakeTionCloud,
    default_account,
    dps,
    replace_device,
    set_room_auto,
    set_values,
)

CLIMATE_4S = "climate.bedroom_breezer_4s"
RENAMED_CLIMATE = "climate.breezer"


def command_call(device_id: str, *values: tuple[int, DPKind, Any]) -> tuple[str, Any]:
    """Return the call the fake cloud records for a command."""
    return (
        "command",
        DeviceCommand(device_id, tuple(DPValue(*value) for value in values)),
    )


AUTO_ON = set_room_auto(
    default_account(), BEDROOM_ID, replace(BEDROOM_AUTO, enabled=True)
)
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
PID_PRESETS_MAY_TURN_OFF = pytest.mark.parametrize(
    "options",
    [pytest.param({**pid_options(pid_min_speed=0), **PRESETS}, id="may_turn_off")],
)
ON = command_call(BREEZER_4S, (70, DPKind.BOOL, True))
OFF = command_call(BREEZER_4S, (70, DPKind.BOOL, False))
LEAVE_ROOM_AUTO = ("auto_control", (BEDROOM_ID, {"enabled": False}))
ENTER_ROOM_AUTO = ("auto_control", (BEDROOM_ID, {"enabled": True}))
HELD = ("local_pid", False, "inactive")
RUNNING = ("local_pid", True, "running")
THREE = ("3", False, "inactive")
HELD_PID = {
    "pid_active": False,
    "held": "local_pid",
    "preset_mode": None,
    "preset_baseline": None,
}


def climate_attributes(hass: HomeAssistant, device_id: str) -> dict[str, Any]:
    """Return the attributes of a breezer's climate."""
    return dict(
        hass.states.get(entity_id(hass, Platform.CLIMATE, device_id)).attributes
    )


def pid_state(hass: HomeAssistant) -> tuple[str | None, bool, str]:
    """Return the fan mode of the 4S, whether PID runs and its status."""
    attributes = climate_attributes(hass, BREEZER_4S)
    return (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
        attributes["pid_status"],
    )


def current_preset(hass: HomeAssistant) -> str:
    """Return the preset mode of the 4S."""
    return climate_attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE]


def shown_climate(
    hass: HomeAssistant,
) -> tuple[str, str | None, str | None, int | None]:
    """Return the state, what the breezer does, the fan mode and the speed."""
    state = hass.states.get(CLIMATE_4S)
    assert state is not None
    return (
        state.state,
        state.attributes[ClimateEntityStateAttribute.HVAC_ACTION],
        state.attributes[ClimateEntityStateAttribute.FAN_MODE],
        state.attributes["speed"],
    )


async def call_climate(
    hass: HomeAssistant, service: str, device_id: str, **data: Any
) -> None:
    """Call a climate service on a breezer."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        service,
        {ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, device_id), **data},
        blocking=True,
    )


async def set_fan_mode(hass: HomeAssistant, fan_mode: str) -> None:
    """Set the fan mode of the 4S."""
    await call_climate(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: fan_mode},
    )


async def set_preset(hass: HomeAssistant, preset_mode: str) -> None:
    """Set the preset mode of the 4S."""
    await call_climate(
        hass, ClimateService.SET_PRESET_MODE, BREEZER_4S, preset_mode=preset_mode
    )


async def take_steps(hass: HomeAssistant, *steps: str) -> None:
    """Turn the 4S off or on, or pick its fan mode or preset, step by step."""
    actions: dict[str, Callable[[], Awaitable[None]]] = {
        "pid": lambda: set_fan_mode(hass, "local_pid"),
        "off": lambda: call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S),
        "on": lambda: call_climate(hass, ClimateService.TURN_ON, BREEZER_4S),
        "1": lambda: set_fan_mode(hass, "1"),
        "4": lambda: set_fan_mode(hass, "4"),
        "auto": lambda: set_fan_mode(hass, "auto"),
    }
    for step in steps:
        await actions.get(step, partial(set_preset, hass, step))()
        await hass.async_block_till_done()


def push_room_auto(cloud: FakeTionCloud, *, enabled: bool) -> None:
    """Turn the room's auto mode on or off, as seen from the cloud."""
    cloud.push(
        set_room_auto(cloud.account, BEDROOM_ID, replace(BEDROOM_AUTO, enabled=enabled))
    )


def powered_off(account: TionAccount) -> TionAccount:
    """Return the account with the 4S turned off."""
    return set_values(account, BREEZER_4S, dps(PROFILE_4S, on_off=False))


def without_power(account: TionAccount) -> TionAccount:
    """Return the account with a 4S that does not report its power."""
    device = account.device(BREEZER_4S)
    assert device is not None
    (power,) = dps(PROFILE_4S, on_off=True)
    return replace_device(
        account,
        BREEZER_4S,
        dps={code: value for code, value in device.dps.items() if code != power},
    )


def stopped_by_the_room_auto(account: TionAccount) -> TionAccount:
    """Return the account with the 4S off and its fan at speed 0."""
    return set_values(
        account, BREEZER_4S, dps(PROFILE_4S, on_off=False, fan_speed_level=0)
    )


def restored_climate(
    state: HVACMode, extra: Mapping[str, Any]
) -> list[tuple[State, Mapping[str, Any]]]:
    """Return what the 4S climate stored before the restart."""
    return [(State(CLIMATE_4S, state), extra)]
