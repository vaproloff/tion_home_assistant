"""Tests for the modes, temperature, flap and commands of the climate entity."""

import asyncio
import logging
from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.tion.api import TionAccount, TionApiError, TionCommandError
from custom_components.tion.api.datapoints import DPKind
from homeassistant.components.climate import (
    FAN_AUTO,
    ClimateEntityCapabilityAttribute,
    ClimateEntityFeature,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES, ATTR_TEMPERATURE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from ..api.payloads import PROFILE_3S, PROFILE_4S  # noqa: TID251, TID252
from ..common import entity_id  # noqa: TID251, TID252
from ..fake_cloud import (  # noqa: TID251, TID252
    BEDROOM_ID,
    BREEZER_3S,
    BREEZER_4S,
    BREEZER_O2,
    FakeTionCloud,
    default_account,
    dps,
    replace_device,
    set_room_auto,
    set_values,
)
from .common import (  # noqa: TID251
    AUTO_ON,
    ENTER_ROOM_AUTO,
    LEAVE_ROOM_AUTO,
    OFF,
    call_climate,
    climate_attributes,
    command_call,
    set_fan_mode,
    shown_climate,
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
    attributes = climate_attributes(hass, device_id)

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
    attributes = climate_attributes(hass, device_id)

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
    attributes = climate_attributes(hass, device_id)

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
    attributes = climate_attributes(hass, BREEZER_O2)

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
        await call_climate(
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
            [command_call(BREEZER_3S, (70, DPKind.BOOL, True))],
            id="turn_on",
        ),
        pytest.param(
            default_account(),
            ClimateService.TURN_OFF,
            BREEZER_4S,
            {},
            [OFF],
            id="turn_off",
        ),
        pytest.param(
            AUTO_ON,
            ClimateService.TURN_OFF,
            BREEZER_4S,
            {},
            [LEAVE_ROOM_AUTO, OFF],
            id="turn_off_leaves_room_auto",
        ),
        pytest.param(
            AUTO_ON,
            ClimateService.SET_HVAC_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.OFF},
            [LEAVE_ROOM_AUTO, OFF],
            id="hvac_off_leaves_room_auto",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_HVAC_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
            [command_call(BREEZER_4S, (70, DPKind.BOOL, True), (84, DPKind.INT, 1))],
            id="fan_only_forbids_heating",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_HVAC_MODE,
            BREEZER_3S,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
            [
                command_call(
                    BREEZER_3S, (70, DPKind.BOOL, True), (72, DPKind.BOOL, True)
                )
            ],
            id="heat",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_HVAC_MODE,
            BREEZER_O2,
            {ClimateServiceArgument.HVAC_MODE: HVACMode.FAN_ONLY},
            [command_call(BREEZER_O2, (70, DPKind.BOOL, True))],
            id="fan_only_without_heater",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_TEMPERATURE,
            BREEZER_4S,
            {ATTR_TEMPERATURE: 20},
            [command_call(BREEZER_4S, (130, DPKind.INT, 200))],
            id="temperature",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_TEMPERATURE,
            BREEZER_3S,
            {ATTR_TEMPERATURE: 22, ClimateServiceArgument.HVAC_MODE: HVACMode.HEAT},
            [
                command_call(
                    BREEZER_3S, (70, DPKind.BOOL, True), (72, DPKind.BOOL, True)
                ),
                command_call(BREEZER_3S, (130, DPKind.INT, 220)),
            ],
            id="temperature_with_mode",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_FAN_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.FAN_MODE: "2"},
            [command_call(BREEZER_4S, (140, DPKind.INT, 2))],
            id="speed",
        ),
        pytest.param(
            AUTO_ON,
            ClimateService.SET_FAN_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.FAN_MODE: "2"},
            [
                LEAVE_ROOM_AUTO,
                command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 2)),
            ],
            id="speed_leaves_room_auto",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_FAN_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.FAN_MODE: "auto"},
            [ENTER_ROOM_AUTO],
            id="room_auto",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_SWING_MODE,
            BREEZER_4S,
            {ClimateServiceArgument.SWING_MODE: "inside"},
            [command_call(BREEZER_4S, (195, DPKind.INT, 1))],
            id="swing",
        ),
        pytest.param(
            default_account(),
            ClimateService.SET_SWING_MODE,
            BREEZER_3S,
            {ClimateServiceArgument.SWING_MODE: "outside"},
            [command_call(BREEZER_3S, (195, DPKind.INT, 2))],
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
    await call_climate(hass, service, device_id, **data)

    assert cloud.calls == calls


@pytest.mark.usefixtures("init_integration")
async def test_4s_cannot_mix_air(hass: HomeAssistant, cloud: FakeTionCloud) -> None:
    """The 4S does not offer mixed air, so Home Assistant refuses it."""
    with pytest.raises(ServiceValidationError):
        await call_climate(
            hass,
            ClimateService.SET_SWING_MODE,
            BREEZER_4S,
            **{ClimateServiceArgument.SWING_MODE: "mixed"},
        )

    assert cloud.calls == []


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
    assert shown_climate(hass) == ("heat", "heating", "1", 0)


@pytest.mark.usefixtures("init_integration")
async def test_cloud_error_carries_no_cloud_text(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The cloud's own words stay out of the translated message."""
    cloud.command_error = TionApiError("raw text")

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_climate(hass, ClimateService.TURN_ON, BREEZER_3S)

    assert exc_info.value.translation_key == "cloud_error"
    assert exc_info.value.translation_placeholders is None
    assert "raw text" not in str(exc_info.value)


@pytest.mark.usefixtures("init_integration")
async def test_command_rejected_names_the_device_only(
    hass: HomeAssistant, cloud: FakeTionCloud, caplog: pytest.LogCaptureFixture
) -> None:
    """The message names the breezer; the code and text of the refusal are logged."""
    caplog.set_level(logging.DEBUG, logger="custom_components.tion")
    cloud.command_error = TionCommandError(7, "raw text")

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_climate(hass, ClimateService.TURN_ON, BREEZER_3S)

    assert exc_info.value.translation_key == "command_rejected"
    assert exc_info.value.translation_placeholders == {"device": "Breezer 3S"}
    assert "raw text" not in str(exc_info.value)
    assert (
        "custom_components.tion.entity",
        logging.DEBUG,
        f"Device {BREEZER_3S} rejected a command (code 7): raw text",
    ) in caplog.record_tuples


@pytest.mark.parametrize(
    ("fan_mode", "account_then", "translation_key"),
    [
        pytest.param(
            FAN_AUTO,
            replace_device(default_account(), BREEZER_4S, room_id=None),
            "no_room_auto",
            id="room_gone",
        ),
        pytest.param(
            FAN_AUTO,
            set_room_auto(default_account(), BEDROOM_ID, None),
            "no_room_auto",
            id="room_auto_gone",
        ),
        pytest.param(
            "6",
            set_values(
                default_account(), BREEZER_4S, dps(PROFILE_4S, fan_speed_maxavail=4)
            ),
            "speed_out_of_range",
            id="top_speed_dropped",
        ),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_fan_mode_gone_while_it_waits(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    fan_mode: str,
    account_then: TionAccount,
    translation_key: str,
) -> None:
    """A fan mode that waits for another change fails by name if it is gone by then."""
    cloud.hold = asyncio.Event()
    first = asyncio.create_task(set_fan_mode(hass, "2"))
    await asyncio.sleep(0)
    waiting = asyncio.create_task(set_fan_mode(hass, fan_mode))
    await asyncio.sleep(0)

    cloud.push(account_then)
    cloud.hold.set()
    await first

    with pytest.raises(HomeAssistantError) as exc_info:
        await waiting
    assert exc_info.type is HomeAssistantError
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == {"device": "Breezer 4S"}


@pytest.mark.parametrize("account", [pytest.param(AUTO_ON, id="auto_on")])
@pytest.mark.usefixtures("init_integration")
async def test_breezer_gone_during_a_change(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """A breezer that leaves the account while it is turned off is named."""
    cloud.hold = asyncio.Event()
    turn_off = asyncio.create_task(
        call_climate(hass, ClimateService.TURN_OFF, BREEZER_4S)
    )
    await asyncio.sleep(0)
    assert cloud.calls == [LEAVE_ROOM_AUTO]

    cloud.push(replace_device(cloud.account, BREEZER_4S, id="GONE000001"))
    cloud.hold.set()

    with pytest.raises(HomeAssistantError) as exc_info:
        await turn_off
    assert exc_info.type is HomeAssistantError
    assert exc_info.value.translation_key == "device_not_found"
    assert exc_info.value.translation_placeholders == {"device": "Breezer 4S"}
