"""Constants of the Tion integration."""

from enum import StrEnum
from typing import Final

DOMAIN = "tion"
DEFAULT_PID_BASE_OUTPUT = 20.0
DEFAULT_PID_KP = 0.5
DEFAULT_PID_KI = 0.001
DEFAULT_PID_KD = 0.0
DEFAULT_PID_INTERVAL = 60
DEFAULT_PID_MIN_SPEED = 1
# Top speed when no breezer is known: a room without breezers, a breezer the
# account no longer has.
FALLBACK_SPEED_MAX = 6
# unique_id keys of a breezer's local PID numbers.
PID_NUMBER_KEYS = ("min_speed_set", "max_speed_set", "external_target_co2")
CONF_CAPTCHA_TOKEN = "captcha_token"
CONF_DEVICE_KEY = "device_key"
CONF_PID_BREEZERS = "pid_breezers"
CONF_PRESETS = "presets"
# Final, so mypy reads them as the literal keys of the options' TypedDicts.
CONF_CO2_SENSOR_ENTITY_ID: Final = "co2_sensor_entity_id"
CONF_PID_ENABLED: Final = "pid_enabled"
CONF_PID_BASE_OUTPUT: Final = "pid_base_output"
CONF_PID_KP: Final = "pid_kp"
CONF_PID_KI: Final = "pid_ki"
CONF_PID_KD: Final = "pid_kd"
CONF_PID_INTERVAL: Final = "pid_interval"
CONF_PID_MIN_SPEED: Final = "pid_min_speed"
CONF_PID_MAX_SPEED: Final = "pid_max_speed"
CONF_PID_TARGET_CO2: Final = "pid_target_co2"
CONF_PRESET_MIN_SPEED: Final = "min_speed"
CONF_PRESET_MAX_SPEED: Final = "max_speed"
CONF_PRESET_TYPE: Final = "type"
CONF_PRESET_SPEED: Final = "speed"

REAUTH_DATA_STALE = "tion_reauth_stale"
REAUTH_STEP_STALE = "reauth_stale"

MODEL_NAMES = {
    "b4s_ble": "Breezer 4S",
    "br3s_rf": "Breezer 3S",
    "o2_rf": "Breezer O2",
    "bs3xx_rf": "MagicAir",
    "bs4xx_rf": "MagicAir",
    "thco2_rf": "Module CO2+",
}


class TionPresetType(StrEnum):
    """Supported preset types."""

    MANUAL = "manual"
    LOCAL_PID = "local_pid"
