"""Tests for the Tion cloud objects bound to Home Assistant."""

import asyncio
from collections.abc import Coroutine
from typing import Any
from unittest.mock import patch

from custom_components.tion import session
from custom_components.tion.api.auth import TionAuth, TionTokens
from custom_components.tion.api.device_key import TionDeviceKey
from custom_components.tion.api.nats import TaskFactory
from custom_components.tion.api.transport import TionTransport, create_ssl_context
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

TOKENS = TionTokens(
    access_token="access",
    renew_session_token="renew",
    access_expires_at=1_000.0,
    refresh_expires_at=2_000.0,
)


async def test_create_transport_uses_shared_session(hass: HomeAssistant) -> None:
    """The transport rides on HA's client and builds its SSL context off-loop."""
    with patch.object(
        hass, "async_add_executor_job", wraps=hass.async_add_executor_job
    ) as executor_job:
        transport = await session.async_create_transport(hass)

    assert isinstance(transport, TionTransport)
    assert transport.session is async_get_clientsession(hass)
    assert transport.ssl_context is create_ssl_context()
    executor_job.assert_called_once_with(create_ssl_context)


async def test_create_auth_binds_key_and_tokens(hass: HomeAssistant) -> None:
    """The session helper builds a TionAuth for the given key and tokens."""
    key = TionDeviceKey.generate()

    auth = await session.async_create_auth(hass, key, TOKENS)

    assert isinstance(auth, TionAuth)
    assert auth.device_key is key
    assert auth.tokens == TOKENS


class RecordingCloud:
    """Records how the session helper builds the cloud."""

    def __init__(
        self, transport: TionTransport, auth: TionAuth, *, create_task: TaskFactory
    ) -> None:
        """Keep the arguments."""
        self.transport = transport
        self.auth = auth
        self.create_task = create_task


async def test_create_cloud_binds_session_and_task_factory(
    hass: HomeAssistant,
) -> None:
    """The cloud gets the logged-in session, HA's client and the task factory."""
    key = TionDeviceKey.generate()

    def create_task(coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        raise AssertionError("not started here")

    with patch("custom_components.tion.session.TionCloud", RecordingCloud):
        auth, cloud = await session.async_create_cloud(hass, key, TOKENS, create_task)

    assert isinstance(cloud, RecordingCloud)
    assert (auth.device_key, auth.tokens) == (key, TOKENS)
    assert cloud.auth is auth
    assert cloud.transport.session is async_get_clientsession(hass)
    assert cloud.create_task is create_task
