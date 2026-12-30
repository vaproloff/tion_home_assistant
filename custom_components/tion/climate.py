"""Climate entity of Tion breezers."""

import asyncio
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self

from homeassistant.components.climate import (
    FAN_AUTO,
    PRESET_NONE,
    ClimateEntity,
    ClimateEntityFeature,
    ClimateServiceArgument,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_WHOLE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .api import Breezer, Device, Flap
from .const import CONF_PRESETS
from .coordinator import TionConfigEntry, TionCoordinator
from .entity import TionEntity, device_views
from .pid_manager import TionPidManager
from .presets import (
    Baseline,
    ManualPreset,
    PidBaseline,
    PidPreset,
    Preset,
    SpeedBaseline,
    TionPresetController,
    baseline_from_storage,
    baseline_to_storage,
    visible_presets,
)

PARALLEL_UPDATES = 0

FAN_LOCAL_PID = "local_pid"


class SwingMode(StrEnum):
    """Supported swing modes."""

    SWING_INSIDE = "inside"
    SWING_OUTSIDE = "outside"
    SWING_MIXED = "mixed"


SWING_MODES = {
    Flap.OUTSIDE: SwingMode.SWING_OUTSIDE,
    Flap.INSIDE: SwingMode.SWING_INSIDE,
    Flap.MIXED: SwingMode.SWING_MIXED,
}
FLAPS = {swing_mode: flap for flap, swing_mode in SWING_MODES.items()}

# The values of FAN_AUTO and FAN_LOCAL_PID, which type as plain str.
type HeldRegime = Literal["auto", "local_pid"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TionConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a climate entity for each breezer."""
    coordinator = entry.runtime_data.coordinator
    pid = entry.runtime_data.pid
    async_add_entities(
        TionClimate(coordinator, pid, device_view)
        for device_view in device_views(coordinator)
        if isinstance(device_view, Breezer)
    )


@dataclass(slots=True)
class TionClimateExtraData(ExtraStoredData):
    """What the climate entity keeps across restarts and reloads."""

    pid_active: bool
    held: HeldRegime | None
    preset_mode: str | None
    preset_baseline: Baseline | None

    def as_dict(self) -> dict[str, Any]:
        """Return the data to store."""
        return {
            "pid_active": self.pid_active,
            "held": self.held,
            "preset_mode": self.preset_mode,
            "preset_baseline": baseline_to_storage(self.preset_baseline)
            if self.preset_baseline is not None
            else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Rebuild stored data, dropping values of another shape."""
        held = data.get("held")
        preset_mode = data.get("preset_mode")
        preset_baseline = data.get("preset_baseline")
        return cls(
            pid_active=data.get("pid_active") is True,
            held=held if held in (FAN_AUTO, FAN_LOCAL_PID) else None,
            preset_mode=preset_mode if isinstance(preset_mode, str) else None,
            preset_baseline=baseline_from_storage(preset_baseline)
            if isinstance(preset_baseline, dict)
            else None,
        )


class TionClimate(TionEntity[Breezer], ClimateEntity, RestoreEntity):
    """A breezer: power, fan speed and regime, presets, heating and the flap."""

    _attr_name = None
    _attr_translation_key = "tion_breezer"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = PRECISION_WHOLE
    _attr_target_temperature_step = 1

    def __init__(
        self, coordinator: TionCoordinator, pid: TionPidManager, breezer: Breezer
    ) -> None:
        """Create the climate entity of one breezer."""
        super().__init__(coordinator, breezer, None)
        self._pid = pid
        presets = coordinator.config_entry.options.get(CONF_PRESETS, {})
        self._presets = TionPresetController(
            visible_presets(
                presets.get(breezer.id, {}),
                pid_configured=pid.is_configured(breezer.id),
            )
        )
        # Auto or local PID that waits for the breezer to be turned on here.
        self._held: HeldRegime | None = None
        # Held while the regime changes: one change at a time.
        self._regime_lock = asyncio.Lock()
        # A change that ends after the removal starts no PID, which nothing would
        # stop, and writes no state.
        self._removed = False

    async def async_added_to_hass(self) -> None:
        """Follow the breezer's PID and restore the regime and preset."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._pid.add_listener(self.device_view.id, self._handle_pid_update)
        )
        self.async_on_remove(
            self.coordinator.cloud.add_foreign_command_listener(
                self._handle_foreign_command
            )
        )
        if (last := await self.async_get_last_extra_data()) is not None:
            self._restore(TionClimateExtraData.from_dict(last.as_dict()))

    async def async_will_remove_from_hass(self) -> None:
        """Stop the breezer's PID; its regime is stored already for a reload."""
        await super().async_will_remove_from_hass()
        self._removed = True
        self._pid.stop(self.device_view.id)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity_id in place: PID and the listeners follow the breezer."""
        super().async_entity_id_changed(old_entity_id)

    @property
    def extra_restore_state_data(self) -> TionClimateExtraData:
        """Return the regime, the active preset and the baseline to restore."""
        return TionClimateExtraData(
            pid_active=self._pid.is_active(self.device_view.id),
            held=self._held,
            preset_mode=self._presets.preset_mode,
            preset_baseline=self._presets.saved,
        )

    @property
    def _heater_installed(self) -> bool:
        return self.device_view.heater_installed is True

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return the features the breezer has now."""
        features = (
            ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self._heater_installed:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if self.device_view.flap_modes:
            features |= ClimateEntityFeature.SWING_MODE
        if self._presets.has_presets:
            features |= ClimateEntityFeature.PRESET_MODE
        return features

    @property
    def min_temp(self) -> float:
        """Return the lowest target temperature."""
        return self.device_view.target_temperature_range[0]

    @property
    def max_temp(self) -> float:
        """Return the highest target temperature."""
        return self.device_view.target_temperature_range[1]

    @property
    def native_current_temperature(self) -> float | None:
        """Return the temperature of the air the breezer blows in."""
        return self.device_view.temperature_outlet

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature of the blown-in air."""
        return self.device_view.target_temperature

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return the modes the breezer has."""
        modes = [HVACMode.OFF, HVACMode.FAN_ONLY]
        if self._heater_installed:
            modes.append(HVACMode.HEAT)
        return modes

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return off, fan only, or heat when the heater is allowed."""
        breezer = self.device_view
        if breezer.is_on is None:
            return None
        if not self._turned_on:
            return HVACMode.OFF
        if self._heater_installed and breezer.heater_enabled:
            return HVACMode.HEAT
        return HVACMode.FAN_ONLY

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return what the breezer is doing."""
        breezer = self.device_view
        if breezer.is_on is None:
            return None
        if not breezer.is_on:
            return HVACAction.IDLE if self._driven else HVACAction.OFF
        # Only the 4S reports heater power; the others heat whenever allowed.
        if breezer.supports("heater_power"):
            heating = (breezer.heater_power or 0) > 0
        else:
            heating = self.hvac_mode is HVACMode.HEAT
        return HVACAction.HEATING if heating else HVACAction.FAN

    @property
    def fan_modes(self) -> list[str]:
        """Return auto (the room has auto mode), local PID (set up) and speeds."""
        modes = []
        if self.room_auto is not None:
            modes.append(FAN_AUTO)
        if self._pid.is_configured(self.device_view.id):
            modes.append(FAN_LOCAL_PID)
        speeds = range(1, self.device_view.speed_max + 1)
        return [*modes, *(str(speed) for speed in speeds)]

    @property
    def fan_mode(self) -> str | None:
        """Return the regime the breezer runs in, or will once it is turned on."""
        if self._room_auto_enabled:
            return FAN_AUTO
        breezer = self.device_view
        if self._pid.is_active(breezer.id):
            return FAN_LOCAL_PID
        # A breezer that is on although a regime waits was turned on elsewhere, or
        # has not obeyed the last "off" yet.
        if not breezer.is_on and self._waiting is not None:
            return self._waiting
        return None if (speed := self._speed) is None else str(speed)

    @property
    def _speed(self) -> int | None:
        """Return the speed the breezer runs at, or will once it is turned on."""
        # The room's auto mode leaves 0 when it stops the fan; a 4S then starts at 1.
        speed = self.device_view.speed
        return None if speed is None else max(speed, 1)

    @property
    def _waiting(self) -> HeldRegime | None:
        """Return the held regime unless Tion or the options no longer have it."""
        return self._held if self._held in self.fan_modes else None

    @property
    def _room_auto_enabled(self) -> bool:
        return (auto := self.room_auto) is not None and auto.enabled

    @property
    def _driven(self) -> bool:
        """Return whether the room's auto mode or local PID decides if the fan runs."""
        return self._room_auto_enabled or self._pid.is_active(self.device_view.id)

    @property
    def _turned_on(self) -> bool:
        return self._driven or self.device_view.is_on is True

    @property
    def _pid_picked(self) -> bool:
        """Return whether local PID runs or waits for the breezer to be turned on."""
        return (
            self._pid.is_active(self.device_view.id) or self._waiting == FAN_LOCAL_PID
        )

    @property
    def _pid_decides_power(self) -> bool:
        """Return whether local PID, running or waiting, can decide if the fan runs."""
        return self._pid_picked and self._pid.can_step(self.device_view.id)

    @property
    def preset_modes(self) -> list[str]:
        """Return none and the breezer's presets."""
        return self._presets.preset_modes

    @property
    def preset_mode(self) -> str:
        """Return the active preset, or none if the breezer does not run as it says."""
        preset = self._presets.active_preset()
        if preset is None or not self._runs(preset):
            return PRESET_NONE
        return self._presets.preset_mode

    @property
    def swing_modes(self) -> list[str]:
        """Return where the breezer can take air from."""
        return [SWING_MODES[flap] for flap in self.device_view.flap_modes]

    @property
    def swing_mode(self) -> str | None:
        """Return where the breezer takes air from."""
        flap = self.device_view.flap
        return SWING_MODES[flap] if flap is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the room's mode, the speed (0 when off), heater power and PID."""
        breezer = self.device_view
        auto = self.room_auto
        attributes: dict[str, Any] = {
            "mode": None if auto is None else ("auto" if auto.enabled else "manual"),
            "speed": breezer.speed if breezer.is_on else 0,
        }
        if breezer.heater_power is not None:
            attributes["power"] = breezer.heater_power
        if self._pid.is_configured(breezer.id):
            attributes["pid_active"] = self._pid.is_active(breezer.id)
            attributes["pid_status"] = self._pid.status(breezer.id).value
        return attributes

    async def async_turn_on(self) -> None:
        """Turn the breezer on."""
        await self._async_power_on()

    async def async_turn_off(self) -> None:
        """Turn the breezer off."""
        await self._async_power_off()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Turn the breezer off, or on with the heater allowed or not."""
        if hvac_mode is HVACMode.OFF:
            await self._async_power_off()
            return
        changes: dict[str, bool] = {}
        if self._heater_installed:
            changes["heater_enabled"] = hvac_mode is HVACMode.HEAT
        await self._async_power_on(**changes)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the target temperature, after the mode if one is given."""
        if (hvac_mode := kwargs.get(ClimateServiceArgument.HVAC_MODE)) is not None:
            await self.async_handle_set_hvac_mode_service(hvac_mode)
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.async_send_command(target_temperature=temperature)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Hand the speed to the room's auto mode or local PID, or set it."""
        async with self._regime_change():
            if fan_mode == FAN_LOCAL_PID:
                await self._async_pick_pid(None)
            elif fan_mode == FAN_AUTO:
                if self._turned_on:
                    with self._without_pid():
                        await self.async_set_room_auto(enabled=True)
                else:
                    # The room's auto mode would turn the breezer on.
                    self._held = "auto"
            else:
                await self._async_run_at(int(fan_mode))
            self._release_preset()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Run the breezer as a preset says, or return to the regime before it."""
        async with self._regime_change():
            if preset_mode != PRESET_NONE:
                await self._async_enter_preset(preset_mode)
            elif self.preset_mode != PRESET_NONE:
                await self._async_leave_preset()

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set where the breezer takes air from."""
        await self.async_send_command(flap=FLAPS[SwingMode(swing_mode)])

    async def _async_power_on(self, **changes: Any) -> None:
        async with self._regime_change():
            if not self._room_auto_enabled and not self._pid_decides_power:
                changes = {"is_on": True, **changes}
            if changes:
                await self.async_send_command(**changes)
            if self._waiting == FAN_AUTO:
                await self.async_set_room_auto(enabled=True)
            elif self._pid_picked:
                self._start_pid()
            self._held = None

    async def _async_power_off(self) -> None:
        async with self._regime_change():
            if self._pid.is_active(self.device_view.id):
                self._held = "local_pid"
                self._pid.stop(self.device_view.id)
            elif self._room_auto_enabled:
                # It would turn the breezer back on.
                await self.async_set_room_auto(enabled=False)
                self._held = "auto"
            await self.async_send_command(is_on=False)

    async def _async_leave_auto(self) -> None:
        # Before a manual change, or the auto mode overrides it.
        if self._room_auto_enabled:
            await self.async_set_room_auto(enabled=False)

    async def _async_run_at(self, speed: int | None) -> None:
        """Take the breezer from PID and the auto mode and run it at the speed."""
        changes: dict[str, Any] = {}
        if self._driven:
            # They may have stopped the fan, or a command to stop it is on its way.
            changes["is_on"] = True
        if speed is not None:
            changes["speed"] = speed
        with self._without_pid():
            await self._async_leave_auto()
            if changes:
                await self.async_send_command(**changes)

    async def _async_enter_preset(self, name: str) -> None:
        preset = self._presets.preset(name)
        if TYPE_CHECKING:  # HA checks the name against preset_modes
            assert preset is not None
        baseline = self._baseline()
        if isinstance(preset, ManualPreset):
            await self._async_run_at(preset.speed)
        else:
            await self._async_pick_pid((preset.min_speed, preset.max_speed))
        self._presets.activate(name, baseline)

    async def _async_leave_preset(self) -> None:
        baseline = self._baseline()
        if isinstance(baseline, PidBaseline):
            await self._async_pick_pid(None)
        else:
            await self._async_run_at(baseline.speed)
        self._release_preset()

    def _baseline(self) -> Baseline:
        """Return the regime that leaving a preset returns to."""
        if self.preset_mode != PRESET_NONE and (saved := self._presets.saved):
            return saved
        if self.fan_mode == FAN_LOCAL_PID:
            return PidBaseline()
        return SpeedBaseline(self._speed)

    async def _async_pick_pid(self, preset_limits: tuple[int, int] | None) -> None:
        # Picking PID does not turn on a breezer that is off: a scene that says "off"
        # picks PID too.
        waits = not self._turned_on
        await self._async_leave_auto()
        self._pid.set_preset_limits(self.device_view.id, preset_limits)
        if waits:
            self._held = "local_pid"
        else:
            self._start_pid()

    @callback
    def _start_pid(self) -> None:
        self._held = None
        if not self._room_auto_enabled and not self._removed:
            self._pid.start(self.device_view.id)

    @contextmanager
    def _without_pid(self) -> Iterator[None]:
        """Take the breezer from local PID; PID stays picked if the change fails."""
        breezer_id = self.device_view.id
        was_active = self._pid.is_active(breezer_id)
        self._pid.stop(breezer_id)
        try:
            yield
        except BaseException:
            if was_active and not self._room_auto_enabled and not self._removed:
                self._pid.start(breezer_id)
            raise
        self._held = None

    @asynccontextmanager
    async def _regime_change(self) -> AsyncIterator[None]:
        """Change the regime alone; its passing states are not shown."""
        async with self._regime_lock:
            try:
                yield
            finally:
                # The change may have set a wait or a preset under the auto mode.
                self._yield_to_room_auto()
                if not self._removed:
                    self.async_write_ha_state()

    @callback
    def _handle_foreign_command(self, confirmed: Device) -> None:
        # The Tion app: what it set replaces a manual preset, "on" ends the wait.
        if confirmed.id != self.device_view.id or self._regime_lock.locked():
            return
        breezer = Breezer(confirmed)
        if breezer.is_on:
            self._held = None
        if self._held == FAN_LOCAL_PID or self._pid.is_active(breezer.id):
            return
        if breezer.is_on or (breezer.is_on is None and breezer.speed is not None):
            self._release_preset()

    @callback
    def _handle_coordinator_update(self) -> None:
        # Even during a change: the room's auto mode takes the breezer at once.
        self._yield_to_room_auto()
        if not self._regime_lock.locked():
            super()._handle_coordinator_update()

    @callback
    def _yield_to_room_auto(self) -> None:
        # The room's cloud auto mode drives every breezer of the room; PID yields.
        if self._room_auto_enabled:
            self._pid.stop(self.device_view.id)
            self._held = None
            self._release_preset()

    @callback
    def _handle_pid_update(self) -> None:
        if not self._regime_lock.locked():
            self.async_write_ha_state()

    def _runs(self, preset: Preset) -> bool:
        if isinstance(preset, PidPreset):
            return self.fan_mode == FAN_LOCAL_PID
        return self.fan_mode == str(preset.speed)

    @callback
    def _release_preset(self) -> None:
        self._presets.deactivate()
        self._pid.set_preset_limits(self.device_view.id, None)

    @callback
    def _restore(self, data: TionClimateExtraData) -> None:
        if self._room_auto_enabled:
            # Turned on meanwhile, it wins over what ran before.
            return
        breezer_id = self.device_view.id
        baseline = data.preset_baseline
        if isinstance(baseline, PidBaseline) and not self._pid.is_configured(
            breezer_id
        ):
            baseline = None
        if (
            data.preset_mode
            and (preset := self._presets.preset(data.preset_mode)) is not None
            and baseline is not None
        ):
            self._presets.activate(data.preset_mode, baseline)
            if isinstance(preset, PidPreset):
                self._pid.set_preset_limits(
                    breezer_id, (preset.min_speed, preset.max_speed)
                )
        self._held = data.held
        if data.pid_active and self._pid.is_configured(breezer_id):
            self._pid.start(breezer_id)
