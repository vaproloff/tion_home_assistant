"""Tests for the Tion v4 account session."""

import asyncio
import base64
import logging
import traceback

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from custom_components.tion.api.auth import (
    RENEW_RETRY_INTERVAL,
    RENEW_STALE_AFTER,
    TionAuth,
    TionTokens,
)
from custom_components.tion.api.device_key import TionDeviceKey, sha256_b64url
from custom_components.tion.api.exceptions import (
    TionApiError,
    TionAuthError,
    TionAuthStaleError,
    TionConnectionError,
)

from .fakes import NOW, TOKEN_RESPONSE, ScriptedTransport  # noqa: TID251
from .payloads import ACCESS_TTL, REFRESH_TTL, error_response, token_response  # noqa: TID251


def _tokens(access_expires_in: float = ACCESS_TTL) -> TionTokens:
    return TionTokens(
        access_token="access-1",
        renew_session_token="renew-1",
        access_expires_at=NOW + access_expires_in,
        refresh_expires_at=NOW + REFRESH_TTL,
    )


async def test_ensure_valid_keeps_fresh_token() -> None:
    """A token far from expiry is returned without a call."""
    transport = ScriptedTransport()
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    assert await auth.async_ensure_valid() == "access-1"
    assert transport.calls == []


async def test_ensure_valid_renews_near_expiry_with_signed_proof() -> None:
    """Under the threshold RenewAccess is sent with Bearer and an ES256 proof."""
    transport = ScriptedTransport(token_response("access-2", NOW + ACCESS_TTL))
    device_key = TionDeviceKey.generate()
    auth = TionAuth(transport, device_key, _tokens(access_expires_in=30))
    seen: list[TionTokens] = []
    auth.add_update_listener(seen.append)

    assert await auth.async_ensure_valid() == "access-2"

    (call,) = transport.calls
    assert call.method == "RenewAccess"
    assert call.token == "access-1"
    request = call.request
    assert request.get_str(1) == "renew-1"
    assert request.get_str(2) == "com.tion.magicair4"
    assert request.get_str(3) == device_key.key_id()
    assert request.get_int(4) == int(NOW)
    nonce = request.get_str(5)
    assert len(nonce) == 32
    assert request.get_str(7) == sha256_b64url("access-1")
    assert request.get_str(9) == "der"
    assert request.get_str(10) == "ES256"
    payload = (
        "ma4-renew-access-v1\nappId=com.tion.magicair4\n"
        f"keyId={device_key.key_id()}\n"
        f"renewSessionTokenHash={sha256_b64url('renew-1')}\n"
        f"accessTokenHash={sha256_b64url('access-1')}\n"
        f"ts={int(NOW)}\nnonce={nonce}"
    ).encode()
    signature = request.get_str(8)
    der = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    public_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), device_key.public_x963()
    )
    public_key.verify(der, payload, ec.ECDSA(hashes.SHA256()))
    # The renewal omitted the renew token and window: the old ones are kept.
    assert auth.tokens == TionTokens(
        access_token="access-2",
        renew_session_token="renew-1",
        access_expires_at=NOW + ACCESS_TTL,
        refresh_expires_at=NOW + REFRESH_TTL,
    )
    assert seen == [auth.tokens]


async def test_ensure_valid_uses_server_clock() -> None:
    """Expiry and the proof timestamp follow the server clock, not the local one."""
    transport = ScriptedTransport(TOKEN_RESPONSE)
    transport.now = NOW + ACCESS_TTL - 10
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    await auth.async_ensure_valid()

    assert transport.calls[0].request.get_int(4) == int(NOW + ACCESS_TTL - 10)


async def test_concurrent_ensure_valid_renews_once() -> None:
    """Parallel callers near expiry share a single RenewAccess."""
    transport = ScriptedTransport(TOKEN_RESPONSE)
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens(access_expires_in=5))

    results = await asyncio.gather(auth.async_ensure_valid(), auth.async_ensure_valid())

    assert results == ["access-2", "access-2"]
    assert len(transport.calls) == 1


async def test_expired_refresh_window_still_asks_server() -> None:
    """The stored window is advisory: the server decides whether to renew."""
    transport = ScriptedTransport(TOKEN_RESPONSE)
    transport.now = NOW + REFRESH_TTL
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens(access_expires_in=0))

    assert await auth.async_ensure_valid() == "access-2"
    assert [call.method for call in transport.calls] == ["RenewAccess"]


async def test_terminal_renew_error_is_remembered_until_interval() -> None:
    """After a terminal code the server is not asked again for RENEW_RETRY_INTERVAL."""
    transport = ScriptedTransport(error_response(1, "nope"), TOKEN_RESPONSE)
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens(access_expires_in=0))

    with pytest.raises(TionAuthError) as first:
        await auth.async_ensure_valid()
    with pytest.raises(TionAuthError) as second:
        await auth.async_renew_access()
    assert auth.renew_error is first.value
    assert second.value is first.value
    assert not isinstance(auth.renew_error, TionAuthStaleError)
    assert len(transport.calls) == 1

    transport.now = NOW + RENEW_RETRY_INTERVAL
    tokens = await auth.async_renew_access()

    assert tokens.access_token == "access-2"
    assert auth.renew_error is None
    assert len(transport.calls) == 2


async def test_remembered_refusal_keeps_its_traceback_short() -> None:
    """Raising the remembered refusal again does not pile up traceback frames."""
    transport = ScriptedTransport(error_response(1, "nope"))
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens(access_expires_in=0))
    depths: list[int] = []

    for _ in range(3):
        with pytest.raises(TionAuthError) as err:
            await auth.async_ensure_valid()
        depths.append(len(traceback.extract_tb(err.value.__traceback__)))

    assert auth.renew_error is err.value
    assert len(transport.calls) == 1
    assert depths[2] == depths[1]


async def test_renew_transport_auth_error_is_connection_error() -> None:
    """A 401 on the RenewAccess call itself is a server fault, not a dead session."""
    transport = ScriptedTransport(TionAuthError("RenewAccess: HTTP 401"))
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionConnectionError, match="rejected by transport"):
        await auth.async_renew_access()

    assert auth.renew_error is None
    assert auth.tokens == _tokens()


async def test_renew_error_starts_empty_and_survives_connection_errors() -> None:
    """Only a terminal server answer is remembered; a network error is not."""
    transport = ScriptedTransport(TionConnectionError("down"))
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    assert auth.renew_error is None
    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert auth.renew_error is None


@pytest.mark.parametrize(
    ("code", "error", "log"),
    [
        pytest.param(
            1, TionAuthError, "RenewAccess rejected (1): nope", id="invalid_session"
        ),
        pytest.param(
            3, TionAuthError, "RenewAccess rejected (3): nope", id="replay_detected"
        ),
        pytest.param(
            4, TionAuthError, "RenewAccess rejected (4): nope", id="renew_token_error"
        ),
        pytest.param(0, TionApiError, "RenewAccess failed (0): nope", id="unknown"),
    ],
)
async def test_renew_rejections(
    code: int, error: type[Exception], log: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Terminal renew errors demand a new login; others are API errors."""
    caplog.set_level(logging.DEBUG)
    transport = ScriptedTransport(error_response(code, "nope"))
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(error):
        await auth.async_renew_access()

    assert auth.tokens == _tokens()
    assert len(transport.calls) == 1
    assert log in caplog.messages


async def test_invalid_device_proof_retried_once_with_resynced_clock() -> None:
    """InvalidDeviceProof is retried once with a fresh ts and nonce."""
    transport = ScriptedTransport()

    def resync_then_reject() -> bytes:
        transport.now = NOW + 120
        return error_response(2, "nope")

    transport.responses = [resync_then_reject, TOKEN_RESPONSE]
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    tokens = await auth.async_renew_access()

    assert tokens.access_token == "access-2"
    first, second = (call.request for call in transport.calls)
    assert first.get_int(4) == int(NOW)
    assert second.get_int(4) == int(NOW + 120)
    assert first.get_str(5) != second.get_str(5)


async def test_repeated_invalid_device_proof_is_terminal() -> None:
    """A second InvalidDeviceProof gives up with an auth error."""
    transport = ScriptedTransport(error_response(2, "nope"), error_response(2, "nope"))
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionAuthError):
        await auth.async_renew_access()

    assert len(transport.calls) == 2


async def test_renew_connection_error_keeps_tokens() -> None:
    """A network failure propagates and leaves the session untouched."""
    transport = ScriptedTransport(TionConnectionError("down"))
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()

    assert auth.tokens == _tokens()


async def test_listener_unsubscribe() -> None:
    """A removed listener is no longer called."""
    auth = TionAuth(
        ScriptedTransport(TOKEN_RESPONSE), TionDeviceKey.generate(), _tokens()
    )
    seen: list[TionTokens] = []
    unsubscribe = auth.add_update_listener(seen.append)

    unsubscribe()
    await auth.async_renew_access()

    assert seen == []


async def test_renew_failed_precondition_is_terminal() -> None:
    """A gRPC FAILED_PRECONDITION on RenewAccess means the device proof is dead."""
    transport = ScriptedTransport(
        TionApiError("RenewAccess: grpc-status 9 FAILED_PRECONDITION", grpc_status=9)
    )
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionAuthError, match="device proof rejected") as first:
        await auth.async_renew_access()
    with pytest.raises(TionAuthError) as second:
        await auth.async_renew_access()

    assert auth.renew_error is first.value
    assert second.value is first.value
    assert not isinstance(auth.renew_error, TionAuthStaleError)
    assert len(transport.calls) == 1


async def test_other_api_errors_on_renew_start_a_streak_only() -> None:
    """Any other API error is retried and merely starts the failure streak."""
    transport = ScriptedTransport(
        TionApiError("RenewAccess: grpc-status 2 UNKNOWN", grpc_status=2),
        TionApiError("RenewAccess: grpc-status 2 UNKNOWN", grpc_status=2),
    )
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionApiError):
        await auth.async_renew_access()
    assert auth.renew_error is None

    transport.now = NOW + RENEW_STALE_AFTER
    with pytest.raises(TionApiError):
        await auth.async_renew_access()

    assert isinstance(auth.renew_error, TionAuthStaleError)
    assert len(transport.calls) == 2


async def test_renew_failure_streak_becomes_auth_error_after_stale_interval() -> None:
    """An hour of failed renewals flags the session without blocking retries."""
    transport = ScriptedTransport(
        TionConnectionError("down"),
        TionConnectionError("down"),
        TionConnectionError("down"),
        TOKEN_RESPONSE,
        TionConnectionError("down"),
    )
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert auth.renew_error is None

    transport.now = NOW + RENEW_STALE_AFTER - 1
    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert auth.renew_error is None

    transport.now = NOW + RENEW_STALE_AFTER
    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert isinstance(auth.renew_error, TionAuthStaleError)
    assert str(auth.renew_error) == (
        "RenewAccess has been failing since 2026-09-21T14:13:20+00:00: down"
    )

    tokens = await auth.async_renew_access()

    assert tokens.access_token == "access-2"
    assert auth.renew_error is None

    # The success ended the streak, so this failure starts a new one.
    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert auth.renew_error is None
    assert len(transport.calls) == 5


async def test_renew_success_clears_streak_before_listeners() -> None:
    """Listeners of a successful renewal already see renew_error cleared."""
    transport = ScriptedTransport(
        TionConnectionError("down"), TionConnectionError("down"), TOKEN_RESPONSE
    )
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())
    seen: list[TionAuthError | None] = []
    auth.add_update_listener(lambda _tokens: seen.append(auth.renew_error))

    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    transport.now = NOW + RENEW_STALE_AFTER
    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert auth.renew_error is not None

    await auth.async_renew_access()

    assert seen == [None]


async def test_terminal_error_outranks_the_streak() -> None:
    """A remembered terminal refusal is what renew_error reports."""
    transport = ScriptedTransport(
        TionConnectionError("down"),
        TionConnectionError("down"),
        error_response(1, "nope"),
    )
    auth = TionAuth(transport, TionDeviceKey.generate(), _tokens())

    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    transport.now = NOW + RENEW_STALE_AFTER
    with pytest.raises(TionConnectionError):
        await auth.async_renew_access()
    assert isinstance(auth.renew_error, TionAuthStaleError)
    assert "failing since" in str(auth.renew_error)

    with pytest.raises(TionAuthError) as err:
        await auth.async_renew_access()

    assert auth.renew_error is err.value
    assert "rejected (1)" in str(auth.renew_error)
    assert not isinstance(auth.renew_error, TionAuthStaleError)


def test_tokens_dict_roundtrip() -> None:
    """Tokens survive a trip through their config entry dict."""
    tokens = _tokens()

    assert tokens.as_dict() == {
        "access_token": "access-1",
        "renew_session_token": "renew-1",
        "access_expires_at": NOW + ACCESS_TTL,
        "refresh_expires_at": NOW + REFRESH_TTL,
    }
    assert TionTokens.from_dict(tokens.as_dict()) == tokens


def test_tokens_repr_hides_secrets() -> None:
    """The repr() of tokens does not expose the secret strings."""
    tokens = TionTokens(
        access_token="secret-access",
        renew_session_token="secret-renew",
        access_expires_at=1.0,
        refresh_expires_at=2.0,
    )

    token_repr = repr(tokens)
    assert "secret-access" not in token_repr
    assert "secret-renew" not in token_repr
    assert "access_expires_at" in token_repr
