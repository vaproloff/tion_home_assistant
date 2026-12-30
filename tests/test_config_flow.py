"""Tests for Tion config and options flows."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import hashlib
from http import HTTPStatus
import json
from typing import Any
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import make_mocked_request
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.tion.api import (
    TionAccount,
    TionApiError,
    TionConnectionError,
    TionDeviceKey,
    TionLoginError,
    TionLoginReason,
)
from custom_components.tion.captcha_view import captcha_url
from custom_components.tion.config_flow import (
    CONF_BREEZER_ID,
    CONF_CAPTCHA_BASE_URL,
    CONF_DEVICE_KEY_ID,
    CONF_PRESET_NAME,
    DOCS_CAPTCHA_URL,
    SUPPORTED_PRESETS,
)
from custom_components.tion.const import (
    CONF_CAPTCHA_TOKEN,
    CONF_CO2_SENSOR_ENTITY_ID,
    CONF_DEVICE_KEY,
    CONF_PID_BASE_OUTPUT,
    CONF_PID_BREEZERS,
    CONF_PID_ENABLED,
    CONF_PID_INTERVAL,
    CONF_PID_KD,
    CONF_PID_KI,
    CONF_PID_KP,
    CONF_PID_MAX_SPEED,
    CONF_PID_MIN_SPEED,
    CONF_PID_TARGET_CO2,
    CONF_PRESET_MAX_SPEED,
    CONF_PRESET_MIN_SPEED,
    CONF_PRESET_SPEED,
    CONF_PRESET_TYPE,
    CONF_PRESETS,
    DOMAIN,
    REAUTH_DATA_STALE,
    REAUTH_STEP_STALE,
    TionPresetType,
)
from custom_components.tion.reauth import DATA_START_FAILURES
from homeassistant.components.climate import PRESET_BOOST, PRESET_ECO, PRESET_SLEEP
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState, ConfigFlowResult
from homeassistant.const import (
    CONF_CODE,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_USERNAME,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.config_entry_oauth2_flow import HEADER_FRONTEND_BASE
from homeassistant.helpers.http import current_request

from .api.payloads import PROFILE_4S  # noqa: TID251
from .common import EMAIL, PID_SENSOR, TOKENS, UNIQUE_ID, FakeLogin, setup_entry  # noqa: TID251
from .fake_cloud import (  # noqa: TID251
    BREEZER_3S,
    BREEZER_4S,
    BREEZER_O2,
    MAGICAIR,
    FakeAuth as CloudAuth,
    FakeTionCloud,
    default_account,
    dps,
    set_values,
)

BREEZER_ID = BREEZER_4S
SECOND_BREEZER_ID = BREEZER_3S
SENSOR_ENTITY_ID = "sensor.external_co2"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up no platforms: the options flow only reads the account."""
    return []


def _preset_options() -> dict[str, Any]:
    """Return fake preset options for one breezer."""
    return {
        CONF_PRESETS: {
            BREEZER_ID: {
                PRESET_BOOST: {
                    CONF_PRESET_TYPE: TionPresetType.LOCAL_PID.value,
                    CONF_PRESET_MIN_SPEED: 4,
                    CONF_PRESET_MAX_SPEED: 6,
                },
            }
        }
    }


def _pid_options(*, enabled: bool = True) -> dict[str, Any]:
    """Return fake local PID options."""
    return {
        CONF_PID_BREEZERS: {
            BREEZER_ID: {
                CONF_PID_ENABLED: enabled,
                CONF_CO2_SENSOR_ENTITY_ID: SENSOR_ENTITY_ID,
                CONF_PID_BASE_OUTPUT: 20.0,
                CONF_PID_KP: 0.5,
                CONF_PID_KI: 0.002,
                CONF_PID_KD: 0.0,
            },
            SECOND_BREEZER_ID: {
                CONF_PID_ENABLED: enabled,
                CONF_CO2_SENSOR_ENTITY_ID: "sensor.second_co2",
                CONF_PID_BASE_OUTPUT: 15.0,
                CONF_PID_KP: 0.4,
                CONF_PID_KI: 0.001,
                CONF_PID_KD: 0.0,
            },
        },
    }


def _pid_options_with_entity_settings(min_speed: int) -> dict[str, Any]:
    """Return PID options with the values the number entities edit."""
    options = _pid_options()
    options[CONF_PID_BREEZERS][BREEZER_ID] |= {
        CONF_PID_MIN_SPEED: min_speed,
        CONF_PID_MAX_SPEED: 4,
        CONF_PID_TARGET_CO2: 700,
    }
    return options


def _manual(speed: int) -> dict[str, Any]:
    """Return a stored manual preset."""
    return {CONF_PRESET_TYPE: TionPresetType.MANUAL.value, CONF_PRESET_SPEED: speed}


def _menu(option: str) -> dict[str, str]:
    """Return the input that picks a menu option."""
    return {"next_step_id": option}


TO_LOCAL_PID = (_menu("configure_local_pid"), {CONF_BREEZER_ID: BREEZER_ID})
TO_PRESETS = (_menu("configure_presets"), {CONF_BREEZER_ID: BREEZER_ID})
SAVE = (_menu("init"), _menu("done"))


async def _options_flow(
    hass: HomeAssistant, entry: MockConfigEntry, *steps: dict[str, Any]
) -> ConfigFlowResult:
    """Open the options of the entry and submit the steps; return the last result."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await _submit(hass, result, *steps)


async def _submit(
    hass: HomeAssistant, result: ConfigFlowResult, *steps: dict[str, Any]
) -> ConfigFlowResult:
    """Submit the steps to the options flow of the result; return the last result."""
    for user_input in steps:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input
        )
    await hass.async_block_till_done()
    return result


def _pid_form_input(
    *, enabled: bool = True, sensor_entity_id: str = SENSOR_ENTITY_ID
) -> dict[str, Any]:
    """Return a fake PID form input."""
    return {
        CONF_PID_ENABLED: enabled,
        CONF_CO2_SENSOR_ENTITY_ID: sensor_entity_id,
        CONF_PID_INTERVAL: 45,
        CONF_PID_BASE_OUTPUT: 20.0,
        CONF_PID_KP: 0.5,
        CONF_PID_KI: 0.002,
        CONF_PID_KD: 0.0,
    }


def _selector(result: ConfigFlowResult, field: str) -> Any:
    """Return the selector of a field of a shown form."""
    fields = {str(key): value for key, value in result["data_schema"].schema.items()}
    return fields[field]


def _select_options(result: ConfigFlowResult, field: str) -> list[str]:
    """Return the choices of a select field of a shown form."""
    return list(_selector(result, field).config["options"])


def _single_breezer_account() -> TionAccount:
    """Return the default account with the 4S breezer and its MagicAir station."""
    account = default_account()
    (location,) = account.locations
    kept = tuple(d for d in location.devices if d.id in (BREEZER_4S, MAGICAIR))
    return replace(account, locations=(replace(location, devices=kept),))


def _all_presets() -> dict[str, Any]:
    """Return options with every supported preset name taken."""
    return {
        CONF_PRESETS: {
            BREEZER_ID: {
                name: {
                    CONF_PRESET_TYPE: TionPresetType.MANUAL.value,
                    CONF_PRESET_SPEED: 2,
                }
                for name in SUPPORTED_PRESETS
            }
        }
    }


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_done_saves_existing_options(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test Done keeps the existing options."""
    result = await _options_flow(hass, init_integration, _menu("done"))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PID_BREEZERS] == _pid_options()[CONF_PID_BREEZERS]


async def test_options_pid_form_saves_draft_and_returns_to_local_pid_menu(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Saving the PID form stores the draft and returns to the breezer's menu."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_settings"),
        _pid_form_input(enabled=False),
    )
    await _submit(hass, result, *SAVE)

    pid_options = init_integration.options[CONF_PID_BREEZERS][BREEZER_ID]
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "local_pid_menu"
    assert pid_options[CONF_PID_ENABLED] is False
    assert pid_options[CONF_CO2_SENSOR_ENTITY_ID] == SENSOR_ENTITY_ID
    assert pid_options[CONF_PID_INTERVAL] == 45


async def test_options_pid_form_defaults_interval(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A breezer without PID settings gets the default PID interval."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_settings")
    )

    assert result["data_schema"]({})[CONF_PID_INTERVAL] == 60


@pytest.mark.parametrize(
    "interval", [pytest.param(9, id="below"), pytest.param(601, id="above")]
)
async def test_options_pid_form_rejects_interval_out_of_range(
    hass: HomeAssistant, init_integration: MockConfigEntry, interval: int
) -> None:
    """The PID interval stays within 10 to 600 seconds."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_settings")
    )

    with pytest.raises(probatio.Invalid):
        result["data_schema"]({CONF_PID_INTERVAL: interval})


@pytest.mark.parametrize(
    "interval", [pytest.param(10, id="lowest"), pytest.param(600, id="highest")]
)
async def test_options_pid_form_accepts_interval_bounds(
    hass: HomeAssistant, init_integration: MockConfigEntry, interval: int
) -> None:
    """Both ends of the PID interval range are accepted."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_settings")
    )

    assert (
        result["data_schema"]({CONF_PID_INTERVAL: interval})[CONF_PID_INTERVAL]
        == interval
    )


@pytest.mark.parametrize(
    "options", [pytest.param(_pid_options_with_entity_settings(2), id="min_2")]
)
async def test_options_pid_form_keeps_entity_settings(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Saving the PID form keeps the limits and target the entities set."""
    await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_settings"),
        _pid_form_input(),
        *SAVE,
    )

    pid_options = init_integration.options[CONF_PID_BREEZERS][BREEZER_ID]
    assert pid_options[CONF_PID_MIN_SPEED] == 2
    assert pid_options[CONF_PID_MAX_SPEED] == 4
    assert pid_options[CONF_PID_TARGET_CO2] == 700


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {
                CONF_PID_BREEZERS: {
                    BREEZER_ID: _pid_options()[CONF_PID_BREEZERS][BREEZER_ID]
                    | {"pid_future": 1}
                }
            },
            id="future",
        )
    ],
)
async def test_options_pid_form_keeps_unknown_settings(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: saving the PID form keeps settings this version does not know.

    A later version may have stored them before a rollback.
    """
    await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_settings"),
        _pid_form_input(),
        *SAVE,
    )

    assert init_integration.options[CONF_PID_BREEZERS][BREEZER_ID]["pid_future"] == 1


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_save_takes_entity_settings_changed_meanwhile(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A limit moved while the flow is open is not undone by saving."""
    # The menu reads the options into the draft before the limit moves.
    menu = await _options_flow(hass, init_integration, *TO_LOCAL_PID)
    hass.config_entries.async_update_entry(
        init_integration, options=_pid_options_with_entity_settings(3)
    )

    result = await _submit(hass, menu, *SAVE)

    assert result["data"][CONF_PID_BREEZERS][BREEZER_ID][CONF_PID_MIN_SPEED] == 3


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
@pytest.mark.parametrize(
    ("steps", "saved_sensor"),
    [
        pytest.param(SAVE, "sensor.renamed_co2", id="untouched"),
        pytest.param(
            (
                _menu("pid_settings"),
                _pid_form_input(sensor_entity_id="sensor.other_co2"),
                *SAVE,
            ),
            "sensor.other_co2",
            id="chosen",
        ),
    ],
)
async def test_options_save_takes_a_sensor_renamed_meanwhile(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    steps: tuple[dict[str, Any], ...],
    saved_sensor: str,
) -> None:
    """A sensor renamed while the flow is open is not undone by saving.

    The chosen case is a guard: a sensor picked in the form is saved as picked.
    """
    menu = await _options_flow(hass, init_integration, *TO_LOCAL_PID)
    renamed = _pid_options()
    renamed[CONF_PID_BREEZERS][BREEZER_ID][CONF_CO2_SENSOR_ENTITY_ID] = (
        "sensor.renamed_co2"
    )
    hass.config_entries.async_update_entry(init_integration, options=renamed)

    result = await _submit(hass, menu, *steps)

    pid = result["data"][CONF_PID_BREEZERS][BREEZER_ID]
    assert pid[CONF_CO2_SENSOR_ENTITY_ID] == saved_sensor


@pytest.mark.parametrize(
    "options", [pytest.param(_pid_options_with_entity_settings(3), id="min_3")]
)
async def test_options_pid_removed_in_session_starts_fresh(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Removing and setting up PID again in one session drops the old values."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_remove"),
        _menu("pid_settings"),
        _pid_form_input(),
        *SAVE,
    )

    assert CONF_PID_MIN_SPEED not in result["data"][CONF_PID_BREEZERS][BREEZER_ID]


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_local_pid_remove_selected_breezer_only(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test Remove Local PID deletes only the selected breezer draft options."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_remove")
    )
    await _submit(hass, result, *SAVE)

    pid_breezers = init_integration.options[CONF_PID_BREEZERS]
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "local_pid_menu"
    assert result["menu_options"] == ["pid_settings", "init"]
    assert BREEZER_ID not in pid_breezers
    assert SECOND_BREEZER_ID in pid_breezers


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {
                CONF_PID_BREEZERS: {
                    BREEZER_ID: _pid_options()[CONF_PID_BREEZERS][BREEZER_ID],
                }
            },
            id="one_breezer",
        )
    ],
)
async def test_options_local_pid_remove_last_breezer_clears_pid_breezers(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test removing the last Local PID entry clears the pid_breezers key."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_remove")
    )
    await _submit(hass, result, *SAVE)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "local_pid_menu"
    assert CONF_PID_BREEZERS not in init_integration.options


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_preset_config_rejects_min_above_max(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test PID preset config validates min_speed <= max_speed."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_add"),
        {
            CONF_PRESET_NAME: PRESET_BOOST,
            CONF_PRESET_TYPE: TionPresetType.LOCAL_PID.value,
        },
        {CONF_PRESET_MIN_SPEED: 5, CONF_PRESET_MAX_SPEED: 2},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "preset_config"
    assert result["errors"]["base"] == "min_above_max"


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_preset_config_saves_pid_preset(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test a valid PID preset config is stored with its type."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_add"),
        {
            CONF_PRESET_NAME: PRESET_BOOST,
            CONF_PRESET_TYPE: TionPresetType.LOCAL_PID.value,
        },
        {CONF_PRESET_MIN_SPEED: 4, CONF_PRESET_MAX_SPEED: 6},
    )
    await _submit(hass, result, *SAVE)

    stored = init_integration.options[CONF_PRESETS][BREEZER_ID][PRESET_BOOST]
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "presets_menu"
    assert stored == {
        CONF_PRESET_TYPE: TionPresetType.LOCAL_PID.value,
        CONF_PRESET_MIN_SPEED: 4,
        CONF_PRESET_MAX_SPEED: 6,
    }


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_pid_preset_defaults(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A new PID preset starts at speed 1 up to the breezer's top speed."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_add"),
        {
            CONF_PRESET_NAME: PRESET_ECO,
            CONF_PRESET_TYPE: TionPresetType.LOCAL_PID.value,
        },
    )

    assert result["data_schema"]({}) == {
        CONF_PRESET_MIN_SPEED: 1,
        CONF_PRESET_MAX_SPEED: 6,
    }


@pytest.mark.parametrize(
    ("options", "types"),
    [
        pytest.param({}, ["manual"], id="without_pid"),
        pytest.param(_pid_options(enabled=False), ["manual"], id="pid_disabled"),
        pytest.param(_pid_options(), ["manual", "local_pid"], id="with_pid"),
    ],
)
async def test_options_preset_types_follow_draft_pid(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    types: list[str],
) -> None:
    """PID presets are offered only while the draft sets up PID."""
    result = await _options_flow(
        hass, init_integration, *TO_PRESETS, _menu("preset_add")
    )

    assert _select_options(result, CONF_PRESET_TYPE) == types


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {
                CONF_PRESETS: {
                    BREEZER_ID: {
                        PRESET_ECO: {CONF_PRESET_TYPE: "future"},
                        PRESET_BOOST: _manual(5),
                        PRESET_SLEEP: _manual(1),
                    }
                }
            },
            id="future",
        )
    ],
)
async def test_options_keep_presets_of_unknown_types(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: presets of a type this version does not know stay hidden and kept.

    A later version may have stored them before a rollback.
    """
    edit = await _options_flow(
        hass, init_integration, *TO_PRESETS, _menu("preset_edit")
    )
    remove = await _submit(
        hass,
        edit,
        {CONF_PRESET_NAME: PRESET_BOOST},
        {CONF_PRESET_SPEED: 2},
        _menu("preset_remove"),
    )
    await _submit(hass, remove, {CONF_PRESET_NAME: PRESET_SLEEP}, *SAVE)

    assert _select_options(edit, CONF_PRESET_NAME) == [PRESET_BOOST, PRESET_SLEEP]
    assert _select_options(remove, CONF_PRESET_NAME) == [PRESET_BOOST, PRESET_SLEEP]
    assert init_integration.options[CONF_PRESETS] == {
        BREEZER_ID: {
            PRESET_ECO: {CONF_PRESET_TYPE: "future"},
            PRESET_BOOST: _manual(2),
        }
    }


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {CONF_PRESETS: {BREEZER_ID: {PRESET_ECO: {CONF_PRESET_TYPE: "future"}}}},
            id="future",
        )
    ],
)
async def test_options_preset_add_keeps_names_of_unknown_types_taken(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A preset of a type this version does not know keeps its name.

    Adding a preset under that name would overwrite it.
    """
    result = await _options_flow(
        hass, init_integration, *TO_PRESETS, _menu("preset_add")
    )

    assert _select_options(result, CONF_PRESET_NAME) == [
        name for name in SUPPORTED_PRESETS if name != PRESET_ECO
    ]


async def test_options_preset_config_saves_manual_preset(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test a valid manual preset config is stored with its target speed."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_add"),
        {CONF_PRESET_NAME: PRESET_BOOST, CONF_PRESET_TYPE: TionPresetType.MANUAL.value},
        {CONF_PRESET_SPEED: 5},
    )
    await _submit(hass, result, *SAVE)

    stored = init_integration.options[CONF_PRESETS][BREEZER_ID][PRESET_BOOST]
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "presets_menu"
    assert stored == {
        CONF_PRESET_TYPE: TionPresetType.MANUAL.value,
        CONF_PRESET_SPEED: 5,
    }


async def test_options_preset_add_selects_name_and_type_opens_config(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test selecting a preset name and type opens the config form."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_add"),
        {
            CONF_PRESET_NAME: PRESET_BOOST,
            CONF_PRESET_TYPE: TionPresetType.MANUAL.value,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "preset_config"
    assert result["description_placeholders"] == {"preset_name": PRESET_BOOST}
    assert set(result["data_schema"].schema) == {CONF_PRESET_SPEED}


@pytest.mark.parametrize("options", [pytest.param(_preset_options(), id="boost")])
async def test_options_preset_remove_deletes_and_cleans_up(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test removing the only preset clears the breezer and CONF_PRESETS keys."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_remove"),
        {CONF_PRESET_NAME: PRESET_BOOST},
    )
    await _submit(hass, result, *SAVE)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "presets_menu"
    assert CONF_PRESETS not in init_integration.options


@pytest.mark.parametrize(
    ("options", "kept"),
    [
        pytest.param(
            {
                CONF_PRESETS: {
                    BREEZER_ID: {PRESET_ECO: _manual(2), PRESET_BOOST: _manual(5)}
                }
            },
            {BREEZER_ID: {PRESET_BOOST: _manual(5)}},
            id="other_presets",
        ),
        pytest.param(
            {
                CONF_PRESETS: {
                    BREEZER_ID: {PRESET_ECO: _manual(2)},
                    SECOND_BREEZER_ID: {PRESET_BOOST: _manual(5)},
                }
            },
            {SECOND_BREEZER_ID: {PRESET_BOOST: _manual(5)}},
            id="other_breezer",
        ),
    ],
)
async def test_options_preset_remove_keeps_the_rest(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    kept: dict[str, Any],
) -> None:
    """A guard: removing a preset keeps the other presets of every breezer."""
    await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_remove"),
        {CONF_PRESET_NAME: PRESET_ECO},
        *SAVE,
    )

    assert init_integration.options[CONF_PRESETS] == kept


@pytest.mark.parametrize("options", [pytest.param(_preset_options(), id="boost")])
async def test_options_preset_remove_form_lists_the_presets(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: the remove form offers the presets of the breezer."""
    result = await _options_flow(
        hass, init_integration, *TO_PRESETS, _menu("preset_remove")
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "preset_remove"
    assert _select_options(result, CONF_PRESET_NAME) == [PRESET_BOOST]


@pytest.mark.parametrize("options", [pytest.param(_preset_options(), id="boost")])
async def test_options_preset_edit_selects_and_opens_prefilled_config(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test selecting a preset to edit opens preset_config (exercising pre-fill)."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_edit"),
        {CONF_PRESET_NAME: PRESET_BOOST},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "preset_config"
    assert result["description_placeholders"] == {"preset_name": PRESET_BOOST}
    assert result["data_schema"]({}) == {
        CONF_PRESET_MIN_SPEED: 4,
        CONF_PRESET_MAX_SPEED: 6,
    }


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_final_done_saves_draft_changes(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test final Done saves accumulated draft changes."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_remove"),
        _menu("pid_settings"),
        _pid_form_input(sensor_entity_id="sensor.new"),
        *SAVE,
    )

    pid_options = result["data"][CONF_PID_BREEZERS][BREEZER_ID]
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert pid_options[CONF_CO2_SENSOR_ENTITY_ID] == "sensor.new"
    assert SECOND_BREEZER_ID in result["data"][CONF_PID_BREEZERS]


@pytest.mark.parametrize("options", [pytest.param(_preset_options(), id="presets")])
async def test_options_save_without_pid(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: options without local PID are saved as they are."""
    result = await _options_flow(hass, init_integration, _menu("done"))

    assert result["data"] == _preset_options()


async def test_options_saved_as_before(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: the options are stored as 2026.12.1 stored them, value types included."""
    await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_settings"),
        {
            CONF_PID_ENABLED: True,
            CONF_CO2_SENSOR_ENTITY_ID: PID_SENSOR,
            CONF_PID_INTERVAL: 30,
            CONF_PID_BASE_OUTPUT: 20,
            CONF_PID_KP: 0.5,
            CONF_PID_KI: 0,
            CONF_PID_KD: 0,
        },
        _menu("init"),
        *TO_PRESETS,
        _menu("preset_add"),
        {CONF_PRESET_NAME: PRESET_ECO, CONF_PRESET_TYPE: TionPresetType.MANUAL.value},
        {CONF_PRESET_SPEED: 3},
        _menu("preset_add"),
        {
            CONF_PRESET_NAME: PRESET_SLEEP,
            CONF_PRESET_TYPE: TionPresetType.LOCAL_PID.value,
        },
        {CONF_PRESET_MIN_SPEED: 1, CONF_PRESET_MAX_SPEED: 4},
        *SAVE,
    )

    stored = {
        "pid_breezers": {
            BREEZER_ID: {
                "pid_enabled": True,
                "co2_sensor_entity_id": "sensor.room_co2",
                "pid_interval": 30,
                "pid_base_output": 20.0,
                "pid_kp": 0.5,
                "pid_ki": 0.0,
                "pid_kd": 0.0,
            }
        },
        "presets": {
            BREEZER_ID: {
                "eco": {"type": "manual", "speed": 3},
                "sleep": {"type": "local_pid", "min_speed": 1, "max_speed": 4},
            }
        },
    }
    assert init_integration.options == stored
    assert json.dumps(dict(init_integration.options), sort_keys=True) == json.dumps(
        stored, sort_keys=True
    )


@pytest.mark.parametrize(
    ("action", "step_id"),
    [
        pytest.param("configure_local_pid", "local_pid", id="local_pid"),
        pytest.param("configure_presets", "presets", id="presets"),
    ],
)
async def test_options_menu_item_asks_which_breezer(
    hass: HomeAssistant, init_integration: MockConfigEntry, action: str, step_id: str
) -> None:
    """With several breezers the menu items ask which one first."""
    result = await _options_flow(hass, init_integration, _menu(action))

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step_id
    assert _select_options(result, CONF_BREEZER_ID) == [
        {"value": BREEZER_4S, "label": "Breezer 4S"},
        {"value": BREEZER_3S, "label": "Breezer 3S"},
        {"value": BREEZER_O2, "label": "Breezer O2"},
    ]


@pytest.mark.parametrize("account", [pytest.param(_single_breezer_account(), id="one")])
@pytest.mark.parametrize(
    ("action", "step_id", "placeholders"),
    [
        pytest.param(
            "configure_local_pid",
            "local_pid_menu",
            {"breezer": "Breezer 4S", "sensor": "—"},
            id="local_pid",
        ),
        pytest.param(
            "configure_presets",
            "presets_menu",
            {"breezer": "Breezer 4S", "count": "0"},
            id="presets",
        ),
    ],
)
async def test_options_menu_item_skips_breezer_choice_for_one_breezer(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action: str,
    step_id: str,
    placeholders: dict[str, str],
) -> None:
    """A single breezer goes straight to its menu."""
    result = await _options_flow(hass, init_integration, _menu(action))

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == step_id
    assert result["description_placeholders"] == placeholders


async def test_options_init_shows_main_menu(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The options flow opens with the main menu."""
    result = await _options_flow(hass, init_integration)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    assert result["menu_options"] == [
        "configure_local_pid",
        "configure_presets",
        "done",
    ]


@pytest.mark.parametrize(
    ("steps", "action"),
    [
        pytest.param(TO_LOCAL_PID, "init", id="init"),
        pytest.param((), "configure_local_pid", id="local_pid"),
        pytest.param((), "configure_presets", id="presets"),
    ],
)
async def test_options_without_breezers_aborts(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    steps: tuple[dict[str, Any], ...],
    action: str,
) -> None:
    """Menu items abort when the entry unloads while the options are open."""
    menu = await _options_flow(hass, init_integration, *steps)
    await hass.config_entries.async_unload(init_integration.entry_id)

    result = await _submit(hass, menu, _menu(action))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_breezers"


@pytest.mark.parametrize(
    ("step", "menu_step"),
    [
        pytest.param("local_pid", "local_pid_menu", id="local_pid"),
        pytest.param("presets", "presets_menu", id="presets"),
    ],
)
async def test_options_breezer_choice_opens_its_menu(
    hass: HomeAssistant, init_integration: MockConfigEntry, step: str, menu_step: str
) -> None:
    """Choosing a breezer opens the menu of that breezer."""
    result = await _options_flow(
        hass,
        init_integration,
        _menu(f"configure_{step}"),
        {CONF_BREEZER_ID: SECOND_BREEZER_ID},
    )

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == menu_step
    assert result["description_placeholders"]["breezer"] == "Breezer 3S"


async def test_options_menu_shows_a_lost_breezer_by_its_id(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: a breezer the account lost while the flow is open shows its ID."""
    form = await _options_flow(
        hass,
        init_integration,
        _menu("configure_local_pid"),
        {CONF_BREEZER_ID: SECOND_BREEZER_ID},
        _menu("pid_settings"),
    )
    await hass.config_entries.async_unload(init_integration.entry_id)

    result = await _submit(hass, form, _pid_form_input())

    assert result["step_id"] == "local_pid_menu"
    assert result["description_placeholders"]["breezer"] == SECOND_BREEZER_ID


@pytest.mark.parametrize(
    ("options", "menu_options", "sensor"),
    [
        pytest.param({}, ["pid_settings", "init"], "—", id="without_pid"),
        pytest.param(
            _pid_options(enabled=False),
            ["pid_settings", "init"],
            "—",
            id="pid_disabled",
        ),
        pytest.param(
            _pid_options(),
            ["pid_settings", "pid_remove", "init"],
            SENSOR_ENTITY_ID,
            id="with_pid",
        ),
    ],
)
async def test_options_local_pid_menu_offers_what_applies(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    menu_options: list[str],
    sensor: str,
) -> None:
    """Removing PID is offered only while PID is set up; the sensor is shown."""
    result = await _options_flow(hass, init_integration, *TO_LOCAL_PID)

    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == menu_options
    assert result["description_placeholders"] == {
        "breezer": "Breezer 4S",
        "sensor": sensor,
    }


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_local_pid_menu_names_the_sensor(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The menu shows the sensor's friendly name when it has a state."""
    hass.states.async_set(SENSOR_ENTITY_ID, "700", {"friendly_name": "Living room CO2"})

    result = await _options_flow(hass, init_integration, *TO_LOCAL_PID)

    assert result["description_placeholders"]["sensor"] == "Living room CO2"


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            {
                CONF_PID_BREEZERS: {
                    BREEZER_ID: _pid_options()[CONF_PID_BREEZERS][BREEZER_ID]
                }
            },
            id="first_breezer",
        )
    ],
)
async def test_options_local_pid_menu_shows_the_chosen_breezer(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """PID set up for one breezer does not show in another breezer's menu."""
    result = await _options_flow(
        hass,
        init_integration,
        _menu("configure_local_pid"),
        {CONF_BREEZER_ID: SECOND_BREEZER_ID},
    )

    assert result["menu_options"] == ["pid_settings", "init"]
    assert result["description_placeholders"] == {
        "breezer": "Breezer 3S",
        "sensor": "—",
    }


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_pid_remove_shows_menu_without_pid(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """After removing PID the menu shows no sensor and no remove action."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_remove")
    )

    assert result["menu_options"] == ["pid_settings", "init"]
    assert result["description_placeholders"]["sensor"] == "—"


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_pid_form_opens_with_current_values(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The PID form of a breezer starts from its stored values."""
    result = await _options_flow(
        hass,
        init_integration,
        _menu("configure_local_pid"),
        {CONF_BREEZER_ID: SECOND_BREEZER_ID},
        _menu("pid_settings"),
    )

    assert result["step_id"] == "pid_settings"
    assert result["data_schema"]({})[CONF_PID_KP] == 0.4


async def test_options_pid_form_requires_sensor_when_enabled(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """An enabled PID needs a CO2 sensor."""
    form = _pid_form_input()
    # The frontend leaves an empty entity selector out of the input.
    del form[CONF_CO2_SENSOR_ENTITY_ID]

    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_settings"), form
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_CO2_SENSOR_ENTITY_ID: "required"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param(CONF_PID_KP, "inf", id="kp_inf"),
        pytest.param(CONF_PID_KI, "nan", id="ki_nan"),
        pytest.param(CONF_PID_KD, "inf", id="kd_inf"),
        pytest.param(CONF_PID_BASE_OUTPUT, "nan", id="base_output_nan"),
        pytest.param(CONF_PID_INTERVAL, "nan", id="interval_nan"),
    ],
)
async def test_options_pid_form_refuses_non_finite_numbers(
    hass: HomeAssistant, init_integration: MockConfigEntry, field: str, value: str
) -> None:
    """A PID number must be finite; the selector lets inf and nan through."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_settings"),
        _pid_form_input() | {field: value},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: "not_finite"}


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
@pytest.mark.parametrize(
    ("preset_type", "speeds", "field"),
    [
        pytest.param(
            TionPresetType.MANUAL.value,
            {CONF_PRESET_SPEED: "nan"},
            CONF_PRESET_SPEED,
            id="speed",
        ),
        pytest.param(
            TionPresetType.LOCAL_PID.value,
            {CONF_PRESET_MIN_SPEED: "nan", CONF_PRESET_MAX_SPEED: 4},
            CONF_PRESET_MIN_SPEED,
            id="min_speed",
        ),
        pytest.param(
            TionPresetType.LOCAL_PID.value,
            {CONF_PRESET_MIN_SPEED: 1, CONF_PRESET_MAX_SPEED: "nan"},
            CONF_PRESET_MAX_SPEED,
            id="max_speed",
        ),
    ],
)
async def test_options_preset_form_refuses_non_finite_speeds(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    preset_type: str,
    speeds: dict[str, Any],
    field: str,
) -> None:
    """A preset speed must be finite; nan passes the slider's bounds."""
    result = await _options_flow(
        hass,
        init_integration,
        *TO_PRESETS,
        _menu("preset_add"),
        {CONF_PRESET_NAME: PRESET_ECO, CONF_PRESET_TYPE: preset_type},
        speeds,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: "not_finite"}


async def test_options_pid_form_accepts_large_coefficients(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A guard: the coefficients have no upper bound a stored value could exceed."""
    await _options_flow(
        hass,
        init_integration,
        *TO_LOCAL_PID,
        _menu("pid_settings"),
        _pid_form_input() | {CONF_PID_KP: 1e300},
        *SAVE,
    )

    assert init_integration.options[CONF_PID_BREEZERS][BREEZER_ID][CONF_PID_KP] == 1e300


@pytest.mark.parametrize(
    ("options", "menu_options", "count"),
    [
        pytest.param({}, ["preset_add", "init"], "0", id="none"),
        pytest.param(
            _preset_options(),
            ["preset_add", "preset_edit", "preset_remove", "init"],
            "1",
            id="some",
        ),
        pytest.param(
            _all_presets(),
            ["preset_edit", "preset_remove", "init"],
            str(len(SUPPORTED_PRESETS)),
            id="all_names_taken",
        ),
        pytest.param(
            {CONF_PRESETS: {BREEZER_ID: {PRESET_ECO: {CONF_PRESET_TYPE: "future"}}}},
            ["preset_add", "init"],
            "0",
            id="only_unknown_type",
        ),
    ],
)
async def test_options_presets_menu_offers_what_applies(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    menu_options: list[str],
    count: str,
) -> None:
    """The presets menu lists only the actions the breezer can take."""
    result = await _options_flow(hass, init_integration, *TO_PRESETS)

    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == menu_options
    assert result["description_placeholders"] == {
        "breezer": "Breezer 4S",
        "count": count,
    }


@pytest.mark.parametrize("options", [pytest.param(_pid_options(), id="pid")])
async def test_options_init_menu_option_shows_init_keeping_draft(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Back from a menu shows the main menu; the draft is kept until Save."""
    result = await _options_flow(
        hass, init_integration, *TO_LOCAL_PID, _menu("pid_remove"), _menu("init")
    )
    await _submit(hass, result, _menu("done"))

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    assert BREEZER_ID not in init_integration.options[CONF_PID_BREEZERS]


@pytest.mark.parametrize(
    ("steps", "reloads", "pid_breezers"),
    [
        pytest.param(
            [
                {"next_step_id": "configure_local_pid"},
                {CONF_BREEZER_ID: BREEZER_ID},
                {"next_step_id": "pid_remove"},
                {"next_step_id": "init"},
                {"next_step_id": "done"},
            ],
            1,
            {SECOND_BREEZER_ID},
            id="changed",
        ),
        pytest.param(
            [{"next_step_id": "done"}],
            0,
            {BREEZER_ID, SECOND_BREEZER_ID},
            id="unchanged",
        ),
    ],
)
async def test_options_save_reloads_changed_entry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: CloudAuth,
    steps: list[dict[str, Any]],
    reloads: int,
    pid_breezers: set[str],
) -> None:
    """Saving changed options reloads the entry; saving unchanged ones does not."""
    hass.config_entries.async_update_entry(config_entry, options=_pid_options())
    await setup_entry(hass, config_entry, cloud, auth)
    create_cloud = AsyncMock(return_value=(auth, cloud))

    with patch("custom_components.tion.async_create_cloud", create_cloud):
        result = await hass.config_entries.options.async_init(config_entry.entry_id)
        for user_input in steps:
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input
            )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert create_cloud.call_count == reloads
    assert set(config_entry.options[CONF_PID_BREEZERS]) == pid_breezers


async def test_options_without_loaded_entry_list_no_breezers(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """An entry that failed to load offers no breezers."""
    result = await _options_flow(hass, config_entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_breezers"


@pytest.mark.parametrize(
    ("account", "breezer", "max_speed"),
    [
        pytest.param(
            set_values(
                default_account(), BREEZER_4S, dps(PROFILE_4S, fan_speed_maxavail=5)
            ),
            BREEZER_4S,
            5,
            id="reported",
        ),
        pytest.param(default_account(), BREEZER_O2, 4, id="model_table"),
    ],
)
async def test_options_preset_speed_limit(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    breezer: str,
    max_speed: int,
) -> None:
    """Preset speeds are limited by the breezer's top speed."""
    result = await _options_flow(
        hass,
        init_integration,
        _menu("configure_presets"),
        {CONF_BREEZER_ID: breezer},
        _menu("preset_add"),
        {CONF_PRESET_NAME: PRESET_ECO, CONF_PRESET_TYPE: TionPresetType.MANUAL.value},
    )

    assert _selector(result, CONF_PRESET_SPEED).config["max"] == max_speed


@pytest.fixture
def mock_setup_entry() -> Iterator[AsyncMock]:
    """Keep the entries the flow creates or reloads from starting."""
    with patch(
        "custom_components.tion.async_setup_entry", return_value=True
    ) as setup_entry_mock:
        yield setup_entry_mock


@contextmanager
def _frontend_request(origin: str) -> Iterator[None]:
    """Run the flow steps in a request of the frontend at origin."""
    token = current_request.set(
        make_mocked_request("POST", "/", headers={HEADER_FRONTEND_BASE: origin})
    )
    try:
        yield
    finally:
        current_request.reset(token)


def _add_entry(
    hass: HomeAssistant, data: dict[str, Any], unique_id: str = UNIQUE_ID
) -> MockConfigEntry:
    """Add an entry of the account with the given data."""
    entry = MockConfigEntry(domain=DOMAIN, title=EMAIL, unique_id=unique_id, data=data)
    entry.add_to_hass(hass)
    return entry


async def _submit_login(
    hass: HomeAssistant, user_input: dict[str, Any] | None = None
) -> ConfigFlowResult:
    """Open the login form and submit it."""
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        form["flow_id"], user_input or {CONF_EMAIL: EMAIL, CONF_PASSWORD: "secret"}
    )


async def _solve_captcha(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    """Hand the flow a captcha token as the captcha page does; return the next form."""
    await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CAPTCHA_TOKEN: "dD0xtoken"}
    )
    return await hass.config_entries.flow.async_configure(flow_id)


async def _to_code_step(hass: HomeAssistant) -> ConfigFlowResult:
    """Log in up to the code form and return it."""
    external = await _submit_login(hass)
    return await _solve_captcha(hass, external["flow_id"])


@pytest.mark.usefixtures("logins")
async def test_user_step_shows_form(hass: HomeAssistant) -> None:
    """The flow starts with an e-mail and password form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    assert set(result["data_schema"].schema) == {
        CONF_EMAIL,
        CONF_PASSWORD,
        CONF_CAPTCHA_BASE_URL,
    }
    assert result["description_placeholders"] == {"docs_url": DOCS_CAPTCHA_URL}


async def test_user_submit_opens_captcha_page(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    logins: list[FakeLogin],
) -> None:
    """Credentials lead to the captcha page for this flow, on the frontend's origin."""
    with _frontend_request("http://localhost:8123"):
        result = await _submit_login(hass)

    flow_id = result["flow_id"]
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    assert result["step_id"] == "captcha"
    assert result["url"] == f"http://localhost:8123/api/tion/captcha/{flow_id}"
    assert hass.config_entries.flow.async_get(flow_id)["context"]["unique_id"] == (
        UNIQUE_ID
    )
    client = await hass_client_no_auth()
    assert (await client.get(captcha_url(flow_id))).status == HTTPStatus.OK
    assert len(logins) == 1


@pytest.mark.usefixtures("logins", "mock_setup_entry")
async def test_user_submit_with_captcha_url_opens_page_there(
    hass: HomeAssistant,
) -> None:
    """A captcha page address replaces the frontend origin and is stored."""
    with _frontend_request("http://192.168.1.10:8123"):
        external = await _submit_login(
            hass,
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: "secret",
                CONF_CAPTCHA_BASE_URL: "http://localhost/",
            },
        )
    flow_id = external["flow_id"]
    await _solve_captcha(hass, flow_id)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert external["url"] == f"http://localhost/api/tion/captcha/{flow_id}"
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CAPTCHA_BASE_URL] == "http://localhost"


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="missing"),
        pytest.param({CONF_CAPTCHA_BASE_URL: ""}, id="empty"),
    ],
)
@pytest.mark.usefixtures("logins", "mock_setup_entry")
async def test_user_submit_without_captcha_url_keeps_frontend_origin(
    hass: HomeAssistant, extra: dict[str, str]
) -> None:
    """No address means the frontend origin, and nothing is stored."""
    with _frontend_request("http://localhost:8123"):
        external = await _submit_login(
            hass, {CONF_EMAIL: EMAIL, CONF_PASSWORD: "secret", **extra}
        )
    flow_id = external["flow_id"]
    await _solve_captcha(hass, flow_id)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert external["url"] == f"http://localhost:8123/api/tion/captcha/{flow_id}"
    assert CONF_CAPTCHA_BASE_URL not in result["data"]


@pytest.mark.usefixtures("logins")
async def test_user_submit_rejects_bad_captcha_url(hass: HomeAssistant) -> None:
    """A malformed address returns the form with a field error and the input kept."""
    result = await _submit_login(
        hass,
        {
            CONF_EMAIL: EMAIL,
            CONF_PASSWORD: "secret",
            CONF_CAPTCHA_BASE_URL: "localhost",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_CAPTCHA_BASE_URL: "invalid_captcha_url"}
    url_key = next(
        k for k in result["data_schema"].schema if k == CONF_CAPTCHA_BASE_URL
    )
    assert url_key.description == {"suggested_value": "localhost"}


@pytest.mark.usefixtures("config_entry", "logins")
async def test_user_submit_aborts_when_account_configured(hass: HomeAssistant) -> None:
    """The same account cannot be added twice."""
    result = await _submit_login(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("logins")
async def test_user_submit_ignores_stranded_flow_for_same_account(
    hass: HomeAssistant,
) -> None:
    """A user flow that can no longer be resumed must not block a new attempt."""
    await _submit_login(hass)

    result = await _submit_login(hass)

    assert result["type"] is FlowResultType.EXTERNAL_STEP
    assert result["step_id"] == "captcha"
    assert [
        flow["step_id"]
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    ] == ["captcha", "captcha"]


async def test_captcha_token_requests_code(
    hass: HomeAssistant, logins: list[FakeLogin]
) -> None:
    """The captcha token is used at once and the flow moves to the code form."""
    flow_id = (await _submit_login(hass))["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CAPTCHA_TOKEN: "dD0xtoken"}
    )

    assert result["type"] is FlowResultType.EXTERNAL_STEP_DONE
    assert result["step_id"] == "code"
    assert logins[0].calls == [
        ("async_get_confirmation_code", (EMAIL, "secret", "dD0xtoken"))
    ]


@pytest.mark.parametrize(
    "errors",
    [
        pytest.param({}, id="success"),
        pytest.param(
            {
                "async_get_confirmation_code": TionLoginError(
                    TionLoginReason.INVALID_AUTH
                )
            },
            id="failure",
        ),
    ],
)
async def test_code_request_is_sent_with_the_password(
    hass: HomeAssistant, errors: dict[str, Exception], logins: list[FakeLogin]
) -> None:
    """The code request, the only step that needs the password, is sent with it."""
    flow_id = (await _submit_login(hass))["flow_id"]
    logins[0].errors.update(errors)

    await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CAPTCHA_TOKEN: "dD0xtoken"}
    )

    assert logins[0].calls == [
        ("async_get_confirmation_code", (EMAIL, "secret", "dD0xtoken"))
    ]


@pytest.mark.parametrize(
    ("error", "key"),
    [
        pytest.param(
            TionLoginError(TionLoginReason.INVALID_CAPTCHA),
            "invalid_captcha",
            id="captcha",
        ),
        pytest.param(
            TionLoginError(TionLoginReason.INVALID_AUTH), "invalid_auth", id="auth"
        ),
        pytest.param(TionConnectionError("down"), "cannot_connect", id="network"),
        pytest.param(TionApiError("weird"), "unknown", id="api"),
        pytest.param(RuntimeError("bug"), "unknown", id="unexpected"),
    ],
)
async def test_captcha_failure_returns_to_user_form_with_error(
    hass: HomeAssistant, error: Exception, key: str, logins: list[FakeLogin]
) -> None:
    """An external step cannot show errors: they reappear on the user form."""
    flow_id = (
        await _submit_login(
            hass,
            {
                CONF_EMAIL: EMAIL,
                CONF_PASSWORD: "secret",
                CONF_CAPTCHA_BASE_URL: "http://localhost",
            },
        )
    )["flow_id"]
    logins[0].errors["async_get_confirmation_code"] = error

    done = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CAPTCHA_TOKEN: "dD0xtoken"}
    )
    form = await hass.config_entries.flow.async_configure(flow_id)
    again = await hass.config_entries.flow.async_configure(flow_id)

    assert done["type"] is FlowResultType.EXTERNAL_STEP_DONE
    assert done["step_id"] == "user"
    assert form["errors"] == {"base": key}
    assert again["errors"] == {}
    email_key = next(k for k in form["data_schema"].schema if k == CONF_EMAIL)
    assert email_key.description == {"suggested_value": EMAIL}
    url_key = next(k for k in form["data_schema"].schema if k == CONF_CAPTCHA_BASE_URL)
    assert url_key.description == {"suggested_value": "http://localhost"}


async def test_retry_after_captcha_failure_uses_new_login(
    hass: HomeAssistant, logins: list[FakeLogin]
) -> None:
    """Resubmitting credentials starts over with a fresh device key."""
    flow_id = (await _submit_login(hass))["flow_id"]
    logins[0].errors["async_get_confirmation_code"] = TionLoginError(
        TionLoginReason.INVALID_CAPTCHA
    )
    await _solve_captcha(hass, flow_id)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_EMAIL: EMAIL, CONF_PASSWORD: "secret"}
    )

    assert result["type"] is FlowResultType.EXTERNAL_STEP
    assert len(logins) == 2
    assert logins[0].device_key.key_id() != logins[1].device_key.key_id()


@pytest.mark.usefixtures("mock_setup_entry")
async def test_code_step_creates_entry_without_password(
    hass: HomeAssistant, logins: list[FakeLogin]
) -> None:
    """The entry stores e-mail, device key and tokens, never the password."""
    form = await _to_code_step(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_CODE: "6483"}
    )

    assert form["step_id"] == "code"
    assert form["description_placeholders"] == {"email": EMAIL}
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == EMAIL
    device_key = logins[0].device_key
    assert result["data"] == {
        CONF_EMAIL: EMAIL,
        CONF_DEVICE_KEY: device_key.to_pem(),
        CONF_DEVICE_KEY_ID: device_key.key_id(),
        **TOKENS.as_dict(),
    }
    assert TionDeviceKey.from_pem(result["data"][CONF_DEVICE_KEY]).key_id() == (
        device_key.key_id()
    )
    assert logins[0].calls[1:] == [
        ("async_check_confirmation_code", ("6483",)),
        ("async_get_token", ()),
    ]


@pytest.mark.parametrize(
    ("error", "key"),
    [
        pytest.param(
            TionLoginError(TionLoginReason.INVALID_CODE),
            "invalid_code",
            id="wrong_code",
        ),
        pytest.param(TionConnectionError("down"), "cannot_connect", id="network"),
        pytest.param(RuntimeError("bug"), "unknown", id="unexpected"),
    ],
)
@pytest.mark.usefixtures("mock_setup_entry")
async def test_code_step_error_allows_retry(
    hass: HomeAssistant, error: Exception, key: str, logins: list[FakeLogin]
) -> None:
    """A wrong code or a network error keeps the user on the code form."""
    flow_id = (await _to_code_step(hass))["flow_id"]
    logins[0].errors["async_check_confirmation_code"] = error

    failed = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "1111"}
    )
    logins[0].errors.clear()
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert failed["type"] is FlowResultType.FORM
    assert failed["step_id"] == "code"
    assert failed["errors"] == {"base": key}
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_code_step_aborts_when_account_configured_meanwhile(
    hass: HomeAssistant, logins: list[FakeLogin]
) -> None:
    """Another flow finishing first leaves no room for a duplicate entry."""
    flow_id = (await _to_code_step(hass))["flow_id"]
    entry = _add_entry(hass, {CONF_EMAIL: EMAIL})

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert [step for step, _ in logins[0].calls] == [
        "async_get_confirmation_code",
        "async_check_confirmation_code",
        "async_get_token",
    ]


async def test_code_expired_returns_to_user_form(
    hass: HomeAssistant, logins: list[FakeLogin]
) -> None:
    """An expired e-mail token needs a new captcha, so the flow starts over."""
    flow_id = (await _to_code_step(hass))["flow_id"]
    logins[0].errors["async_get_token"] = TionLoginError(TionLoginReason.CODE_EXPIRED)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "code_expired"}


async def test_password_token_aborts(
    hass: HomeAssistant, logins: list[FakeLogin]
) -> None:
    """Accounts without a permanent password cannot log in from HA."""
    flow_id = (await _to_code_step(hass))["flow_id"]
    logins[0].errors["async_check_confirmation_code"] = TionLoginError(
        TionLoginReason.PASSWORD_NOT_SET
    )

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "password_not_set"


REAUTH_FORMS = pytest.mark.parametrize(
    ("init_extra", "step_id"),
    [
        pytest.param({}, "reauth_confirm", id="refused"),
        pytest.param({REAUTH_DATA_STALE: True}, REAUTH_STEP_STALE, id="stale"),
    ],
)


@pytest.mark.parametrize(
    "entry_data",
    [
        pytest.param({CONF_EMAIL: EMAIL, CONF_DEVICE_KEY: "old"}, id="v4_entry"),
        pytest.param(
            {CONF_USERNAME: EMAIL, CONF_PASSWORD: "old", "auth": {"api": "t"}},
            id="legacy_entry",
        ),
    ],
)
@REAUTH_FORMS
@pytest.mark.usefixtures("mock_setup_entry")
async def test_reauth_replaces_entry_data(
    hass: HomeAssistant,
    entry_data: dict[str, Any],
    init_extra: dict[str, Any],
    step_id: str,
    logins: list[FakeLogin],
) -> None:
    """Reauth logs in again with the stored e-mail and rewrites the data."""
    entry = _add_entry(hass, entry_data)

    confirm = await entry.start_reauth_flow(hass, data=init_extra)
    flow_id = confirm["flow_id"]
    external = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_PASSWORD: "new"}
    )
    await _solve_captcha(hass, flow_id)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )
    await hass.async_block_till_done()

    assert confirm["step_id"] == step_id
    assert confirm["description_placeholders"]["email"] == EMAIL
    assert confirm["description_placeholders"]["docs_url"] == DOCS_CAPTCHA_URL
    assert set(confirm["data_schema"].schema) == {CONF_PASSWORD, CONF_CAPTCHA_BASE_URL}
    assert external["type"] is FlowResultType.EXTERNAL_STEP
    assert logins[0].calls[0] == (
        "async_get_confirmation_code",
        (EMAIL, "new", "dD0xtoken"),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {
        CONF_EMAIL: EMAIL,
        CONF_DEVICE_KEY: logins[0].device_key.to_pem(),
        CONF_DEVICE_KEY_ID: logins[0].device_key.key_id(),
        **TOKENS.as_dict(),
    }
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.usefixtures("logins", "mock_setup_entry")
async def test_reauth_login_ends_the_failed_start_streak(hass: HomeAssistant) -> None:
    """Fresh tokens start a new episode of failed starts for that entry only."""
    entry = _add_entry(hass, {CONF_EMAIL: EMAIL, CONF_DEVICE_KEY: "old"})
    hass.data[DATA_START_FAILURES] = {entry.entry_id: 1.0, "other": 2.0}

    flow_id = (await entry.start_reauth_flow(hass))["flow_id"]
    await hass.config_entries.flow.async_configure(flow_id, {CONF_PASSWORD: "new"})
    await _solve_captcha(hass, flow_id)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert hass.data[DATA_START_FAILURES] == {"other": 2.0}


@pytest.mark.usefixtures("logins")
async def test_reauth_prefills_stored_captcha_url(hass: HomeAssistant) -> None:
    """Reauth suggests the address saved by the previous login."""
    entry = _add_entry(
        hass,
        {
            CONF_EMAIL: EMAIL,
            CONF_DEVICE_KEY: "old",
            CONF_CAPTCHA_BASE_URL: "http://localhost",
        },
    )

    confirm = await entry.start_reauth_flow(hass)

    url_key = next(
        k for k in confirm["data_schema"].schema if k == CONF_CAPTCHA_BASE_URL
    )
    assert url_key.description == {"suggested_value": "http://localhost"}


@REAUTH_FORMS
@pytest.mark.usefixtures("logins")
async def test_reauth_rejects_bad_captcha_url(
    hass: HomeAssistant, init_extra: dict[str, Any], step_id: str
) -> None:
    """A malformed address returns the same reauth form with a field error."""
    entry = _add_entry(hass, {CONF_EMAIL: EMAIL, CONF_DEVICE_KEY: "old"})
    confirm = await entry.start_reauth_flow(hass, data=init_extra)

    result = await hass.config_entries.flow.async_configure(
        confirm["flow_id"],
        {CONF_PASSWORD: "secret", CONF_CAPTCHA_BASE_URL: "localhost"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step_id
    assert result["errors"] == {CONF_CAPTCHA_BASE_URL: "invalid_captcha_url"}
    url_key = next(
        k for k in result["data_schema"].schema if k == CONF_CAPTCHA_BASE_URL
    )
    assert url_key.description == {"suggested_value": "localhost"}
    assert result["description_placeholders"]["email"] == EMAIL
    assert result["description_placeholders"]["docs_url"] == DOCS_CAPTCHA_URL


@REAUTH_FORMS
async def test_reauth_captcha_failure_returns_to_reauth_form(
    hass: HomeAssistant,
    init_extra: dict[str, Any],
    step_id: str,
    logins: list[FakeLogin],
) -> None:
    """Reauth errors reappear on the same reauth form, not the user form."""
    entry = _add_entry(hass, {CONF_EMAIL: EMAIL})
    flow_id = (await entry.start_reauth_flow(hass, data=init_extra))["flow_id"]
    await hass.config_entries.flow.async_configure(flow_id, {CONF_PASSWORD: "wrong"})
    logins[0].errors["async_get_confirmation_code"] = TionLoginError(
        TionLoginReason.INVALID_AUTH
    )

    done = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CAPTCHA_TOKEN: "dD0xtoken"}
    )
    form = await hass.config_entries.flow.async_configure(flow_id)

    assert done["step_id"] == step_id
    assert form["step_id"] == step_id
    assert form["errors"] == {"base": "invalid_auth"}


@REAUTH_FORMS
async def test_reauth_code_expired_returns_to_the_same_form(
    hass: HomeAssistant,
    init_extra: dict[str, Any],
    step_id: str,
    logins: list[FakeLogin],
) -> None:
    """An expired e-mail token sends reauth back to the form it came from."""
    entry = _add_entry(hass, {CONF_EMAIL: EMAIL})
    flow_id = (await entry.start_reauth_flow(hass, data=init_extra))["flow_id"]
    await hass.config_entries.flow.async_configure(flow_id, {CONF_PASSWORD: "secret"})
    await _solve_captcha(hass, flow_id)
    logins[0].errors["async_get_token"] = TionLoginError(TionLoginReason.CODE_EXPIRED)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step_id
    assert result["errors"] == {"base": "code_expired"}


@pytest.mark.usefixtures("logins")
async def test_reauth_aborts_on_account_mismatch(hass: HomeAssistant) -> None:
    """An entry whose unique id is not this e-mail's is not overwritten."""
    entry = _add_entry(
        hass,
        {CONF_EMAIL: EMAIL},
        unique_id=hashlib.sha256(b"someone@example.com").hexdigest(),
    )
    flow_id = (await entry.start_reauth_flow(hass))["flow_id"]
    await hass.config_entries.flow.async_configure(flow_id, {CONF_PASSWORD: "secret"})
    await _solve_captcha(hass, flow_id)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CODE: "6483"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data == {CONF_EMAIL: EMAIL}
