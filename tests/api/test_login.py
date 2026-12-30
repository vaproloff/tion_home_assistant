"""Tests for the Tion v4 login."""

import hashlib
import logging

import pytest

from custom_components.tion.api.auth import SVC_ACCOUNT, TionLogin, TionTokens
from custom_components.tion.api.device_key import TionDeviceKey
from custom_components.tion.api.exceptions import (
    TionApiError,
    TionLoginError,
    TionLoginReason,
)
from custom_components.tion.api.protobuf import encode_bytes

from .fakes import NOW, TOKEN_RESPONSE, ScriptedTransport  # noqa: TID251
from .payloads import ACCESS_TTL, REFRESH_TTL, error_response, token_response  # noqa: TID251

EMAIL_TOKEN = b"signed-email-token"
LOGIN_TOKEN = b"signed-login-token"


def _sha256(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


async def _login_with_code_sent(transport: ScriptedTransport) -> TionLogin:
    login = TionLogin(transport, TionDeviceKey.generate())
    await login.async_get_confirmation_code("user@example.com", "secret", "captcha")
    return login


async def test_login_chain_sends_linked_verifiers_and_registers_key() -> None:
    """The three login calls carry the PKCE-like verifier chain and the key."""
    transport = ScriptedTransport(
        encode_bytes(1, EMAIL_TOKEN), encode_bytes(2, LOGIN_TOKEN), TOKEN_RESPONSE
    )
    device_key = TionDeviceKey.generate()
    login = TionLogin(transport, device_key)

    await login.async_get_confirmation_code("user@example.com", "secret", "captcha")
    await login.async_check_confirmation_code("6483")
    tokens = await login.async_get_token()

    get_code, check_code, get_token = transport.calls
    assert [call.method for call in transport.calls] == [
        "GetConfirmationCode",
        "CheckConfirmationCode",
        "GetToken",
    ]
    assert {call.service for call in transport.calls} == {SVC_ACCOUNT}
    assert {call.token for call in transport.calls} == {None}

    request = get_code.request
    assert request.get_message(2).get_str(1) == "user@example.com"
    assert request.get_message(3).get_str(1) == "secret"
    assert request.get_str(4) == "captcha"
    assert request.get_int(6) == 5

    request = check_code.request
    email_verifier = request.get_str(3)
    assert _sha256(email_verifier) == get_code.request.get_bytes(5)
    assert request.get_int(1) == 6483
    assert request.get_bytes(2) == EMAIL_TOKEN
    assert request.get_int(5) == 5

    request = get_token.request
    assert _sha256(request.get_str(2)) == check_code.request.get_bytes(4)
    assert request.get_bytes(1) == LOGIN_TOKEN
    proof = request.get_message(3)
    assert proof.get_str(1) == "com.tion.magicair4"
    assert proof.get_str(2) == device_key.key_id()
    assert proof.get_str(3) == device_key.device_proof_public_key().public_key
    assert proof.get_str(4) == "x963"
    assert proof.get_str(5) == "ES256"
    assert proof.get_int(6) == 1
    assert proof.get_str(7) == "linux"
    assert proof.get_str(8) == "software"

    assert tokens == TionTokens(
        access_token="access-2",
        renew_session_token="renew-1",
        access_expires_at=NOW + ACCESS_TTL,
        refresh_expires_at=NOW + REFRESH_TTL,
    )


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        pytest.param(2, TionLoginReason.INVALID_CAPTCHA, id="captcha"),
        pytest.param(3, TionLoginReason.INVALID_AUTH, id="password"),
        pytest.param(4, TionLoginReason.INVALID_AUTH, id="email"),
        pytest.param(5, TionLoginReason.INVALID_AUTH, id="access_denied"),
    ],
)
async def test_get_confirmation_code_rejections(
    code: int, reason: TionLoginReason, caplog: pytest.LogCaptureFixture
) -> None:
    """Known GetConfirmationCode errors become login reasons."""
    caplog.set_level(logging.DEBUG)
    login = TionLogin(
        ScriptedTransport(error_response(code, "nope")), TionDeviceKey.generate()
    )

    with pytest.raises(TionLoginError) as exc_info:
        await login.async_get_confirmation_code("user@example.com", "bad", "captcha")

    assert exc_info.value.reason == reason
    assert "nope" in caplog.text
    assert "user@example.com" not in caplog.text


async def test_unmapped_login_error_is_api_error() -> None:
    """An unexpected server error code is an API error, not a login error."""
    login = TionLogin(
        ScriptedTransport(error_response(1, "nope")), TionDeviceKey.generate()
    )

    with pytest.raises(TionApiError):
        await login.async_get_confirmation_code("user@example.com", "pw", "captcha")


async def test_empty_login_response_is_api_error() -> None:
    """A response with neither result nor error is an API error."""
    login = TionLogin(ScriptedTransport(b""), TionDeviceKey.generate())

    with pytest.raises(TionApiError):
        await login.async_get_confirmation_code("user@example.com", "pw", "captcha")


@pytest.mark.parametrize(
    ("code", "sent"),
    [
        pytest.param(" 6483 ", 6483, id="spaces"),
        pytest.param("TI-0483", 483, id="prefix_and_leading_zero"),
    ],
)
async def test_check_code_accepts_decorated_digits(code: str, sent: int) -> None:
    """Whitespace, a letter prefix or dashes around the digits are tolerated."""
    transport = ScriptedTransport(
        encode_bytes(1, EMAIL_TOKEN), encode_bytes(2, LOGIN_TOKEN)
    )
    login = await _login_with_code_sent(transport)

    await login.async_check_confirmation_code(code)

    assert transport.calls[1].request.get_int(1) == sent


@pytest.mark.parametrize(
    "code",
    [
        pytest.param("", id="empty"),
        pytest.param("abcd", id="letters"),
        pytest.param("99999999999", id="over_uint32"),
    ],
)
async def test_check_code_rejects_non_numeric_without_calling(code: str) -> None:
    """A code that cannot be a uint32 fails locally as invalid_code."""
    transport = ScriptedTransport(encode_bytes(1, EMAIL_TOKEN))
    login = await _login_with_code_sent(transport)

    with pytest.raises(TionLoginError) as exc_info:
        await login.async_check_confirmation_code(code)

    assert exc_info.value.reason == TionLoginReason.INVALID_CODE
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        pytest.param(2, TionLoginReason.INVALID_CODE, id="wrong_code"),
        pytest.param(3, TionLoginReason.CODE_EXPIRED, id="email_token_expired"),
        pytest.param(6, TionLoginReason.INVALID_AUTH, id="account_not_exists"),
    ],
)
async def test_check_code_rejections(code: int, reason: TionLoginReason) -> None:
    """Known CheckConfirmationCode errors become login reasons."""
    transport = ScriptedTransport(
        encode_bytes(1, EMAIL_TOKEN), error_response(code, "nope", field=3)
    )
    login = await _login_with_code_sent(transport)

    with pytest.raises(TionLoginError) as exc_info:
        await login.async_check_confirmation_code("1111")

    assert exc_info.value.reason == reason


async def test_password_token_means_password_not_set() -> None:
    """A PasswordToken instead of a LoginToken means no permanent password."""
    transport = ScriptedTransport(encode_bytes(1, EMAIL_TOKEN), encode_bytes(1, b"pwd"))
    login = await _login_with_code_sent(transport)

    with pytest.raises(TionLoginError) as exc_info:
        await login.async_check_confirmation_code("1111")

    assert exc_info.value.reason == TionLoginReason.PASSWORD_NOT_SET


async def test_code_retry_reuses_email_verifier() -> None:
    """After a wrong code the same EmailToken and verifier are sent again."""
    transport = ScriptedTransport(
        encode_bytes(1, EMAIL_TOKEN),
        error_response(2, "nope", field=3),
        encode_bytes(2, LOGIN_TOKEN),
    )
    login = await _login_with_code_sent(transport)
    with pytest.raises(TionLoginError):
        await login.async_check_confirmation_code("1111")

    await login.async_check_confirmation_code("2222")

    first, second = transport.calls[1].request, transport.calls[2].request
    assert first.get_str(3) == second.get_str(3)
    assert second.get_bytes(2) == EMAIL_TOKEN


async def test_get_token_login_token_expired_needs_new_login() -> None:
    """An expired LoginToken is reported so the flow can restart the login."""
    transport = ScriptedTransport(
        encode_bytes(1, EMAIL_TOKEN),
        encode_bytes(2, LOGIN_TOKEN),
        error_response(2, "nope"),
    )
    login = await _login_with_code_sent(transport)
    await login.async_check_confirmation_code("1111")

    with pytest.raises(TionLoginError) as exc_info:
        await login.async_get_token()

    assert exc_info.value.reason == TionLoginReason.CODE_EXPIRED


@pytest.mark.parametrize(
    ("response", "error"),
    [
        pytest.param(error_response(5, "nope"), TionApiError, id="get_token_error"),
        pytest.param(
            token_response(
                "access-2", NOW + ACCESS_TTL, refresh_expires_at=NOW + REFRESH_TTL
            ),
            TionApiError,
            id="incomplete_token",
        ),
    ],
)
async def test_get_token_failures(response: bytes, error: type[Exception]) -> None:
    """GetToken rejections and incomplete tokens never yield a session."""
    transport = ScriptedTransport(
        encode_bytes(1, EMAIL_TOKEN), encode_bytes(2, LOGIN_TOKEN), response
    )
    login = await _login_with_code_sent(transport)
    await login.async_check_confirmation_code("1111")

    with pytest.raises(error):
        await login.async_get_token()


async def test_steps_out_of_order_raise() -> None:
    """Checking a code before requesting one is a programming error."""
    login = TionLogin(ScriptedTransport(), TionDeviceKey.generate())

    with pytest.raises(RuntimeError):
        await login.async_check_confirmation_code("1111")
    with pytest.raises(RuntimeError):
        await login.async_get_token()
