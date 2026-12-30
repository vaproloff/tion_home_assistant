"""Base entity of the Tion integration."""

from collections.abc import Awaitable, Callable, Iterator
import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import (
    AutoControl,
    Breezer,
    Room,
    Station,
    TionApiError,
    TionAuthError,
    TionCommandError,
    TionConnectionError,
    TionDeviceNotFoundError,
    TionDeviceTimeoutError,
    TionRoomAutoUnavailableError,
    TionSpeedLimitsError,
    TionSpeedOutOfRangeError,
    view,
)
from .const import DOMAIN
from .coordinator import TionCoordinator

_LOGGER = logging.getLogger(__name__)


def device_views(coordinator: TionCoordinator) -> Iterator[Breezer | Station]:
    """Iterate over the views of the account's supported devices."""
    for device in coordinator.data.devices():
        if (device_view := view(device)) is not None:
            yield device_view


def unique_id(device_id: str, key: str | None) -> str:
    """Return the unique_id of a device's entity; key None is its main entity."""
    return f"{device_id}_{key}" if key is not None else device_id


class TionEntity[ViewT: Breezer | Station](CoordinatorEntity[TionCoordinator]):
    """An entity of one device of the account."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: TionCoordinator, device_view: ViewT, key: str | None
    ) -> None:
        """Bind the entity to a device; key None makes the device's main entity."""
        super().__init__(coordinator)
        self._view: ViewT = device_view
        self._attr_unique_id = unique_id(device_view.id, key)
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_view.id)})

    @property
    def device_view(self) -> ViewT:
        """Return the device's view, the last known one if it left the account."""
        if (latest := self._latest_view()) is not None:
            self._view = latest
        return self._view

    @property
    def available(self) -> bool:
        """Return True while the device and its gateway are reachable."""
        # Not CoordinatorEntity.available: while the live channel is up, a
        # failed periodic refresh does not make the pushed state stale.
        return self._latest_view() is not None and self.coordinator.device_available(
            self._view.id
        )

    @property
    def room(self) -> Room | None:
        """Return the device's room."""
        return self.coordinator.data.room_of(self.device_view.device)

    @property
    def room_auto(self) -> AutoControl | None:
        """Return the auto mode of the device's room, if it is set up."""
        return room.configured_auto if (room := self.room) is not None else None

    async def async_send_command(self, **changes: Any) -> None:
        """Set properties of the device; returns once the device confirms."""
        await self._async_cloud_call(
            lambda: self.coordinator.cloud.async_command(
                self.device_view.command(**changes)
            )
        )

    async def async_set_room_auto(self, **changes: Any) -> None:
        """Change the auto mode of the device's room."""
        if (room := self.room) is None:
            raise self._device_error("no_room_auto")
        await self._async_cloud_call(
            lambda: self.coordinator.cloud.async_set_auto_control(room.id, **changes)
        )

    async def _async_cloud_call(self, call: Callable[[], Awaitable[None]]) -> None:
        try:
            await call()
        except TionCommandError as err:
            _LOGGER.debug(
                "Device %s rejected a command (code %s): %s",
                self.device_view.id,
                err.code,
                err.message,
            )
            raise self._device_error("command_rejected") from err
        except TionDeviceTimeoutError as err:
            raise self._device_error("device_not_responding") from err
        except TionConnectionError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cloud_unavailable"
            ) from err
        except TionAuthError as err:
            self.coordinator.async_request_reauth()
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except TionApiError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cloud_error"
            ) from err
        except TionDeviceNotFoundError as err:
            raise self._device_error("device_not_found") from err
        except TionRoomAutoUnavailableError as err:
            raise self._device_error("no_room_auto") from err
        except TionSpeedOutOfRangeError as err:
            raise self._device_error("speed_out_of_range") from err
        except TionSpeedLimitsError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="speed_limits_invalid"
            ) from err

    def _device_error(self, translation_key: str) -> HomeAssistantError:
        """Return an error whose message names the device."""
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders={"device": self.device_view.device.name},
        )

    def _latest_view(self) -> ViewT | None:
        device = self.coordinator.data.device(self._view.id)
        if device is None:
            return None
        if device is self._view.device:
            return self._view
        latest = view(device)
        return latest if isinstance(latest, type(self._view)) else None


class TionRoomAutoEntity[ViewT: Breezer | Station](TionEntity[ViewT]):
    """An entity of the auto mode of the device's room."""

    @property
    def available(self) -> bool:
        """Return True while the device is reachable and its room has auto mode."""
        return super().available and self.room_auto is not None
