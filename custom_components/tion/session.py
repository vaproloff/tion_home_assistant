"""Tion v4 cloud objects bound to Home Assistant's shared HTTP client."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    TaskFactory,
    TionAuth,
    TionCloud,
    TionDeviceKey,
    TionLogin,
    TionTokens,
    TionTransport,
    create_ssl_context,
)


async def async_create_transport(hass: HomeAssistant) -> TionTransport:
    """Create a transport on Home Assistant's shared HTTP client."""
    ssl_context = await hass.async_add_executor_job(create_ssl_context)
    return TionTransport(async_get_clientsession(hass), ssl_context)


async def async_create_login(
    hass: HomeAssistant, device_key: TionDeviceKey
) -> TionLogin:
    """Create a login on Home Assistant's shared HTTP client."""
    return TionLogin(await async_create_transport(hass), device_key)


async def async_create_cloud(
    hass: HomeAssistant,
    device_key: TionDeviceKey,
    tokens: TionTokens,
    create_task: TaskFactory,
) -> tuple[TionAuth, TionCloud]:
    """Create a logged-in session and its cloud on one transport."""
    transport = await async_create_transport(hass)
    auth = TionAuth(transport, device_key, tokens)
    return auth, TionCloud(transport, auth, create_task=create_task)
