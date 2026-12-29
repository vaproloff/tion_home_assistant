"""Tests for the presets of the climate entity."""

from collections.abc import Callable, Mapping
from typing import Any

import pytest

from custom_components.tion.api import TionAccount, TionConnectionError
from custom_components.tion.api.datapoints import DPKind, DPValue
from custom_components.tion.const import CONF_PRESETS
from homeassistant.components.climate import (
    ClimateEntityCapabilityAttribute,
    ClimateEntityFeature,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
)
from homeassistant.const import ATTR_SUPPORTED_FEATURES, ATTR_TEMPERATURE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from ..api.payloads import PROFILE_4S  # noqa: TID251, TID252
from ..common import PID_SENSOR, pid_options  # noqa: TID251, TID252
from ..fake_cloud import (  # noqa: TID251, TID252
    BREEZER_4S,
    FakeTionCloud,
    default_account,
    dps,
    replace_device,
    set_values,
)
from .common import (  # noqa: TID251
    AUTO_ON,
    CLIMATE_4S,
    HELD,
    LEAVE_ROOM_AUTO,
    OFF,
    ON,
    PID_PRESETS,
    PID_PRESETS_MAY_TURN_OFF,
    PRESETS,
    RUNNING,
    THREE,
    call_climate,
    climate_attributes,
    command_call,
    current_preset,
    pid_state,
    powered_off,
    push_room_auto,
    set_fan_mode,
    set_preset,
    shown_climate,
    stopped_by_the_room_auto,
    take_steps,
)

ECO_MAY_TURN_OFF = {
    CONF_PRESETS: {
        BREEZER_4S: {"eco": {"type": "local_pid", "min_speed": 0, "max_speed": 2}}
    }
}
AT_1 = command_call(BREEZER_4S, (140, DPKind.INT, 1))
AT_3 = command_call(BREEZER_4S, (140, DPKind.INT, 3))
ON_AT_1 = command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 1))
ON_AT_3 = command_call(BREEZER_4S, (70, DPKind.BOOL, True), (140, DPKind.INT, 3))


def _seen(cloud: FakeTionCloud, device_id: str, values: Mapping[int, DPValue]) -> None:
    cloud.push(set_values(cloud.account, device_id, values))


def _speed_unknown(account: TionAccount) -> TionAccount:
    device = account.device(BREEZER_4S)
    assert device is not None
    (speed,) = dps(PROFILE_4S, fan_speed_level=1)
    return replace_device(
        account,
        BREEZER_4S,
        dps={code: value for code, value in device.dps.items() if code != speed},
    )


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_local_pid_fan_mode_again_ends_the_pid_preset(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Picking local PID while a PID preset runs publishes the end of the preset."""
    hass.states.async_set(PID_SENSOR, "400")
    await set_fan_mode(hass, "local_pid")
    await set_preset(hass, "eco")
    cloud.calls.clear()

    await set_fan_mode(hass, "local_pid")

    attributes = climate_attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
        attributes[ClimateEntityStateAttribute.FAN_MODE],
    ) == (
        "none",
        "local_pid",
    )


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
    await take_steps(hass, "pid", "eco", "off")
    cloud.push(
        set_values(
            cloud.account, BREEZER_4S, dps(PROFILE_4S, on_off=True, fan_speed_level=3)
        )
    )
    cloud.calls.clear()

    await take_steps(hass, *steps)

    assert (pid_state(hass), current_preset(hass)) == (THREE, "none")
    assert cloud.calls == calls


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
    attributes = climate_attributes(hass, BREEZER_4S)

    assert attributes[ClimateEntityCapabilityAttribute.PRESET_MODES] == preset_modes
    assert attributes[ClimateEntityStateAttribute.PRESET_MODE] == "none"
    assert ClimateEntityFeature.PRESET_MODE in ClimateEntityFeature(
        attributes[ATTR_SUPPORTED_FEATURES]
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
            [command_call(BREEZER_4S, (140, DPKind.INT, 2))],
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

    await set_preset(hass, preset)
    assert cloud.calls == enter_calls
    assert current_preset(hass) == preset

    cloud.calls.clear()
    await set_preset(hass, "none")
    assert cloud.calls == leave_calls
    attributes = climate_attributes(hass, BREEZER_4S)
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
    await set_preset(hass, "sleep")
    await set_preset(hass, "eco")
    cloud.calls.clear()

    await set_preset(hass, "none")

    assert cloud.calls == [ON_AT_3]


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_from_local_pid_returns_to_it(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """A preset taken from local PID hands the breezer back to PID."""
    hass.states.async_set(PID_SENSOR, "860")
    await set_fan_mode(hass, "local_pid")
    await set_preset(hass, "sleep")
    assert climate_attributes(hass, BREEZER_4S)["pid_active"] is False
    cloud.calls.clear()

    await set_preset(hass, "none")

    assert cloud.calls == [AT_3]
    attributes = climate_attributes(hass, BREEZER_4S)
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes[ClimateEntityStateAttribute.PRESET_MODE],
    ) == (
        "local_pid",
        "none",
    )


@pytest.mark.parametrize(
    ("preset", "bypass"),
    [
        pytest.param(
            "sleep",
            lambda hass, cloud: hass.async_create_task(set_fan_mode(hass, "2")),
            id="manual_fan_mode",
        ),
        pytest.param(
            "sleep",
            lambda hass, cloud: push_room_auto(cloud, enabled=True),
            id="manual_room_auto",
        ),
        pytest.param(
            "sleep",
            lambda hass, cloud: _seen(
                cloud, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=4)
            ),
            id="manual_speed_in_the_app",
        ),
        pytest.param(
            "eco",
            lambda hass, cloud: hass.async_create_task(set_fan_mode(hass, "2")),
            id="pid_fan_mode",
        ),
        pytest.param(
            "eco",
            lambda hass, cloud: push_room_auto(cloud, enabled=True),
            id="pid_room_auto",
        ),
    ],
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_regime_change_ends_preset(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    preset: str,
    bypass: Callable[[HomeAssistant, FakeTionCloud], object],
) -> None:
    """Changing the regime past the preset ends it without restoring."""
    hass.states.async_set(PID_SENSOR, "1200")
    await set_preset(hass, preset)

    bypass(hass, cloud)
    await hass.async_block_till_done()
    cloud.calls.clear()
    await set_preset(hass, "none")

    assert current_preset(hass) == "none"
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
            [OFF],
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
    await set_preset(hass, "eco")
    cloud.calls.clear()

    await call_climate(hass, service, BREEZER_4S, **data)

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
            [command_call(BREEZER_4S, (140, DPKind.INT, 6))],
            "heat",
            RUNNING,
            id="held_eco_on",
        ),
        pytest.param(
            ["off", "eco", "on"],
            [ON_AT_3],
            "heat",
            THREE,
            id="off_eco_on",
        ),
        pytest.param(
            ["eco", "off", "on"],
            [ON_AT_3],
            "heat",
            THREE,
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
    await take_steps(hass, *steps)
    cloud.calls.clear()

    await take_steps(hass, "none")

    assert cloud.calls == calls
    assert hass.states.get(CLIMATE_4S).state == state
    assert pid_state(hass) == pid
    assert current_preset(hass) == "none"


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
    await take_steps(hass, *steps[:-1])
    hass.states.async_set(PID_SENSOR, "1200")

    await take_steps(hass, steps[-1])

    assert pid_state(hass) == RUNNING
    assert climate_attributes(hass, BREEZER_4S)["speed"] == speed


@PID_PRESETS_MAY_TURN_OFF
@pytest.mark.usefixtures("init_integration")
async def test_preset_over_a_breezer_pid_has_turned_off(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """PID's own off does not hold PID: after the preset it runs on; a guard."""
    hass.states.async_set(PID_SENSOR, "400")
    await take_steps(hass, "pid", "sleep")
    hass.states.async_set(PID_SENSOR, "1200")

    await take_steps(hass, "none")

    assert pid_state(hass) == RUNNING
    assert climate_attributes(hass, BREEZER_4S)["speed"] == 6


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_survives_other_settings(hass: HomeAssistant) -> None:
    """Temperature and the flap are not the fan regime: the preset stays."""
    await set_preset(hass, "sleep")

    await call_climate(
        hass, ClimateService.SET_TEMPERATURE, BREEZER_4S, **{ATTR_TEMPERATURE: 20}
    )
    await call_climate(
        hass,
        ClimateService.SET_SWING_MODE,
        BREEZER_4S,
        **{ClimateServiceArgument.SWING_MODE: "inside"},
    )

    assert current_preset(hass) == "sleep"


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_unchanged_when_the_cloud_fails(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """A preset the breezer did not take is not shown as active."""
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await set_preset(hass, "sleep")

    assert current_preset(hass) == "none"


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_outlives_the_temperature_set_in_the_app(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Only the speed and the power are the preset's; a guard."""
    await take_steps(hass, "sleep")

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, target_temperature=200))

    assert current_preset(hass) == "sleep"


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
    await take_steps(hass, *steps)

    assert pid_state(hass) == ("1", False, "inactive")
    assert current_preset(hass) == "none"


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_manual_preset_does_not_return_after_the_room_auto(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The room's auto mode turned on in the app ends the preset; a guard."""
    await take_steps(hass, "sleep")

    push_room_auto(cloud, enabled=True)
    push_room_auto(cloud, enabled=False)

    assert current_preset(hass) == "none"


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
    await take_steps(hass, "eco", "eco")
    assert shown_climate(hass) == ("heat", "idle", "local_pid", 0)
    cloud.calls.clear()

    await take_steps(hass, "none")

    assert cloud.calls == [ON_AT_3]


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_pid_steps_in_its_own_limits_after_a_preset(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The first step after leaving a PID preset skips the preset's limits; a guard."""
    hass.states.async_set(PID_SENSOR, "400")
    await take_steps(hass, "pid", "eco")
    hass.states.async_set(PID_SENSOR, "1200")
    cloud.calls.clear()

    await take_steps(hass, "none")

    assert cloud.calls == [command_call(BREEZER_4S, (140, DPKind.INT, 6))]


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
    await take_steps(hass, "sleep")

    elsewhere(cloud, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=3))
    assert current_preset(hass) == "none"

    _seen(cloud, BREEZER_4S, dps(PROFILE_4S, fan_speed_level=1))
    assert current_preset(hass) == preset_mode


@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_failed_leaving_of_a_manual_preset(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """The breezer still runs as the preset says; a guard."""
    await take_steps(hass, "sleep")
    cloud.command_error = TionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await take_steps(hass, "none")

    assert (pid_state(hass)[0], current_preset(hass)) == ("1", "sleep")


@pytest.mark.parametrize(
    "account", [pytest.param(powered_off(AUTO_ON), id="room_auto")]
)
@pytest.mark.parametrize("options", [pytest.param(PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_preset_over_a_fan_stopped_by_the_room_auto(hass: HomeAssistant) -> None:
    """The climate was on, so leaving the preset leaves the breezer running."""
    await take_steps(hass, "sleep", "none")

    assert shown_climate(hass) == ("heat", "heating", "3", 3)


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
    await take_steps(hass, "sleep")

    cloud.app_command(BREEZER_4S, command)
    assert shown_climate(hass)[0] == "off"
    assert (pid_state(hass)[0], current_preset(hass)) == ("1", "sleep")

    cloud.app_command(BREEZER_4S, dps(PROFILE_4S, on_off=True))
    assert (pid_state(hass)[0], current_preset(hass)) == ("1", "none")


@pytest.mark.parametrize(
    ("preset", "calls"),
    [
        pytest.param("eco", [ON], id="pid_preset"),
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
    await take_steps(hass, preset)
    assert current_preset(hass) == preset
    cloud.calls.clear()

    await take_steps(hass, "none")

    assert cloud.calls == calls
    assert current_preset(hass) == "none"


@pytest.mark.parametrize(
    "account", [pytest.param(stopped_by_the_room_auto(AUTO_ON), id="room_auto")]
)
@pytest.mark.parametrize("options", [pytest.param(PID_PRESETS, id="presets")])
@pytest.mark.usefixtures("init_integration")
async def test_leaving_a_preset_picked_over_a_fan_the_room_auto_stopped(
    hass: HomeAssistant, cloud: FakeTionCloud
) -> None:
    """Speed 0 is not a speed to return to."""
    hass.states.async_set(PID_SENSOR, "1200")
    await take_steps(hass, "eco")
    cloud.calls.clear()

    await take_steps(hass, "none")

    assert cloud.calls == [ON_AT_1]
    assert shown_climate(hass)[2:] == ("1", 1)
