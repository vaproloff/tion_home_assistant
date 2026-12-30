"""Tion MagicAir v4 cloud client, independent of Home Assistant."""

from .auth import RENEW_STALE_AFTER, TionAuth, TionLogin, TionTokens
from .cloud import TionCloud
from .device_key import TionDeviceKey
from .exceptions import (
    TionApiError,
    TionAuthError,
    TionAuthStaleError,
    TionCommandError,
    TionConnectionError,
    TionDeviceNotFoundError,
    TionDeviceTimeoutError,
    TionError,
    TionLoginError,
    TionLoginReason,
    TionRoomAutoUnavailableError,
    TionSpeedLimitsError,
    TionSpeedOutOfRangeError,
)
from .model import AutoControl, Device, Location, Room, TionAccount
from .nats import TaskFactory
from .transport import TionTransport, create_ssl_context
from .views import Breezer, DeviceCommand, Flap, Station, view

__all__ = [
    "RENEW_STALE_AFTER",
    "AutoControl",
    "Breezer",
    "Device",
    "DeviceCommand",
    "Flap",
    "Location",
    "Room",
    "Station",
    "TaskFactory",
    "TionAccount",
    "TionApiError",
    "TionAuth",
    "TionAuthError",
    "TionAuthStaleError",
    "TionCloud",
    "TionCommandError",
    "TionConnectionError",
    "TionDeviceKey",
    "TionDeviceNotFoundError",
    "TionDeviceTimeoutError",
    "TionError",
    "TionLogin",
    "TionLoginError",
    "TionLoginReason",
    "TionRoomAutoUnavailableError",
    "TionSpeedLimitsError",
    "TionSpeedOutOfRangeError",
    "TionTokens",
    "TionTransport",
    "create_ssl_context",
    "view",
]
