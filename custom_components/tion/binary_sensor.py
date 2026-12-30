"""Filter replacement sensor of Tion breezers."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Breezer
from .coordinator import TionConfigEntry, TionCoordinator
from .entity import TionEntity, device_views

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TionConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a filter sensor to each breezer that reports its filter."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        TionFilterBinarySensor(coordinator, device_view)
        for device_view in device_views(coordinator)
        if isinstance(device_view, Breezer)
        and device_view.supports("filter_needs_replacement")
    )


class TionFilterBinarySensor(TionEntity[Breezer], BinarySensorEntity):
    """On when the breezer asks for a new filter."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "filter_need_replacement"

    def __init__(self, coordinator: TionCoordinator, breezer: Breezer) -> None:
        """Create the sensor for one breezer."""
        super().__init__(coordinator, breezer, "filter_need_replacement")

    @property
    def is_on(self) -> bool | None:
        """Return True if the filter must be replaced."""
        return self.device_view.filter_needs_replacement
