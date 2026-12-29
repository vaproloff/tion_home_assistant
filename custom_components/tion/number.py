"""Settings of a room's auto mode (stations) and of a breezer's local PID."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import UnitOfRatio
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import AutoControl, Breezer, Station
from .const import DOMAIN, FALLBACK_SPEED_MAX, PID_NUMBER_KEYS
from .coordinator import TionConfigEntry, TionCoordinator
from .entity import TionEntity, TionRoomAutoEntity, device_views
from .pid_manager import TionPidManager

PARALLEL_UPDATES = 0

MIN_SPEED_KEY, MAX_SPEED_KEY, PID_TARGET_CO2_KEY = PID_NUMBER_KEYS


@dataclass(frozen=True, kw_only=True)
class TionAutoNumberDescription(NumberEntityDescription):
    """A setting of the room's auto mode."""

    field: str
    value_fn: Callable[[AutoControl], int]


AUTO_SPEED_LIMITS = (
    TionAutoNumberDescription(
        key=MIN_SPEED_KEY,
        translation_key="auto_min_speed",
        field="speed_min",
        value_fn=lambda auto: auto.speed_min,
        native_min_value=0,
        native_step=1,
        mode=NumberMode.SLIDER,
    ),
    TionAutoNumberDescription(
        key=MAX_SPEED_KEY,
        translation_key="auto_max_speed",
        field="speed_max",
        value_fn=lambda auto: auto.speed_max,
        native_min_value=0,
        native_step=1,
        mode=NumberMode.SLIDER,
    ),
)

TARGET_CO2 = TionAutoNumberDescription(
    key="target_co2",
    translation_key="target_co2",
    field="co2_target",
    value_fn=lambda auto: auto.co2_target,
    device_class=NumberDeviceClass.CO2,
    native_unit_of_measurement=UnitOfRatio.PARTS_PER_MILLION,
    native_min_value=550,
    native_max_value=1500,
    native_step=10,
    mode=NumberMode.SLIDER,
)


@dataclass(frozen=True, kw_only=True)
class TionPidNumberDescription(NumberEntityDescription):
    """A setting of a breezer's local PID."""

    value_fn: Callable[[TionPidManager, str], int]
    set_fn: Callable[[TionPidManager, str, int], None]


def _check_speed_limits(limits: tuple[int, int], key: str, value: int) -> None:
    """Refuse a new speed limit that puts the minimum above the maximum."""
    speed_min, speed_max = (
        (value, limits[1]) if key == MIN_SPEED_KEY else (limits[0], value)
    )
    if speed_min > speed_max:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="speed_limits_invalid"
        )


PID_SPEED_LIMITS = (
    TionPidNumberDescription(
        key=MIN_SPEED_KEY,
        translation_key="pid_min_speed",
        value_fn=lambda pid, breezer_id: pid.limits(breezer_id)[0],
        set_fn=lambda pid, breezer_id, value: pid.set_limits(
            breezer_id, speed_min=value
        ),
        native_min_value=0,
        native_step=1,
        mode=NumberMode.SLIDER,
    ),
    TionPidNumberDescription(
        key=MAX_SPEED_KEY,
        translation_key="pid_max_speed",
        value_fn=lambda pid, breezer_id: pid.limits(breezer_id)[1],
        set_fn=lambda pid, breezer_id, value: pid.set_limits(
            breezer_id, speed_max=value
        ),
        native_min_value=0,
        native_step=1,
        mode=NumberMode.SLIDER,
    ),
)

PID_TARGET_CO2 = TionPidNumberDescription(
    key=PID_TARGET_CO2_KEY,
    translation_key="pid_target_co2",
    value_fn=lambda pid, breezer_id: pid.target(breezer_id),
    set_fn=lambda pid, breezer_id, value: pid.set_target(breezer_id, value),
    device_class=NumberDeviceClass.CO2,
    native_unit_of_measurement=UnitOfRatio.PARTS_PER_MILLION,
    native_min_value=550,
    native_max_value=1500,
    native_step=10,
    mode=NumberMode.SLIDER,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TionConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add auto mode settings to stations in a room, PID settings to breezers."""
    coordinator = entry.runtime_data.coordinator
    pid = entry.runtime_data.pid
    entities: list[NumberEntity] = []
    for device_view in device_views(coordinator):
        if isinstance(device_view, Breezer):
            if pid.is_configured(device_view.id):
                entities.extend(
                    TionPidSpeedLimitNumber(coordinator, pid, device_view, description)
                    for description in PID_SPEED_LIMITS
                )
                entities.append(
                    TionPidNumber(coordinator, pid, device_view, PID_TARGET_CO2)
                )
        elif device_view.device.room_id is not None:
            entities.extend(
                TionAutoSpeedLimitNumber(coordinator, device_view, description)
                for description in AUTO_SPEED_LIMITS
            )
            entities.append(TionAutoNumber(coordinator, device_view, TARGET_CO2))
    async_add_entities(entities)


class TionAutoNumber(TionRoomAutoEntity[Station], NumberEntity):
    """A setting of the auto mode of the station's room."""

    entity_description: TionAutoNumberDescription

    def __init__(
        self,
        coordinator: TionCoordinator,
        station: Station,
        description: TionAutoNumberDescription,
    ) -> None:
        """Create the setting for one station."""
        super().__init__(coordinator, station, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float:
        """Return the room's setting."""
        auto = self.room_auto
        if TYPE_CHECKING:
            assert auto is not None
        return self.entity_description.value_fn(auto)

    async def async_set_native_value(self, value: float) -> None:
        """Change the room's setting."""
        await self.async_set_room_auto(**{self.entity_description.field: int(value)})


class TionAutoSpeedLimitNumber(TionAutoNumber):
    """A fan speed limit of the room's auto mode, up to its fastest breezer."""

    @property
    def native_max_value(self) -> float:
        """Return the top speed of the fastest breezer in the room."""
        room_id = self.device_view.device.room_id
        return max(
            (
                device_view.speed_max
                for device_view in device_views(self.coordinator)
                if isinstance(device_view, Breezer)
                and device_view.device.room_id == room_id
            ),
            default=FALLBACK_SPEED_MAX,
        )

    async def async_set_native_value(self, value: float) -> None:
        """Change the room's limit; the minimum must not exceed the maximum."""
        if (auto := self.room_auto) is not None:
            _check_speed_limits(
                (auto.speed_min, auto.speed_max),
                self.entity_description.key,
                int(value),
            )
        await super().async_set_native_value(value)


class TionPidNumber(TionEntity[Breezer], NumberEntity):
    """A setting of the breezer's local PID, kept in the entry's options."""

    entity_description: TionPidNumberDescription

    def __init__(
        self,
        coordinator: TionCoordinator,
        pid: TionPidManager,
        breezer: Breezer,
        description: TionPidNumberDescription,
    ) -> None:
        """Create the setting for one breezer."""
        super().__init__(coordinator, breezer, description.key)
        self._pid = pid
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return True: the setting lives in Home Assistant, not in the cloud."""
        return True

    @property
    def native_value(self) -> float:
        """Return the setting."""
        return self.entity_description.value_fn(self._pid, self.device_view.id)

    async def async_set_native_value(self, value: float) -> None:
        """Save the setting; a running PID applies it at once."""
        self.entity_description.set_fn(self._pid, self.device_view.id, int(value))
        self.async_write_ha_state()


class TionPidSpeedLimitNumber(TionPidNumber):
    """A fan speed limit of the breezer's local PID, up to its top speed."""

    @property
    def native_max_value(self) -> float:
        """Return the breezer's top speed."""
        return self.device_view.speed_max

    async def async_set_native_value(self, value: float) -> None:
        """Save the limit; the minimum must not exceed the maximum."""
        _check_speed_limits(
            self._pid.limits(self.device_view.id),
            self.entity_description.key,
            int(value),
        )
        await super().async_set_native_value(value)
