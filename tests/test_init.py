"""Tests for setting up and unloading a Tion account."""

from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.typing import MockHAClientWebSocket, WebSocketGenerator
from syrupy.assertion import SnapshotAssertion

from custom_components.tion.api import (
    TionAccount,
    TionApiError,
    TionAuthError,
    TionConnectionError,
    TionTokens,
)
from custom_components.tion.api.auth import RENEW_STALE_AFTER
from custom_components.tion.api.views import BREEZER_PRODUCTS, STATION_PRODUCTS
from custom_components.tion.const import (
    CONF_DEVICE_KEY,
    CONF_PID_ENABLED,
    DATA_START_FAILURES,
    DOMAIN,
    MODEL_NAMES,
    PID_NUMBER_KEYS,
    REAUTH_STEP_STALE,
)
from custom_components.tion.coordinator import TionCoordinator
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component

from .common import (  # noqa: TID251
    EMAIL,
    ENTRY_DATA,
    pid_options,
    reauth_started,
    reauth_steps,
    setup_entry,
)
from .fake_cloud import (  # noqa: TID251
    BREEZER_4S,
    BREEZER_O2,
    MAGICAIR,
    FakeAuth,
    FakeTionCloud,
    default_account,
    replace_device,
)


def _device(
    device_registry: dr.DeviceRegistry, entry: MockConfigEntry, device_id: str
) -> dr.DeviceEntry | None:
    return device_registry.async_get_device_by_identifier(
        (DOMAIN, device_id), entry.entry_id
    )


def _reversed(account: TionAccount) -> TionAccount:
    location = account.locations[0]
    return replace(
        account, locations=(replace(location, devices=location.devices[::-1]),)
    )


def _without(account: TionAccount, device_id: str) -> TionAccount:
    location = account.locations[0]
    devices = tuple(item for item in location.devices if item.id != device_id)
    return replace(account, locations=(replace(location, devices=devices),))


async def test_setup_and_unload(
    hass: HomeAssistant, init_integration: MockConfigEntry, cloud: FakeTionCloud
) -> None:
    """The entry shares the cloud's snapshot and stops the cloud on unload."""
    assert init_integration.state is ConfigEntryState.LOADED
    coordinator = init_integration.runtime_data
    assert isinstance(coordinator, TionCoordinator)
    assert coordinator.data is cloud.account

    assert await hass.config_entries.async_unload(init_integration.entry_id)

    assert init_integration.state is ConfigEntryState.NOT_LOADED
    assert cloud.stopped
    assert cloud.listeners == []


async def test_unload_unsubscribes_before_stopping(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """The disconnect caused by stopping never reaches the coordinator."""
    listeners_at_stop: list[int] = []
    stop = cloud.async_stop

    async def recording_stop() -> None:
        listeners_at_stop.append(len(cloud.listeners))
        await stop()

    cloud.async_stop = recording_stop
    await setup_entry(hass, config_entry, cloud, auth)

    assert await hass.config_entries.async_unload(config_entry.entry_id)

    assert listeners_at_stop == [0]


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            {CONF_USERNAME: EMAIL, CONF_PASSWORD: "secret"}, id="before_v4_login"
        ),
        pytest.param({**ENTRY_DATA, CONF_DEVICE_KEY: "not a key"}, id="broken_key"),
        pytest.param(
            {key: value for key, value in ENTRY_DATA.items() if key != "access_token"},
            id="missing_token",
        ),
    ],
)
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unusable_entry_asks_to_sign_in(
    hass: HomeAssistant,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    data: dict[str, Any],
) -> None:
    """An entry without a v4 sign-in starts reauthentication."""
    entry = MockConfigEntry(domain=DOMAIN, title=EMAIL, data=data)
    entry.add_to_hass(hass)

    await setup_entry(hass, entry, cloud, auth)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert reauth_started(hass)


@pytest.mark.parametrize(
    ("error", "state", "reauth"),
    [
        pytest.param(
            TionAuthError("expired"), ConfigEntryState.SETUP_ERROR, True, id="auth"
        ),
        pytest.param(
            TionConnectionError("down"),
            ConfigEntryState.SETUP_RETRY,
            False,
            id="connection",
        ),
        pytest.param(
            TionApiError("bad"), ConfigEntryState.SETUP_RETRY, False, id="api"
        ),
    ],
)
async def test_start_errors(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    error: Exception,
    state: ConfigEntryState,
    reauth: bool,
) -> None:
    """A rejected sign-in asks to sign in again; other errors retry later."""
    cloud.start_error = error

    await setup_entry(hass, config_entry, cloud, auth)

    assert config_entry.state is state
    assert reauth_started(hass) is reauth
    assert auth.listeners == []


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(TionConnectionError("down"), id="connection"),
        pytest.param(TionApiError("bad"), id="api"),
    ],
)
async def test_start_failures_open_reauth_after_an_hour(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    freezer: FrozenDateTimeFactory,
    error: Exception,
) -> None:
    """An hour of failed starts asks to sign in; the first successful start closes it."""
    cloud.start_error = error
    with patch(
        "custom_components.tion.async_create_cloud",
        AsyncMock(return_value=(auth, cloud)),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert config_entry.state is ConfigEntryState.SETUP_RETRY
        assert not reauth_started(hass)

        freezer.tick(timedelta(seconds=RENEW_STALE_AFTER))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert config_entry.state is ConfigEntryState.SETUP_RETRY
        assert reauth_steps(hass) == [REAUTH_STEP_STALE]

        cloud.start_error = None
        freezer.tick(timedelta(minutes=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.state is ConfigEntryState.LOADED
    assert not reauth_started(hass)


async def test_auth_failure_at_start_resets_the_failure_record(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An explicit refusal ends the retry streak; the next start counts from zero."""
    cloud.start_error = TionConnectionError("down")
    with patch(
        "custom_components.tion.async_create_cloud",
        AsyncMock(return_value=(auth, cloud)),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert config_entry.state is ConfigEntryState.SETUP_RETRY

        cloud.start_error = TionAuthError("dead")
        freezer.tick(timedelta(minutes=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert config_entry.state is ConfigEntryState.SETUP_ERROR
        assert reauth_started(hass)

        cloud.start_error = TionConnectionError("down")
        freezer.tick(timedelta(seconds=RENEW_STALE_AFTER))
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert not reauth_started(hass)


async def test_auth_failure_at_start_replaces_the_outage_form(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An explicit refusal at start swaps the open "outage" form for the confirm one."""
    cloud.start_error = TionConnectionError("down")
    with patch(
        "custom_components.tion.async_create_cloud",
        AsyncMock(return_value=(auth, cloud)),
    ):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=RENEW_STALE_AFTER))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert reauth_steps(hass) == [REAUTH_STEP_STALE]

        cloud.start_error = TionAuthError("dead")
        freezer.tick(timedelta(minutes=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert reauth_steps(hass) == ["reauth_confirm"]


async def test_renewed_tokens_are_saved_without_reload(
    init_integration: MockConfigEntry, auth: FakeAuth
) -> None:
    """New tokens land in the entry data; the entry keeps running."""
    coordinator = init_integration.runtime_data
    tokens = TionTokens(
        access_token="new-access",
        renew_session_token="new-renew",
        access_expires_at=4_200_000_000.0,
        refresh_expires_at=4_300_000_000.0,
    )

    auth.renew(tokens)

    assert init_integration.data == {**ENTRY_DATA, **tokens.as_dict()}
    assert init_integration.state is ConfigEntryState.LOADED
    assert init_integration.runtime_data is coordinator


async def test_background_auth_error_asks_to_sign_in(
    hass: HomeAssistant, init_integration: MockConfigEntry, cloud: FakeTionCloud
) -> None:
    """The cloud giving up on a rejected sign-in starts reauthentication."""
    cloud.auth_error = TionAuthError("renew session expired")
    cloud.push(cloud.account)
    await hass.async_block_till_done()

    assert reauth_started(hass)


@pytest.mark.usefixtures("init_integration")
async def test_device_registry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Supported devices are registered with their model and room."""
    devices = dr.async_entries_for_config_entry(device_registry, config_entry.entry_id)

    assert sorted(devices, key=lambda device: device.name or "") == snapshot


def _via(
    device_registry: dr.DeviceRegistry, entry: MockConfigEntry, device_id: str
) -> str | None:
    device = _device(device_registry, entry, device_id)
    assert device is not None
    return device.via_device_id


@pytest.mark.parametrize(
    "account",
    [
        pytest.param(default_account(), id="station_first"),
        pytest.param(_reversed(default_account()), id="breezer_first"),
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_breezer_is_linked_to_its_station(
    device_registry: dr.DeviceRegistry, config_entry: MockConfigEntry
) -> None:
    """The breezer's page names the station it is connected through."""
    station = _device(device_registry, config_entry, MAGICAIR)

    assert station is not None
    assert _via(device_registry, config_entry, BREEZER_4S) == station.id
    assert _via(device_registry, config_entry, MAGICAIR) is None


async def test_link_goes_when_the_station_leaves_the_account(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """The registry keeps the station's entry, but the breezer lets go of it."""
    await setup_entry(hass, config_entry, cloud, auth)
    assert _via(device_registry, config_entry, BREEZER_4S) is not None
    await hass.config_entries.async_unload(config_entry.entry_id)

    await setup_entry(
        hass, config_entry, FakeTionCloud(_without(default_account(), MAGICAIR)), auth
    )

    assert _device(device_registry, config_entry, MAGICAIR) is not None
    assert _via(device_registry, config_entry, BREEZER_4S) is None


@pytest.mark.parametrize(
    "account",
    [
        pytest.param(
            replace_device(
                default_account(),
                BREEZER_4S,
                macs=default_account().device(MAGICAIR).macs,
            ),
            id="shared_mac",
        )
    ],
)
@pytest.mark.usefixtures("init_integration")
async def test_devices_merged_by_a_shared_mac_are_not_linked(
    device_registry: dr.DeviceRegistry, config_entry: MockConfigEntry
) -> None:
    """A breezer and its station merged by one MAC still load; a guard."""
    merged = _device(device_registry, config_entry, BREEZER_4S)

    assert config_entry.state is ConfigEntryState.LOADED
    assert merged == _device(device_registry, config_entry, MAGICAIR)
    assert merged is not None and merged.via_device_id is None


async def _remove_device(client: MockHAClientWebSocket, device_id: str) -> Any:
    await client.send_json_auto_id(
        {"type": "config/device_registry/remove", "device_id": device_id}
    )
    return await client.receive_json()


async def test_remove_only_devices_gone_from_the_account(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    cloud: FakeTionCloud,
    device_registry: dr.DeviceRegistry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """A device can be removed once the account no longer has it."""
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    device = _device(device_registry, init_integration, BREEZER_O2)
    assert device is not None

    response = await _remove_device(client, device.id)
    assert not response["success"]
    assert "rejected by integration" in response["error"]["message"]
    assert device_registry.async_get(device.id) is not None

    cloud.push(replace_device(cloud.account, BREEZER_O2, id="GONE000001"))
    response = await _remove_device(client, device.id)
    assert response["success"]
    assert device_registry.async_get(device.id) is None


@pytest.mark.parametrize(
    "identifiers",
    [
        pytest.param({(DOMAIN, BREEZER_O2)}, id="tion-device"),
        pytest.param({("other", "device")}, id="other-integration-device"),
    ],
)
@pytest.mark.parametrize(
    ("error", "state"),
    [
        pytest.param(
            TionConnectionError("down"), ConfigEntryState.SETUP_RETRY, id="retry"
        ),
        pytest.param(TionAuthError("bad"), ConfigEntryState.SETUP_ERROR, id="error"),
    ],
)
async def test_device_is_kept_while_entry_is_not_loaded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    device_registry: dr.DeviceRegistry,
    identifiers: set[tuple[str, str]],
    error: Exception,
    state: ConfigEntryState,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Without a running entry the account is unknown, so nothing is removable."""
    cloud.start_error = error
    await setup_entry(hass, config_entry, cloud, auth)
    assert config_entry.state is state
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers=identifiers
    )
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)

    response = await _remove_device(client, device.id)

    assert not response["success"]
    assert "rejected by integration" in response["error"]["message"]
    assert device_registry.async_get(device.id) is not None


PID_NUMBERS_4S = {f"{BREEZER_4S}_{key}" for key in PID_NUMBER_KEYS}
KEPT_NUMBERS = {f"{MAGICAIR}_min_speed_set", "GONE000001_min_speed_set"}


@pytest.mark.parametrize(
    ("options", "remaining"),
    [
        pytest.param({}, KEPT_NUMBERS, id="without_pid"),
        pytest.param(
            pid_options(**{CONF_PID_ENABLED: False}), KEPT_NUMBERS, id="pid_disabled"
        ),
        pytest.param(pid_options(), KEPT_NUMBERS | PID_NUMBERS_4S, id="pid_set_up"),
    ],
)
async def test_pid_numbers_of_breezers_without_pid_are_removed(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    remaining: set[str],
) -> None:
    """Setup drops PID numbers of breezers without PID; others stay."""
    for unique_id in PID_NUMBERS_4S | KEPT_NUMBERS:
        entity_registry.async_get_or_create(
            Platform.NUMBER, DOMAIN, unique_id, config_entry=config_entry
        )

    with patch("custom_components.tion.PLATFORMS", []):
        await setup_entry(hass, config_entry, cloud, auth)

    assert {
        entity.unique_id
        for entity in er.async_entries_for_config_entry(
            entity_registry, config_entry.entry_id
        )
    } == remaining


def test_every_supported_model_has_a_name() -> None:
    """Every product the integration supports has a model name."""
    assert set(MODEL_NAMES) == BREEZER_PRODUCTS | STATION_PRODUCTS


async def test_conflicting_registry_device_does_not_fail_the_account(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A device that cannot be registered is skipped; the others still load."""
    mac = cloud.account.device(BREEZER_4S).macs[0]
    device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, BREEZER_4S)},
    )
    device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("other", "device")},
        connections={(dr.CONNECTION_NETWORK_MAC, mac)},
    )

    with patch("custom_components.tion.PLATFORMS", []):
        await setup_entry(hass, config_entry, cloud, auth)

    assert config_entry.state is ConfigEntryState.LOADED
    assert _device(device_registry, config_entry, MAGICAIR) is not None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "Could not register" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "Breezer 4S" in warnings[0]
    assert BREEZER_4S not in caplog.text
    assert mac not in caplog.text


TRANSLATIONS = Path(__file__).parents[1] / "custom_components/tion/translations"


def _not_moved(account: TionAccount) -> TionAccount:
    return replace(
        account,
        locations=tuple(
            replace(location, needs_migration=True) for location in account.locations
        ),
    )


def _issue_id(entry: MockConfigEntry) -> str:
    return f"account_not_migrated_{entry.entry_id}"


@pytest.mark.parametrize("account", [_not_moved(default_account())])
async def test_account_not_moved_raises_an_issue(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    issue_registry: ir.IssueRegistry,
) -> None:
    """An account still on the old cloud loads and asks to move it in the app."""
    with patch("custom_components.tion.PLATFORMS", []):
        await setup_entry(hass, config_entry, cloud, auth)

    assert config_entry.state is ConfigEntryState.LOADED
    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry))
    assert issue is not None
    assert issue.translation_key == "account_not_migrated"
    assert issue.translation_placeholders == {"email": EMAIL}
    assert issue.severity is ir.IssueSeverity.ERROR
    assert not issue.is_fixable


async def test_moved_account_clears_the_issue(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Once the account is moved, the next load removes the issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(config_entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="account_not_migrated",
        translation_placeholders={"email": EMAIL},
    )

    with patch("custom_components.tion.PLATFORMS", []):
        await setup_entry(hass, config_entry, cloud, auth)

    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is None


@pytest.mark.parametrize("account", [_not_moved(default_account())])
async def test_removing_the_entry_clears_the_issue(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Removing the entry removes its issue."""
    with patch("custom_components.tion.PLATFORMS", []):
        await setup_entry(hass, config_entry, cloud, auth)
    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is not None

    await hass.config_entries.async_remove(config_entry.entry_id)

    assert issue_registry.async_get_issue(DOMAIN, _issue_id(config_entry)) is None


async def test_removing_the_entry_forgets_its_failed_starts(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
) -> None:
    """Removing the entry drops only its own failed-start record."""
    with patch("custom_components.tion.PLATFORMS", []):
        await setup_entry(hass, config_entry, cloud, auth)
    hass.data[DATA_START_FAILURES] = {config_entry.entry_id: 1.0, "other": 2.0}

    await hass.config_entries.async_remove(config_entry.entry_id)

    assert hass.data[DATA_START_FAILURES] == {"other": 2.0}


@pytest.mark.parametrize(
    ("language", "promise"),
    [
        pytest.param("en", "disappears by itself", id="en"),
        pytest.param("ru", "исчезнет сам", id="ru"),
    ],
)
def test_translations_cover_the_issue_and_reauth(language: str, promise: str) -> None:
    """The issue and the re-login text are translated with their placeholders."""
    strings = json.loads((TRANSLATIONS / f"{language}.json").read_text("utf-8"))

    issue = strings["issues"]["account_not_migrated"]
    assert "{" not in issue["title"]
    assert "{email}" in issue["description"]
    config = strings["config"]
    steps = config["step"]
    assert "{email}" in steps["reauth_confirm"]["description"]
    assert "{email}" in steps["reauth_stale"]["description"]
    for step in ("user", "reauth_confirm", "reauth_stale"):
        assert "{docs_url}" in steps[step]["description"]
        assert "captcha_base_url" in steps[step]["data"]
        assert "captcha_base_url" in steps[step]["data_description"]
    assert steps["reauth_stale"]["data"] == steps["reauth_confirm"]["data"]
    assert (
        steps["reauth_stale"]["data_description"]
        == steps["reauth_confirm"]["data_description"]
    )
    assert promise in steps["reauth_stale"]["description"]
    assert promise not in steps["reauth_confirm"]["description"]
    for step in ("reauth_confirm", "reauth_stale"):
        reauth = steps[step]["description"]
        assert "30" not in reauth
        assert "reload" not in reauth.lower()
        assert "перезагрузите" not in reauth
    assert "invalid_captcha_url" in config["error"]
    assert "localhost" in config["error"]["invalid_captcha"]


@pytest.mark.parametrize("language", ["en", "ru"])
def test_translations_cover_the_device_error(language: str) -> None:
    """The device timeout error is translated and names the device."""
    strings = json.loads((TRANSLATIONS / f"{language}.json").read_text("utf-8"))

    assert "{device}" in strings["exceptions"]["device_not_responding"]["message"]
