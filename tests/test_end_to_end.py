"""The integration on a real TionCloud over fake gRPC and NATS."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.tion.api import (
    TaskFactory,
    TionAuth,
    TionCloud,
    TionConnectionError,
    TionDeviceKey,
    TionTokens,
    cloud as cloud_module,
)
from custom_components.tion.api.datapoints import DPKind, DPValue
from custom_components.tion.const import CONF_PRESETS, DOMAIN
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
    ClimateEntityStateAttribute,
    ClimateService,
    ClimateServiceArgument,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .api.fakes import (  # noqa: TID251
    BREEZER,
    MISSING_PROFILE,
    SID,
    STATION,
    FakeBroker,
    FakeTransport,
    cloud_structure,
)
from .api.payloads import ROOM_ID, auto_control_changed, state_report  # noqa: TID251
from .common import PID_SENSOR, entity_id, pid_options  # noqa: TID251


@pytest.fixture
def broker() -> FakeBroker:
    """The simulated devices behind the fake NATS."""
    return FakeBroker()


@pytest.fixture
def structure() -> bytes:
    """The structure the cloud answers."""
    return cloud_structure()


@pytest.fixture
async def loaded_entry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    broker: FakeBroker,
    structure: bytes,
) -> MockConfigEntry:
    """Set up the entry on a real session and cloud with the entry's task factory."""

    async def create_cloud(
        hass: HomeAssistant,
        device_key: TionDeviceKey,
        tokens: TionTokens,
        create_task: TaskFactory,
    ) -> tuple[TionAuth, TionCloud]:
        transport = FakeTransport()
        transport.answers["GetFullStructureLocations"] = [structure]
        auth = TionAuth(transport, device_key, tokens)
        cloud = TionCloud(
            transport, auth, create_task=create_task, connect=broker.connect
        )
        return auth, cloud

    with patch("custom_components.tion.async_create_cloud", side_effect=create_cloud):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    return config_entry


def _state(hass: HomeAssistant, platform: Platform, unique_id: str) -> Any:
    return hass.states.get(entity_id(hass, platform, unique_id))


async def test_state_command_push_and_unload(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Polled state shows up, a command is confirmed, a push lands, unload stops."""
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert _state(hass, Platform.SENSOR, f"{STATION}_co2").state == "405"
    assert (
        _state(hass, Platform.CLIMATE, BREEZER).attributes[
            ClimateEntityStateAttribute.FAN_MODE
        ]
        == "1"
    )

    await hass.services.async_call(
        CLIMATE_DOMAIN,
        ClimateService.SET_FAN_MODE,
        {
            ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, BREEZER),
            ClimateServiceArgument.FAN_MODE: "3",
        },
        blocking=True,
    )
    assert (
        _state(hass, Platform.CLIMATE, BREEZER).attributes[
            ClimateEntityStateAttribute.FAN_MODE
        ]
        == "3"
    )

    broker.last.deliver(
        f"hw.tx.{SID}.dps.{STATION}",
        state_report(STATION, DPValue(113, DPKind.INT, 900)),
    )
    await hass.async_block_till_done()
    assert _state(hass, Platform.SENSOR, f"{STATION}_co2").state == "900"

    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    assert broker.last.closed


async def _set_fan_mode(hass: HomeAssistant, fan_mode: str) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        ClimateService.SET_FAN_MODE,
        {
            ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, BREEZER),
            ClimateServiceArgument.FAN_MODE: fan_mode,
        },
        blocking=True,
    )


@pytest.mark.parametrize(
    "structure",
    [
        pytest.param(
            cloud_structure(breezer_profile=MISSING_PROFILE, breezer_model=32771),
            id="missing_profile",
        )
    ],
)
async def test_breezer_whose_profile_left_the_catalog(
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A 4S whose profile Tion dropped from the catalog is set up and obeys commands."""
    device_entry = device_registry.async_get_device_by_identifier(
        (DOMAIN, BREEZER), loaded_entry.entry_id
    )
    assert device_entry is not None
    assert device_entry.model == "Breezer 4S"
    assert (
        _state(hass, Platform.CLIMATE, BREEZER).attributes[
            ClimateEntityStateAttribute.FAN_MODE
        ]
        == "1"
    )

    await _set_fan_mode(hass, "3")

    assert (
        _state(hass, Platform.CLIMATE, BREEZER).attributes[
            ClimateEntityStateAttribute.FAN_MODE
        ]
        == "3"
    )


@pytest.mark.parametrize("options", [pytest.param(pid_options(BREEZER), id="pid")])
async def test_local_pid_drives_the_breezer_until_room_auto(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Local PID sets the speed over NATS and yields to the room's auto mode."""
    hass.states.async_set(PID_SENSOR, "1200")

    await _set_fan_mode(hass, "local_pid")
    await hass.async_block_till_done()

    attributes = _state(hass, Platform.CLIMATE, BREEZER).attributes
    assert (attributes[ClimateEntityStateAttribute.FAN_MODE], attributes["speed"]) == (
        "local_pid",
        6,
    )

    broker.last.deliver(
        f"app.location.{SID}.AutoControlChanged",
        auto_control_changed(
            ROOM_ID, enabled=True, speed_min=1, speed_max=5, co2_target=800
        ),
    )
    await hass.async_block_till_done()

    attributes = _state(hass, Platform.CLIMATE, BREEZER).attributes
    assert (
        attributes[ClimateEntityStateAttribute.FAN_MODE],
        attributes["pid_active"],
    ) == ("auto", False)


ON = DPValue(70, DPKind.BOOL, True)
OFF = DPValue(70, DPKind.BOOL, False)
AT_SPEED_6 = DPValue(140, DPKind.INT, 6)
APP_COMMAND = 777
SLEEP = {"sleep": {"type": "manual", "speed": 1}}
LOCAL_PID = pytest.mark.parametrize(
    "options", [pytest.param(pid_options(BREEZER), id="pid")]
)
PID_MAY_TURN_OFF = pytest.mark.parametrize(
    "options", [pytest.param(pid_options(BREEZER, pid_min_speed=0), id="may_turn_off")]
)
# The state, the fan mode and whether PID drives the breezer.
OFF_WITH_PID_HELD = ("off", "local_pid", False)
AT_6 = ("fan_only", "6", False)
OFF_AT_6 = ("off", "6", False)


async def _set_preset_mode(hass: HomeAssistant, preset_mode: str) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        ClimateService.SET_PRESET_MODE,
        {
            ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, BREEZER),
            ClimateServiceArgument.PRESET_MODE: preset_mode,
        },
        blocking=True,
    )


async def _power(hass: HomeAssistant, service: ClimateService) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        service,
        {ATTR_ENTITY_ID: entity_id(hass, Platform.CLIMATE, BREEZER)},
        blocking=True,
    )


async def _begin(
    hass: HomeAssistant, broker: FakeBroker, service: ClimateService
) -> tuple[asyncio.Task[None], int]:
    """Send a command the breezer does not answer; return the call and its id."""
    broker.answer_commands = False
    sent = len(broker.last.request_ids("dpu"))
    call = asyncio.create_task(_power(hass, service))
    for _ in range(200):
        if len(commands := broker.last.request_ids("dpu")) > sent:
            return call, commands[-1]
        await asyncio.sleep(0)
    raise AssertionError("no command")


async def _connected(broker: FakeBroker) -> None:
    async with asyncio.timeout(1):
        while broker.last.closed or not broker.last.subscriptions:
            await asyncio.sleep(0)


async def _poll(hass: HomeAssistant, broker: FakeBroker, power: DPValue) -> None:
    """Poll the breezer, which answers that it is on or off."""
    broker.state[BREEZER] = (power, AT_SPEED_6)
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    await entry.runtime_data.coordinator.async_refresh()


async def _pid_interval_passes(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()


def _regime(hass: HomeAssistant) -> tuple[str, str | None, bool]:
    state = _state(hass, Platform.CLIMATE, BREEZER)
    return (
        state.state,
        state.attributes[ClimateEntityStateAttribute.FAN_MODE],
        state.attributes["pid_active"],
    )


async def _run_pid(hass: HomeAssistant, co2: str = "1200") -> None:
    hass.states.async_set(PID_SENSOR, co2)
    await _set_fan_mode(hass, "local_pid")
    await hass.async_block_till_done()


async def _report_on_our_on(hass: HomeAssistant, broker: FakeBroker) -> None:
    broker.last.report(ON, command_id=broker.last.request_ids("dpu")[-2])


async def _report_on_the_apps_on(hass: HomeAssistant, broker: FakeBroker) -> None:
    broker.last.report(ON, command_id=APP_COMMAND)


async def _poll_with_the_old_value(hass: HomeAssistant, broker: FakeBroker) -> None:
    await _poll(hass, broker, ON)


@pytest.mark.parametrize(
    ("echo", "regime"),
    [
        pytest.param(_report_on_our_on, OFF_WITH_PID_HELD, id="our_command"),
        pytest.param(_report_on_the_apps_on, AT_6, id="command_of_the_app"),
        pytest.param(_poll_with_the_old_value, AT_6, id="poll"),
    ],
)
@LOCAL_PID
@pytest.mark.usefixtures("loaded_entry")
async def test_stale_on_after_turning_off(
    hass: HomeAssistant,
    broker: FakeBroker,
    echo: Callable[[HomeAssistant, FakeBroker], Awaitable[None]],
    regime: tuple[str, str | None, bool],
) -> None:
    """A message that lags behind the breezer's answer neither starts PID nor ends it."""
    await _run_pid(hass)
    await _power(hass, ClimateService.TURN_OFF)
    assert _regime(hass) == OFF_WITH_PID_HELD
    await _power(hass, ClimateService.TURN_ON)
    await _power(hass, ClimateService.TURN_OFF)
    commands = broker.last.request_ids("dpu")

    await echo(hass, broker)
    await _pid_interval_passes(hass)
    assert _regime(hass) == regime

    broker.last.report(OFF, command_id=commands[-1])
    await _pid_interval_passes(hass)
    assert _regime(hass) == OFF_WITH_PID_HELD
    assert broker.last.request_ids("dpu") == commands


@LOCAL_PID
@pytest.mark.usefixtures("loaded_entry")
async def test_turned_on_in_the_app(hass: HomeAssistant, broker: FakeBroker) -> None:
    """The breezer leaves PID, even if its report comes after turning off here."""
    await _run_pid(hass)
    await _power(hass, ClimateService.TURN_OFF)
    assert _regime(hass) == OFF_WITH_PID_HELD

    broker.last.answer(APP_COMMAND, ON)
    await _pid_interval_passes(hass)
    assert _regime(hass) == AT_6

    await _power(hass, ClimateService.TURN_OFF)
    broker.last.report(ON, command_id=APP_COMMAND)
    broker.last.report(OFF, command_id=broker.last.request_ids("dpu")[-1])
    await _pid_interval_passes(hass)
    assert _regime(hass) == OFF_AT_6


async def _time_out(broker: FakeBroker, call: asyncio.Task[None], command: int) -> None:
    """Leave the call to its timeout."""


async def _cancel(broker: FakeBroker, call: asyncio.Task[None], command: int) -> None:
    call.cancel()


async def _refuse(broker: FakeBroker, call: asyncio.Task[None], command: int) -> None:
    broker.last.refuse(command)


async def _lose_the_link(
    broker: FakeBroker, call: asyncio.Task[None], command: int
) -> None:
    broker.last.drop(TionConnectionError("lost"))


@pytest.fixture
def short_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make unanswered commands time out quickly."""
    monkeypatch.setattr(cloud_module, "REPLY_TIMEOUT", 0.05)


@pytest.fixture
def quick_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconnect at once."""
    monkeypatch.setattr(cloud_module, "RECONNECT_DELAYS", (0.0,))


@pytest.mark.parametrize(
    ("end", "error"),
    [
        pytest.param(_time_out, HomeAssistantError, id="timeout"),
        pytest.param(_cancel, asyncio.CancelledError, id="cancelled"),
        pytest.param(_refuse, HomeAssistantError, id="refused"),
        pytest.param(_lose_the_link, HomeAssistantError, id="link_lost"),
    ],
)
@pytest.mark.parametrize(
    ("power", "regime"),
    [
        pytest.param(OFF, OFF_WITH_PID_HELD, id="obeyed"),
        pytest.param(ON, AT_6, id="stayed_on"),
    ],
)
@LOCAL_PID
@pytest.mark.usefixtures("short_replies", "quick_reconnect", "loaded_entry")
async def test_unconfirmed_off(
    hass: HomeAssistant,
    broker: FakeBroker,
    end: Callable[[FakeBroker, asyncio.Task[None], int], Awaitable[None]],
    error: type[BaseException],
    power: DPValue,
    regime: tuple[str, str | None, bool],
) -> None:
    """PID stays stopped; it is picked again once the breezer is off."""
    await _run_pid(hass)
    call, command = await _begin(hass, broker, ClimateService.TURN_OFF)
    assert _regime(hass) == ("fan_only", "local_pid", True)
    await end(broker, call, command)
    with pytest.raises(error):
        await call
    broker.answer_commands = True
    await _connected(broker)
    broker.last.published.clear()

    await _poll(hass, broker, power)
    await _pid_interval_passes(hass)
    assert _regime(hass) == regime
    assert broker.last.request_ids("dpu") == []

    await _power(hass, ClimateService.TURN_OFF)
    assert _regime(hass) == OFF_WITH_PID_HELD


@LOCAL_PID
@pytest.mark.usefixtures("loaded_entry")
async def test_off_answered_without_the_new_value(
    hass: HomeAssistant, broker: FakeBroker
) -> None:
    """The value comes with the report later."""
    await _run_pid(hass)
    call, command = await _begin(hass, broker, ClimateService.TURN_OFF)
    broker.last.answer(command)
    await call
    broker.answer_commands = True

    broker.last.report(OFF, command_id=command)
    await _pid_interval_passes(hass)

    assert _regime(hass) == OFF_WITH_PID_HELD
    assert broker.last.request_ids("dpu")[-1] == command


@LOCAL_PID
@pytest.mark.usefixtures("short_replies", "loaded_entry")
async def test_our_on_answered_after_its_timeout(
    hass: HomeAssistant, broker: FakeBroker
) -> None:
    """A late answer to Home Assistant's own command is not the app's."""
    await _run_pid(hass)
    await _power(hass, ClimateService.TURN_OFF)
    # PID that cannot step leaves turning on to Home Assistant.
    hass.states.async_set(PID_SENSOR, STATE_UNAVAILABLE)
    call, command = await _begin(hass, broker, ClimateService.TURN_ON)
    with pytest.raises(HomeAssistantError):
        await call

    broker.last.answer(command, ON)
    broker.last.report(OFF)
    await hass.async_block_till_done()

    assert _regime(hass) == OFF_WITH_PID_HELD


@PID_MAY_TURN_OFF
@pytest.mark.usefixtures("loaded_entry")
async def test_turning_off_while_pid_turns_on(
    hass: HomeAssistant, broker: FakeBroker
) -> None:
    """The breezer still looks off, yet the command goes after PID's."""
    await _run_pid(hass, "400")
    assert _regime(hass) == ("fan_only", "local_pid", True)
    broker.answer_commands = False
    hass.states.async_set(PID_SENSOR, "1200")
    await _pid_interval_passes(hass)
    turn_on = broker.last.request_ids("dpu")[-1]

    call, turn_off = await _begin(hass, broker, ClimateService.TURN_OFF)
    broker.last.answer(turn_on, ON, AT_SPEED_6)
    broker.last.answer(turn_off, OFF)
    await call
    await _pid_interval_passes(hass)

    assert _regime(hass) == OFF_WITH_PID_HELD
    assert broker.last.request_ids("dpu")[-1] == turn_off


@LOCAL_PID
@pytest.mark.usefixtures("loaded_entry")
async def test_turning_on_and_off_at_once(
    hass: HomeAssistant, broker: FakeBroker
) -> None:
    """The off waits for the answer to turning on, and has the last word."""
    await _run_pid(hass)
    await _power(hass, ClimateService.TURN_OFF)
    # PID that cannot step leaves turning on to Home Assistant.
    hass.states.async_set(PID_SENSOR, STATE_UNAVAILABLE)
    on_call, turn_on = await _begin(hass, broker, ClimateService.TURN_ON)
    off_call = asyncio.create_task(_power(hass, ClimateService.TURN_OFF))
    await asyncio.sleep(0)
    assert broker.last.request_ids("dpu")[-1] == turn_on

    broker.answer_commands = True
    broker.last.answer(turn_on, ON)
    await asyncio.gather(on_call, off_call)
    await _pid_interval_passes(hass)

    assert _regime(hass) == OFF_WITH_PID_HELD


@LOCAL_PID
@pytest.mark.usefixtures("loaded_entry")
async def test_app_command_carried_out_before_our_off(
    hass: HomeAssistant, broker: FakeBroker
) -> None:
    """Turned on in the app, then off here: the last word is ours."""
    await _run_pid(hass)
    off_call, turn_off = await _begin(hass, broker, ClimateService.TURN_OFF)

    broker.last.answer(APP_COMMAND, ON)
    broker.last.answer(turn_off, OFF)
    await off_call
    await hass.async_block_till_done()

    assert _regime(hass) == OFF_WITH_PID_HELD


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {**pid_options(BREEZER), CONF_PRESETS: {BREEZER: SLEEP}}, id="presets"
        )
    ],
)
@pytest.mark.usefixtures("loaded_entry")
async def test_stale_poll_after_a_manual_preset(
    hass: HomeAssistant, broker: FakeBroker
) -> None:
    """The preset and the way back to PID outlive a poll with the speed before it."""
    await _run_pid(hass)
    await _set_preset_mode(hass, "sleep")

    await _poll(hass, broker, ON)
    await hass.async_block_till_done()
    broker.last.report(ON, DPValue(140, DPKind.INT, 1))
    await hass.async_block_till_done()
    await _set_preset_mode(hass, "none")
    await hass.async_block_till_done()

    assert _regime(hass) == ("fan_only", "local_pid", True)
