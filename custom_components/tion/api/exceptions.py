"""Tion integration errors.

A `TionError` is a failure of the cloud or the sign-in. A request the account cannot
take raises a `ValueError`, as the views and the cloud promise; the `ValueError`
subclasses here say why, so they are no `TionError`s.
"""

from enum import StrEnum


class TionError(Exception):
    """Base Tion client error."""


class TionAuthError(TionError):
    """Tion authentication error."""


class TionAuthStaleError(TionAuthError):
    """Renewals have been failing for an hour: maybe an outage, not a refusal."""


class TionLoginReason(StrEnum):
    """Why a login step was rejected."""

    INVALID_AUTH = "invalid_auth"
    INVALID_CAPTCHA = "invalid_captcha"
    INVALID_CODE = "invalid_code"
    CODE_EXPIRED = "code_expired"
    PASSWORD_NOT_SET = "password_not_set"


class TionLoginError(TionAuthError):
    """A login step was rejected for a known reason."""

    def __init__(self, reason: TionLoginReason, message: str = "") -> None:
        """Keep the reason of the rejection."""
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason


class TionConnectionError(TionError):
    """Tion connection error."""


class TionDeviceTimeoutError(TionConnectionError):
    """A device did not answer a command in time."""


class TionApiError(TionError):
    """Unexpected Tion API error."""

    def __init__(self, message: str, *, grpc_status: int | None = None) -> None:
        """Keep the gRPC status the server answered with, if any."""
        super().__init__(message)
        self.grpc_status = grpc_status


class TionCommandError(TionApiError):
    """A device refused a command."""

    def __init__(self, code: int, message: str) -> None:
        """Keep the device's error code and message."""
        super().__init__(f"Command refused ({code}): {message}")
        self.code = code
        self.message = message


class TionDeviceNotFoundError(ValueError):
    """The device is not in the account."""


class TionRoomAutoUnavailableError(ValueError):
    """The room is not in the account or has no auto mode to change."""


class TionSpeedLimitsError(ValueError):
    """The change would put the auto mode's minimum speed above its maximum."""


class TionSpeedOutOfRangeError(ValueError):
    """The breezer cannot run at this speed."""
