"""Constants and helpers of the Home Assistant layer tests."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import re
from typing import Any
from unittest.mock import AsyncMock, patch

from pytest_homeassistant.common import MockConfigEntry

from custom_components.tion.api import TionDeviceKey, TionTokens
from custom_components.tion.config_flow import CONF_DEVICE_KEY_ID
from custom_components.tion.const import (
    CONF_CO2_SENSOR_ENTITY_ID,
    CONF_DEVICE_KEY,
    CONF_PID_BASE_OUTPUT,
    CONF_PID_BREEZERS,
    CONF_PID_ENABLED,
    CONF_PID_INTERVAL,
    CONF_PID_KD,
    CONF_PID_KI,
    CONF_PID_KP,
    DOMAIN,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_EMAIL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .fake_cloud import BREEZER_4S, FakeAuth, FakeTionCloud  # noqa: TID251

EMAIL = "user@example.com"
UNIQUE_ID = hashlib.sha256(EMAIL.encode()).hexdigest()
DEVICE_KEY = TionDeviceKey.generate()
TOKENS = TionTokens(
    access_token="access",
    renew_session_token="renew",
    access_expires_at=4_000_000_000.0,
    refresh_expires_at=4_100_000_000.0,
)
ENTRY_DATA = {
    CONF_EMAIL: EMAIL,
    CONF_DEVICE_KEY: DEVICE_KEY.to_pem(),
    CONF_DEVICE_KEY_ID: DEVICE_KEY.key_id(),
    **TOKENS.as_dict(),
}


PID_SENSOR = "sensor.room_co2"


def pid_options(breezer_id: str = BREEZER_4S, **overrides: Any) -> dict[str, Any]:
    """Return options that set up local PID on one breezer.

    No integral and no derivative, so a CO2 level maps to an exact speed: with
    the default target 800, 860 ppm gives speed 3 and 1200 ppm speed 6 on a 4S.
    """
    return {
        CONF_PID_BREEZERS: {
            breezer_id: {
                CONF_PID_ENABLED: True,
                CONF_CO2_SENSOR_ENTITY_ID: PID_SENSOR,
                CONF_PID_INTERVAL: 30,
                CONF_PID_BASE_OUTPUT: 20.0,
                CONF_PID_KP: 0.5,
                CONF_PID_KI: 0.0,
                CONF_PID_KD: 0.0,
                **overrides,
            }
        }
    }


class FakeLogin:
    """The login steps of TionLogin the config flow takes.

    A step is recorded in `calls` with its arguments when called, then raises
    the error `errors` holds under its name. Given a `hold`, the next request
    for the e-mail code waits until the event is set; `held` is set once it
    waits.
    """

    def __init__(self, device_key: TionDeviceKey) -> None:
        """Start a login with the flow's device key."""
        self.device_key = device_key
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.errors: dict[str, Exception] = {}
        self.hold: asyncio.Event | None = None
        self.held = asyncio.Event()

    async def async_get_confirmation_code(
        self, email: str, password: str, captcha_token: str
    ) -> None:
        """Request the code by e-mail."""
        self.calls.append(
            ("async_get_confirmation_code", (email, password, captcha_token))
        )
        if (hold := self.hold) is not None:
            self.hold = None
            self.held.set()
            await hold.wait()
        self._raise_error("async_get_confirmation_code")

    async def async_check_confirmation_code(self, code: str) -> None:
        """Check the code from the e-mail."""
        self.calls.append(("async_check_confirmation_code", (code,)))
        self._raise_error("async_check_confirmation_code")

    async def async_get_token(self) -> TionTokens:
        """Return the tokens of the account."""
        self.calls.append(("async_get_token", ()))
        self._raise_error("async_get_token")
        return TOKENS

    def _raise_error(self, step: str) -> None:
        if (error := self.errors.get(step)) is not None:
            raise error


# HA words its reports by what is deprecated and by where it notices the use.
DEPRECATION_REPORT = re.compile(
    r"The deprecated .+ was .+ from tion\."
    r"|custom_components\.tion\S* provides the deprecated "
    r"|Detected that custom integration 'tion'"
)


@contextmanager
def patch_cloud(cloud: FakeTionCloud, auth: FakeAuth) -> Iterator[None]:
    """Give the integration the fake cloud at every setup while active."""
    with patch(
        "custom_components.tion.async_create_cloud",
        AsyncMock(return_value=(auth, cloud)),
    ):
        yield


async def setup_entry(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    cloud: FakeTionCloud,
    auth: FakeAuth,
    *,
    expected_state: ConfigEntryState = ConfigEntryState.LOADED,
) -> None:
    """Set up the config entry on the fake cloud and check the state it ends in."""
    with patch_cloud(cloud, auth):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is expected_state, entry.state


def entity_id(hass: HomeAssistant, platform: Platform, unique_id: str) -> str:
    """Return the entity id of an entity of the integration by its unique id."""
    entity = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity is not None, unique_id
    return entity


def entity_state(hass: HomeAssistant, platform: Platform, unique_id: str) -> str:
    """Return the state of an entity of the integration by its unique id."""
    return hass.states.get(entity_id(hass, platform, unique_id)).state


def reauth_flows(hass: HomeAssistant) -> list[str]:
    """Return the ids of the reauthentication flows in progress."""
    return [
        flow["flow_id"]
        for flow in hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, match_context={"source": SOURCE_REAUTH}
        )
    ]


def reauth_steps(hass: HomeAssistant) -> list[str]:
    """Return the steps the reauthentication flows wait at."""
    return [
        flow["step_id"]
        for flow in hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, match_context={"source": SOURCE_REAUTH}
        )
    ]


def reauth_started(hass: HomeAssistant) -> bool:
    """Return whether a reauthentication flow is in progress."""
    return bool(reauth_flows(hass))
