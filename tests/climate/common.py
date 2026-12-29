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


def _command(device_id: str, *values: tuple[int, DPKind, Any]) -> tuple[str, Any]:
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
ON = _command(BREEZER_4S, (70, DPKind.BOOL, True))
OFF = _command(BREEZER_4S, (70, DPKind.BOOL, False))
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


def _attributes(hass: HomeAssistant, device_id: str) -> dict[str, Any]:
    return dict(
        hass.states.get(entity_id(hass, Platform.CLIMATE, device_id)).attributes
    )


def _pid_state(hass: HomeAssistant) -> tuple[str | None, bool, str]:
    attributes = _attributes(hass, BREEZER_4S)
    return (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
        attributes["pid_status"],
    )


def _preset_mode(hass: HomeAssistant) -> str:
    return _attributes(hass, BREEZER_4S)[ClimateEntityStateAttribute.PRESET_MODE]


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


async def _call(hass: HomeAssistant, service: str, device_id: str, **data: Any) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        service,
        {ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, device_id), **data},
        blocking=True,
    )


async def _fan_mode(hass: HomeAssistant, fan_mode: str) -> None:
    await _call(
        hass,
        ClimateService.SET_FAN_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.FAN_MODE: fan_mode},
    )


async def _preset(hass: HomeAssistant, preset_mode: str) -> None:
    await _call(
        hass, ClimateService.SET_PRESET_MODE, BREEZER_4S, preset_mode=preset_mode
    )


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


def _room_auto(cloud: FakeTionCloud, *, enabled: bool) -> None:
    cloud.push(
        set_room_auto(cloud.account, BEDROOM_ID, replace(BEDROOM_AUTO, enabled=enabled))
    )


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


def _stopped_by_the_room_auto(account: TionAccount) -> TionAccount:
    return set_values(
        account, BREEZER_4S, dps(PROFILE_4S, on_off=False, fan_speed_level=0)
    )


def _restored(
    state: str, extra: Mapping[str, Any]
) -> list[tuple[State, Mapping[str, Any]]]:
    """Return what the 4S climate stored before the restart."""
    return [(State(CLIMATE_4S, state), extra)]
