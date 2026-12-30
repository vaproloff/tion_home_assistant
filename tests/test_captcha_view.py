"""Tests for the captcha page that resumes the config flow."""

import asyncio
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any

from aiohttp import ClientResponse
from aiohttp.test_utils import TestClient
from aiohttp.typedefs import Handler
import pytest
from pytest_homeassistant.common import (
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.tion.captcha_view import (
    CAPTCHA_SITEKEY,
    CAPTCHA_STEP_ID,
    TionCaptchaView,
    async_register_captcha_view,
    captcha_page_url,
    captcha_url,
    parse_captcha_base_url,
)
from custom_components.tion.const import CONF_CAPTCHA_TOKEN, DOMAIN
from homeassistant.config_entries import SOURCE_USER, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.config_entry_oauth2_flow import HEADER_FRONTEND_BASE
from homeassistant.helpers.http import current_request
from homeassistant.setup import async_setup_component

from .common import EMAIL, FakeLogin  # noqa: TID251

FLOW_ID = "0123456789abcdef0123456789abcdef"
OTHER_DOMAIN = "test"


class OtherCaptchaFlow(ConfigFlow):
    """A flow of another integration that also waits at a captcha step."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go to the captcha step."""
        return await self.async_step_captcha()

    async def async_step_captcha(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for a token; a token ends the flow."""
        if user_input is not None:
            return self.async_abort(reason="captcha_solved")
        return self.async_show_form(step_id=CAPTCHA_STEP_ID)


@pytest.fixture
async def flow_id(hass: HomeAssistant, logins: list[FakeLogin]) -> str:
    """Return the id of a Tion login flow waiting at the captcha step."""
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: "secret"}
    )
    return result["flow_id"]


@pytest.fixture
async def client(
    hass_client_no_auth: ClientSessionGenerator, flow_id: str
) -> TestClient:
    """Return a client without credentials; the flow has registered the page."""
    return await hass_client_no_auth()


async def test_get_serves_page_with_sitekey_and_post_url(
    client: TestClient, flow_id: str
) -> None:
    """The page embeds the sitekey and posts back to its own flow URL."""
    response = await client.get(captcha_url(flow_id))

    assert response.status == HTTPStatus.OK
    assert response.content_type == "text/html"
    page = await response.text()
    assert f'const SITEKEY = "{CAPTCHA_SITEKEY}";' in page
    assert f'const POST_URL = "{captcha_url(flow_id)}";' in page
    assert "__SITEKEY__" not in page
    assert "smartcaptcha.cloud.yandex.ru/captcha.js" in page


async def test_page_served_for_localhost_host_header(
    client: TestClient, flow_id: str
) -> None:
    """Through a port forward the page arrives with Host: localhost and is served."""
    response = await client.get(captcha_url(flow_id), headers={"Host": "localhost"})

    assert response.status == HTTPStatus.OK
    assert f'const SITEKEY = "{CAPTCHA_SITEKEY}";' in await response.text()


async def test_post_token_resumes_flow(
    hass: HomeAssistant, client: TestClient, flow_id: str, logins: list[FakeLogin]
) -> None:
    """POSTing the token configures the flow with it."""
    response = await client.post(captcha_url(flow_id), json={"token": "dD0xtoken"})

    assert response.status == HTTPStatus.NO_CONTENT
    assert logins[0].calls == [
        ("async_get_confirmation_code", (EMAIL, "secret", "dD0xtoken"))
    ]
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "code"


async def test_second_post_is_rejected(
    hass: HomeAssistant, client: TestClient, flow_id: str, logins: list[FakeLogin]
) -> None:
    """Once the flow left the captcha step the URL stops accepting tokens."""
    await client.post(captcha_url(flow_id), json={"token": "first"})

    response = await client.post(captcha_url(flow_id), json={"token": "second"})

    assert response.status == HTTPStatus.NOT_FOUND
    assert logins[0].calls == [
        ("async_get_confirmation_code", (EMAIL, "secret", "first"))
    ]
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["step_id"] == "code"


async def _unknown_flow(hass: HomeAssistant, flow_id: str) -> str:
    """Return an id no flow has."""
    return FLOW_ID


async def _tion_flow_past_captcha(hass: HomeAssistant, flow_id: str) -> str:
    """Move the Tion flow on to the code form and return its id."""
    await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CAPTCHA_TOKEN: "dD0xtoken"}
    )
    await hass.config_entries.flow.async_configure(flow_id)
    return flow_id


async def _other_integration_flow(hass: HomeAssistant, flow_id: str) -> str:
    """Start a flow of another integration at its captcha step and return its id."""
    mock_integration(hass, MockModule(OTHER_DOMAIN))
    mock_platform(hass, f"{OTHER_DOMAIN}.config_flow", None)
    with mock_config_flow(OTHER_DOMAIN, OtherCaptchaFlow):
        result = await hass.config_entries.flow.async_init(
            OTHER_DOMAIN, context={"source": SOURCE_USER}
        )
    return result["flow_id"]


@pytest.mark.parametrize(
    "target",
    [
        pytest.param(_unknown_flow, id="unknown_flow"),
        pytest.param(_tion_flow_past_captcha, id="tion_flow_not_at_captcha"),
        pytest.param(_other_integration_flow, id="other_integration_flow"),
    ],
)
@pytest.mark.parametrize("method", ["get", "post"])
async def test_only_tion_flows_at_captcha_step_are_served(
    hass: HomeAssistant,
    client: TestClient,
    flow_id: str,
    target: Callable[[HomeAssistant, str], Awaitable[str]],
    method: str,
) -> None:
    """Any other flow id is a 404 and is never configured."""
    target_id = await target(hass, flow_id)
    flows = hass.config_entries.flow.async_progress()

    response = await client.request(
        method, captcha_url(target_id), json={"token": "dD0xtoken"}
    )

    assert response.status == HTTPStatus.NOT_FOUND
    # A typed body, so a browser shows the error instead of saving an empty file.
    assert response.content_type == "text/plain"
    assert await response.text() == "404: Not Found"
    assert hass.config_entries.flow.async_progress() == flows


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"not json", id="not_json"),
        pytest.param(b'["token"]', id="not_object"),
        pytest.param(b"{}", id="missing_token"),
        pytest.param(b'{"token": ""}', id="empty_token"),
        pytest.param(b'{"token": 5}', id="non_string_token"),
        pytest.param(b'{"token": "' + b"a" * 4097 + b'"}', id="oversized_token"),
    ],
)
async def test_bad_post_body_is_rejected(
    hass: HomeAssistant, client: TestClient, flow_id: str, body: bytes
) -> None:
    """Malformed bodies get 400 and leave the flow waiting."""
    response = await client.post(
        captcha_url(flow_id),
        data=body,
        headers={"Content-Type": "application/json"},
    )

    assert response.status == HTTPStatus.BAD_REQUEST
    assert hass.config_entries.flow.async_get(flow_id)["step_id"] == CAPTCHA_STEP_ID


async def _start_held_post(
    client: TestClient, flow_id: str, login: FakeLogin, token: str
) -> asyncio.Task[ClientResponse]:
    """Start a POST of the token; return it once the login holds its request."""
    post = asyncio.create_task(client.post(captcha_url(flow_id), json={"token": token}))
    held = asyncio.create_task(login.held.wait())
    await asyncio.wait({post, held}, return_when=asyncio.FIRST_COMPLETED)
    held.cancel()
    await asyncio.wait({held})
    assert login.held.is_set()
    return post


async def test_flow_gone_during_configure_is_404(
    hass: HomeAssistant, client: TestClient, flow_id: str, logins: list[FakeLogin]
) -> None:
    """A flow aborted while the token is being used is a 404."""
    hold = logins[0].hold = asyncio.Event()
    post = await _start_held_post(client, flow_id, logins[0], "dD0xtoken")

    hass.config_entries.flow.async_abort(flow_id)
    hold.set()

    assert (await post).status == HTTPStatus.NOT_FOUND


async def test_concurrent_post_is_rejected(
    hass: HomeAssistant, client: TestClient, flow_id: str, logins: list[FakeLogin]
) -> None:
    """A second POST arriving while the first is configuring gets 404."""
    hold = logins[0].hold = asyncio.Event()
    first = await _start_held_post(client, flow_id, logins[0], "first")

    response = await client.post(captcha_url(flow_id), json={"token": "second"})

    assert response.status == HTTPStatus.NOT_FOUND
    assert logins[0].calls == [
        ("async_get_confirmation_code", (EMAIL, "secret", "first"))
    ]
    hold.set()
    assert (await first).status == HTTPStatus.NO_CONTENT
    result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["step_id"] == "code"


def _captcha_routes(hass: HomeAssistant) -> dict[str, Handler]:
    """Return the handlers of the captcha page by HTTP method."""
    return {
        route.method: route.handler
        for route in hass.http.app.router.routes()
        if route.resource is not None
        and route.resource.canonical == TionCaptchaView.url
    }


async def test_register_view_once(hass: HomeAssistant) -> None:
    """Repeated flows register the view only once per run."""
    assert await async_setup_component(hass, "http", {})

    async_register_captcha_view(hass)
    routes = _captcha_routes(hass)
    async_register_captcha_view(hass)

    assert {"GET", "POST"} <= routes.keys()
    assert _captcha_routes(hass) == routes
    assert TionCaptchaView.requires_auth is False


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param(
            {HEADER_FRONTEND_BASE: "http://localhost:8123"},
            f"http://localhost:8123/api/tion/captcha/{FLOW_ID}",
            id="frontend_origin",
        ),
        pytest.param(
            {HEADER_FRONTEND_BASE: "https://ha.example.org/"},
            f"https://ha.example.org/api/tion/captcha/{FLOW_ID}",
            id="trailing_slash",
        ),
        pytest.param({}, f"/api/tion/captcha/{FLOW_ID}", id="no_header"),
    ],
)
def test_captcha_page_url_uses_frontend_origin(
    headers: dict[str, str], expected: str
) -> None:
    """The frontend opens only absolute external-step URLs, so use its origin."""
    token = current_request.set(SimpleNamespace(headers=headers))
    try:
        assert captcha_page_url(FLOW_ID) == expected
    finally:
        current_request.reset(token)


def test_captcha_page_url_without_request() -> None:
    """Outside an HTTP request the page path is the best available URL."""
    assert captcha_page_url(FLOW_ID) == f"/api/tion/captcha/{FLOW_ID}"


def test_captcha_page_url_with_base_ignores_request() -> None:
    """An explicit base replaces the frontend origin."""
    token = current_request.set(
        SimpleNamespace(headers={HEADER_FRONTEND_BASE: "http://192.168.1.10:8123"})
    )
    try:
        assert (
            captcha_page_url(FLOW_ID, "http://localhost")
            == f"http://localhost/api/tion/captcha/{FLOW_ID}"
        )
    finally:
        current_request.reset(token)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(None, None, id="none"),
        pytest.param("", None, id="empty"),
        pytest.param("   ", None, id="blank"),
        pytest.param("http://localhost", "http://localhost", id="plain"),
        pytest.param("http://localhost/", "http://localhost", id="trailing_slash"),
        pytest.param(
            " https://HA.example.org:443 ",
            "https://HA.example.org:443",
            id="port_and_spaces",
        ),
        pytest.param("http://[::1]", "http://[::1]", id="ipv6"),
        pytest.param("HTTP://localhost", "http://localhost", id="upper_scheme"),
    ],
)
def test_parse_captcha_base_url(value: str | None, expected: str | None) -> None:
    """A bare http(s) origin is normalized; nothing means the frontend origin."""
    assert parse_captcha_base_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("localhost", id="no_scheme"),
        pytest.param("ftp://localhost", id="wrong_scheme"),
        pytest.param("http://", id="no_host"),
        pytest.param("http://localhost/api", id="path"),
        pytest.param("http://localhost/?x=1", id="query"),
        pytest.param("http://localhost#top", id="fragment"),
        pytest.param("http://user:pw@localhost", id="userinfo"),
        pytest.param("http://:8123", id="no_host_with_port"),
        pytest.param("http://localhost:", id="empty_port"),
        pytest.param("http://localhost:abc", id="bad_port"),
        pytest.param("http://localhost:99999", id="port_out_of_range"),
        pytest.param("http://local host", id="space_in_host"),
    ],
)
def test_parse_captcha_base_url_rejects(value: str) -> None:
    """Anything but an http(s) origin is refused."""
    with pytest.raises(ValueError):
        parse_captcha_base_url(value)
