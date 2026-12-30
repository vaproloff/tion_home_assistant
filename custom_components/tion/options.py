"""The entry's options: local PID and speed presets per breezer."""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from .const import CONF_CO2_SENSOR_ENTITY_ID, CONF_PID_BREEZERS, CONF_PID_ENABLED


class PidOptions(TypedDict, total=False):
    """Local PID settings of one breezer."""

    pid_enabled: bool
    co2_sensor_entity_id: str | None
    pid_interval: int
    pid_base_output: float
    pid_kp: float
    pid_ki: float
    pid_kd: float
    pid_min_speed: int
    pid_max_speed: int
    pid_target_co2: int


class ManualPresetOptions(TypedDict):
    """A preset that runs the breezer at a fixed speed."""

    type: Literal["manual"]
    speed: int


class PidPresetOptions(TypedDict):
    """A preset that runs local PID within its own speed limits."""

    type: Literal["local_pid"]
    min_speed: int
    max_speed: int


def breezer_pid(options: Mapping[str, Any], breezer_id: str) -> PidOptions:
    """Return the breezer's local PID settings, empty when it has none."""
    pid: PidOptions = options.get(CONF_PID_BREEZERS, {}).get(breezer_id, {})
    return pid


def with_entry(
    options: Mapping[str, Any],
    section: str,
    key: str,
    value: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return a copy of the options with options[section][key] set to value.

    An empty or None value removes the key, and a section left empty goes too.
    """
    entries = dict(options.get(section, {}))
    if value:
        entries[key] = value
    else:
        entries.pop(key, None)
    result = dict(options)
    if entries:
        result[section] = entries
    else:
        result.pop(section, None)
    return result


def with_sensor_renamed(
    options: Mapping[str, Any], old: str, new: str
) -> dict[str, Any] | None:
    """Return a copy of the options with the CO2 sensor old renamed new.

    Every breezer's PID settings follow, on or off; None when none use old.
    """
    breezers = options.get(CONF_PID_BREEZERS, {})
    renamed = {
        breezer_id: {**pid, CONF_CO2_SENSOR_ENTITY_ID: new}
        for breezer_id, pid in breezers.items()
        if pid.get(CONF_CO2_SENSOR_ENTITY_ID) == old
    }
    if not renamed:
        return None
    return {**options, CONF_PID_BREEZERS: {**breezers, **renamed}}


def is_pid_set_up(pid: PidOptions) -> bool:
    """Return whether the settings turn local PID on with a sensor chosen."""
    return bool(pid.get(CONF_PID_ENABLED) and pid.get(CONF_CO2_SENSOR_ENTITY_ID))
