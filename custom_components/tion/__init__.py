"""The Tion integration."""

import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.typing import ConfigType

from .api import (
    Breezer,
    TionAccount,
    TionApiError,
    TionAuthError,
    TionConnectionError,
    TionDeviceKey,
    TionTokens,
    view,
)
from .const import CONF_DEVICE_KEY, DOMAIN, MODEL_NAMES, PID_NUMBER_KEYS
from .coordinator import TionConfigEntry, TionCoordinator, TionRuntimeData
from .entity import unique_id
from .migration import async_delete_migration_issue, async_migrate_old_setup
from .options import with_sensor_renamed
from .pid_manager import TionPidManager
from .reauth import (
    async_abort_reauth_flows,
    async_forget_failed_starts,
    async_note_failed_start,
    async_open_reauth,
)
from .session import async_create_cloud

_LOGGER = logging.getLogger(__name__)

MANUFACTURER = "Tion"
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Tion integration."""
    _async_follow_sensor_renames(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TionConfigEntry) -> bool:
    """Set up a Tion account from a config entry."""
    try:
        device_key = TionDeviceKey.from_pem(entry.data[CONF_DEVICE_KEY])
        tokens = TionTokens.from_dict(entry.data)
    except (KeyError, TypeError, ValueError) as err:
        # Entries from before the v4 login hold a username and a password.
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from err

    auth, cloud = await async_create_cloud(
        hass,
        device_key,
        tokens,
        lambda coro, name: entry.async_create_background_task(hass, coro, name),
    )

    @callback
    def _save_tokens(new_tokens: TionTokens) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, **new_tokens.as_dict()}
        )

    entry.async_on_unload(auth.add_update_listener(_save_tokens))

    try:
        await cloud.async_start()
    except TionAuthError as err:
        # A refusal ends HA's retry loop; the next start is a new streak.
        async_forget_failed_starts(hass, entry)
        # Replaces an open outage form; the request HA makes itself is deduplicated.
        async_open_reauth(hass, entry, stale=False)
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from err
    except TionConnectionError as err:
        async_note_failed_start(hass, entry)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="cloud_unavailable"
        ) from err
    except TionApiError as err:
        async_note_failed_start(hass, entry)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="cloud_error"
        ) from err
    if async_forget_failed_starts(hass, entry):
        async_abort_reauth_flows(hass, entry)
    # Unload callbacks run last-in first-out: the coordinator, registered
    # below, stops listening before the cloud stops.
    entry.async_on_unload(cloud.async_stop)

    account = cloud.account
    async_migrate_old_setup(hass, entry, account)
    coordinator = TionCoordinator(hass, entry, cloud)
    pid = TionPidManager(hass, entry, coordinator)
    entry.runtime_data = TionRuntimeData(coordinator, pid)
    entry.async_on_unload(pid.async_stop)
    _register_devices(hass, entry, account)
    _remove_stale_pid_numbers(hass, entry, pid)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TionConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: TionConfigEntry) -> None:
    """Drop the entry's repair issue and failed-start record."""
    async_delete_migration_issue(hass, entry)
    async_forget_failed_starts(hass, entry)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: TionConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device the account no longer has."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    account = entry.runtime_data.coordinator.data
    return not any(
        domain == DOMAIN and account.device(device_id) is not None
        for domain, device_id in device_entry.identifiers
    )


@callback
def _async_follow_sensor_renames(hass: HomeAssistant) -> None:
    """Keep the CO2 sensor of local PID in the options when it is renamed.

    Followed for the integration, not per entry, so that an entry that is not
    loaded, while it retries its setup or waits for a new login, keeps up too.
    """

    @callback
    def _async_is_rename(event_data: er.EventEntityRegistryUpdatedData) -> bool:
        return "old_entity_id" in event_data

    @callback
    def _async_sensor_renamed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if TYPE_CHECKING:
            assert event.data["action"] == "update"
        old_entity_id = event.data["old_entity_id"]
        new_entity_id = event.data["entity_id"]
        for entry in hass.config_entries.async_entries(DOMAIN):
            options = with_sensor_renamed(entry.options, old_entity_id, new_entity_id)
            if options is not None:
                hass.config_entries.async_update_entry(entry, options=options)

    hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        _async_sensor_renamed,
        event_filter=_async_is_rename,
    )


def _remove_stale_pid_numbers(
    hass: HomeAssistant, entry: TionConfigEntry, pid: TionPidManager
) -> None:
    """Remove the PID numbers of breezers that no longer have local PID set up."""
    stale = {
        unique_id(device.id, key)
        for device in entry.runtime_data.coordinator.data.devices()
        if isinstance(view(device), Breezer) and not pid.is_configured(device.id)
        for key in PID_NUMBER_KEYS
    }
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain == Platform.NUMBER and entity.unique_id in stale:
            registry.async_remove(entity.entity_id)


def _register_devices(
    hass: HomeAssistant, entry: TionConfigEntry, account: TionAccount
) -> None:
    """Register the supported devices, each linked to the gateway it is behind."""
    registry = dr.async_get(hass)
    registry_ids: dict[str | None, str] = {}
    for device in account.devices():
        if view(device) is None:
            _LOGGER.debug("Skipping unsupported Tion device model %s", device.model)
            continue
        room = account.room_of(device)
        try:
            registry_ids[device.id] = registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, device.id)},
                connections={(dr.CONNECTION_NETWORK_MAC, mac) for mac in device.macs},
                manufacturer=MANUFACTURER,
                model=MODEL_NAMES[device.product_id],
                model_id=device.product_id,
                name=device.name,
                sw_version=str(device.firmware),
                hw_version=str(device.hardware),
                suggested_area=room.name if room is not None else None,
            ).id
        except dr.DeviceInfoError, dr.DeviceCollisionError:
            _LOGGER.warning(
                "Could not register a %s: another device in the registry conflicts with it",
                MODEL_NAMES[device.product_id],
            )
    for device in account.devices():
        if (registry_id := registry_ids.get(device.id)) is None:
            continue
        gateway_id = registry_ids.get(device.parent_id)
        registry.async_update_device(
            registry_id,
            # The registry merges devices with a common MAC into one entry.
            via_device_id=gateway_id if gateway_id != registry_id else None,
        )
