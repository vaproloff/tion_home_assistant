"""Tests for TionCloud on fake gRPC, session and NATS."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
import logging
from typing import Any
from uuid import UUID

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer
import pytest

from custom_components.tion.api import cloud as cloud_module
from custom_components.tion.api.auth import (
    RENEW_RETRY_INTERVAL,
    RENEW_STALE_AFTER,
    TionAuth,
)
from custom_components.tion.api.cloud import TionCloud
from custom_components.tion.api.datapoints import DPKind, DPValue, encode_update_request
from custom_components.tion.api.exceptions import (
    TionApiError,
    TionAuthError,
    TionAuthStaleError,
    TionCommandError,
    TionConnectionError,
    TionDeviceNotFoundError,
    TionDeviceTimeoutError,
    TionRoomAutoUnavailableError,
    TionSpeedLimitsError,
)
from custom_components.tion.api.model import AutoControl, Device
from custom_components.tion.api.nats import NatsConnection, TaskFactory
from custom_components.tion.api.protobuf import ProtoMessage, encode_varint
from custom_components.tion.api.structure import encode_set_auto_control
from custom_components.tion.api.views import Breezer, DeviceCommand, Station, view

from .fakes import (  # noqa: TID251
    BREEZER,
    DEVICE_KEY,
    MISSING_PROFILE,
    PROFILES,
    SECOND_LOCATION_ID,
    SECOND_ROOM_ID,
    SERVER_TIME,
    SID,
    STATION,
    TOKENS,
    FakeBroker,
    FakeNats,
    FakeTransport,
    TaskRecorder,
    catalog_renaming,
    cloud_structure,
)
from .payloads import (  # noqa: TID251
    ACCESS_TTL,
    LOCATION_ID,
    PROFILE_4S,
    PROFILE_BS310,
    ROOM_ID,
    auto_control,
    auto_control_changed,
    device,
    error_response,
    location,
    room,
    state_report,
    structure_response,
    token_response,
    update_response,
)


class Harness:
    """A TionCloud on a real session and fakes; records sleeps and notifications."""

    def __init__(
        self,
        transport: FakeTransport,
        auth: TionAuth,
        create_task: TaskFactory | None,
    ) -> None:
        """Build the broker and the cloud."""
        self.transport = transport
        self.auth = auth
        self.broker = FakeBroker()
        self.sleeps: list[float] = []
        self.hold: set[float] = set()
        self.held: list[asyncio.Future[None]] = []
        self.notifications = 0
        self.cloud = TionCloud(
            self.transport,
            self.auth,
            create_task=create_task,
            connect=self.broker.connect,
            sleep=self.sleep,
        )
        self.cloud.add_listener(self.listener)

    async def sleep(self, delay: float) -> None:
        """Record the delay and yield once; held delays wait for release."""
        self.sleeps.append(delay)
        if delay in self.hold:
            future = asyncio.get_running_loop().create_future()
            self.held.append(future)
            await future
            return
        await asyncio.sleep(0)

    def release(self) -> None:
        """End every held sleep."""
        for future in self.held:
            if not future.done():
                future.set_result(None)

    def listener(self) -> None:
        """Count snapshot changes."""
        self.notifications += 1

    def breezer(self) -> Breezer:
        """Return the view of the 4S."""
        found = self.cloud.account.device(BREEZER)
        assert found is not None
        device_view = view(found)
        assert isinstance(device_view, Breezer)
        return device_view

    def station(self) -> Station:
        """Return the view of the MagicAir."""
        found = self.cloud.account.device(STATION)
        assert found is not None
        device_view = view(found)
        assert isinstance(device_view, Station)
        return device_view


async def _eventually(predicate: Callable[[], bool]) -> None:
    """Let background tasks run until the predicate holds."""
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


def _drop_after_last_reply(harness: Harness) -> None:
    """Once, let the server drop the channel right after the last poll reply."""
    original = harness.broker.on_publish

    def on_publish(connection: FakeNats, subject: str, payload: bytes) -> None:
        original(connection, subject, payload)
        if subject == f"hw.rx.{SID}.dps.{STATION}":
            harness.broker.on_publish = original
            connection.drop(TionConnectionError("gone"))

    harness.broker.on_publish = on_publish


def _fail_publish(harness: Harness) -> None:
    """Make the next publish fail without the connection reporting a loss."""
    original = harness.broker.on_publish

    def on_publish(connection: FakeNats, subject: str, payload: bytes) -> None:
        harness.broker.on_publish = original
        raise TionConnectionError("send failed")

    harness.broker.on_publish = on_publish


BROKEN_POLLS = [
    pytest.param(_drop_after_last_reply, id="dropped_after_last_reply"),
    pytest.param(_fail_publish, id="publish_failed"),
]

UNKNOWN_PROFILE_STRUCTURE = structure_response(
    location(SID, devices=(device("NEW0000001", UUID(int=77)),))
)


@pytest.fixture
def harness(
    transport: FakeTransport, auth: TionAuth, create_task: TaskFactory | None
) -> Harness:
    """A fresh harness on a real session, with a lazy or an eager task factory."""
    return Harness(transport, auth, create_task)


@pytest.fixture
def short_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make unanswered queries and commands time out quickly."""
    monkeypatch.setattr(cloud_module, "REPLY_TIMEOUT", 0.05)


async def test_start(harness: Harness) -> None:
    """Start loads profiles and structure, connects, subscribes and polls."""
    await harness.cloud.async_start()

    assert harness.transport.calls == [
        ("GetDeviceProfiles", "access-1"),
        ("GetFullStructureLocations", "access-1"),
    ]
    connection = harness.broker.last
    assert connection.kwargs["session"] is harness.transport.session
    assert connection.kwargs["ssl_context"] is harness.transport.ssl_context
    assert connection.kwargs["user"] == "mapp" + DEVICE_KEY.key_id()
    assert connection.kwargs["auth_token"] == "access-1:ws-1"
    assert connection.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]
    assert sorted(subject for subject, _ in connection.published) == [
        f"hw.rx.{SID}.dps.{BREEZER}",
        f"hw.rx.{SID}.dps.{STATION}",
    ]
    assert harness.cloud.connected
    assert harness.cloud.account.connected
    breezer = harness.breezer()
    assert (breezer.is_on, breezer.speed, breezer.target_temperature) == (
        True,
        1,
        15.0,
    )
    assert (harness.station().co2, harness.station().temperature) == (405, 24.4)
    assert harness.notifications > 0


async def test_query_asks_for_view_datapoints(harness: Harness) -> None:
    """A device is polled for its view's datapoints."""
    await harness.cloud.async_start()

    payload = dict(harness.broker.last.published)[f"hw.rx.{SID}.dps.{STATION}"]
    assert ProtoMessage.parse(payload).get_packed(3) == [10, 76, 100, 110, 113]


@pytest.mark.usefixtures("short_replies")
async def test_silent_device_is_not_an_error(harness: Harness) -> None:
    """A device that does not answer keeps unknown values."""
    harness.broker.silent.add(BREEZER)

    await harness.cloud.async_start()

    assert harness.breezer().speed is None
    assert harness.station().co2 == 405


async def test_push_applies_in_arrival_order(harness: Harness) -> None:
    """Pushed reports update the snapshot and notify listeners."""
    await harness.cloud.async_start()
    before = harness.notifications

    for speed in (2, 4):
        harness.broker.last.deliver(
            f"hw.tx.{SID}.dps.{BREEZER}",
            state_report(BREEZER, DPValue(140, DPKind.INT, speed)),
        )

    assert harness.breezer().speed == 4
    assert harness.notifications == before + 2


@pytest.mark.parametrize(
    ("success", "speed"),
    [pytest.param(True, 3, id="success"), pytest.param(False, 1, id="refused")],
)
async def test_foreign_command_results(
    harness: Harness, success: bool, speed: int
) -> None:
    """Results of the app's commands update the snapshot only on success."""
    await harness.cloud.async_start()

    harness.broker.last.deliver(
        f"hw.tx.{SID}.dpu.{BREEZER}",
        update_response(777, DPValue(140, DPKind.INT, 3), success=success),
    )

    assert harness.breezer().speed == speed


@pytest.mark.parametrize(
    "subject",
    [
        pytest.param(f"hw.tx.{SID}.dps.{BREEZER}", id="malformed_report"),
        pytest.param(f"hw.tx.{SID}.evt.{BREEZER}", id="event"),
        pytest.param(f"app.location.{SID}.{'AutoControlChanged'}", id="bad_event"),
    ],
)
async def test_bad_or_ignored_messages(harness: Harness, subject: str) -> None:
    """Malformed and uninteresting messages are skipped."""
    await harness.cloud.async_start()
    before = harness.cloud.account

    harness.broker.last.deliver(subject, b"\xff")

    assert harness.cloud.account is before
    assert harness.cloud.connected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(
            auto_control_changed(
                ROOM_ID, enabled=True, speed_min=2, speed_max=4, co2_target=700
            ),
            AutoControl(True, 2, 4, 700, 1),
            id="changed",
        ),
        pytest.param(
            auto_control_changed(ROOM_ID, enabled=True, removed=True),
            None,
            id="removed",
        ),
        pytest.param(
            auto_control_changed(ROOM_ID, enabled=True),
            AutoControl(True, 1, 5, 800, 1),
            id="switch_only",
        ),
    ],
)
async def test_auto_control_changed_event(
    harness: Harness, payload: bytes, expected: AutoControl | None
) -> None:
    """Room auto mode follows AutoControlChanged events."""
    await harness.cloud.async_start()

    harness.broker.last.deliver(f"app.location.{SID}.AutoControlChanged", payload)

    room_info = harness.cloud.account.room(ROOM_ID)
    assert room_info is not None
    assert room_info.auto == expected


@pytest.mark.parametrize(
    ("writes", "occurred_at", "expected"),
    [
        pytest.param(
            [{"enabled": True}],
            SERVER_TIME - 1,
            AutoControl(True, 1, 5, 800, 1),
            id="older_than_our_write",
        ),
        pytest.param(
            [{"enabled": True}],
            SERVER_TIME + 1,
            AutoControl(False, 2, 4, 700, 1),
            id="newer_than_our_write",
        ),
        pytest.param(
            [{"enabled": True}],
            None,
            AutoControl(False, 2, 4, 700, 1),
            id="without_time",
        ),
        pytest.param(
            [],
            SERVER_TIME - 1,
            AutoControl(False, 2, 4, 700, 1),
            id="without_our_write",
        ),
    ],
)
async def test_auto_control_event_older_than_our_write_is_skipped(
    harness: Harness,
    writes: list[dict[str, Any]],
    occurred_at: float | None,
    expected: AutoControl,
) -> None:
    """A late event of an earlier write does not roll back our later write."""
    await harness.cloud.async_start()
    for changes in writes:
        await harness.cloud.async_set_auto_control(ROOM_ID, **changes)

    harness.broker.last.deliver(
        f"app.location.{SID}.AutoControlChanged",
        auto_control_changed(
            ROOM_ID,
            enabled=False,
            speed_min=2,
            speed_max=4,
            co2_target=700,
            occurred_at=occurred_at,
        ),
    )

    room_info = harness.cloud.account.room(ROOM_ID)
    assert room_info is not None
    assert room_info.auto == expected


class _HeldReads:
    """Structure reads that wait for release(); held counts the waiting ones."""

    def __init__(self) -> None:
        self.held = 0
        self.released = asyncio.Event()


def _hold_structure_reads(harness: Harness) -> _HeldReads:
    """Make structure reads wait until released."""
    reads = _HeldReads()
    original = harness.transport.async_call

    async def async_call(
        service: str,
        method: str,
        payload: bytes,
        token: str | None = None,
        *,
        location_id: UUID | None = None,
    ) -> bytes:
        if method == "GetFullStructureLocations":
            reads.held += 1
            await reads.released.wait()
        return await original(service, method, payload, token, location_id=location_id)

    harness.transport.async_call = async_call  # type: ignore[method-assign]
    return reads


async def _write_enabled(harness: Harness) -> None:
    await harness.cloud.async_set_auto_control(ROOM_ID, enabled=True)


async def _event_enabled(harness: Harness) -> None:
    harness.broker.last.deliver(
        f"app.location.{SID}.AutoControlChanged",
        auto_control_changed(
            ROOM_ID, enabled=True, speed_min=1, speed_max=5, co2_target=800
        ),
    )


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_write_enabled, id="our_write"),
        pytest.param(_event_enabled, id="event"),
    ],
)
async def test_structure_read_keeps_auto_changed_meanwhile(
    harness: Harness, change: Callable[[Harness], Awaitable[None]]
) -> None:
    """A structure read started before a room's auto change does not undo it."""
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(extra_location=True)
    ]
    reads = _hold_structure_reads(harness)
    refresh = asyncio.create_task(harness.cloud.async_refresh())
    await _eventually(lambda: reads.held == 1)

    await change(harness)
    reads.released.set()
    await refresh

    room_info = harness.cloud.account.room(ROOM_ID)
    second_room = harness.cloud.account.room(SECOND_ROOM_ID)
    assert room_info is not None
    assert room_info.auto == AutoControl(True, 1, 5, 800, 1)
    assert second_room is not None
    assert second_room.auto == AutoControl(False, 1, 5, 800, 1)


async def test_location_event_refreshes_structure_once(harness: Harness) -> None:
    """Other location events trigger one delayed structure refresh."""
    await harness.cloud.async_start()
    harness.transport.calls.clear()

    harness.broker.last.deliver(f"app.location.{SID}.DeviceRegistered", b"")
    harness.broker.last.deliver(f"app.location.{SID}.DeviceRenamed", b"")
    await _eventually(
        lambda: "GetFullStructureLocations" in harness.transport.methods()
    )
    await asyncio.sleep(0)

    assert harness.sleeps == [cloud_module.STRUCTURE_REFRESH_DELAY]
    assert harness.transport.methods() == ["GetFullStructureLocations"]


async def test_refresh_syncs_locations(harness: Harness) -> None:
    """Refresh subscribes to new locations, drops vanished ones and polls."""
    await harness.cloud.async_start()
    connection = harness.broker.last
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(wstoken="ws-2", extra_location=True)
    ]
    connection.published.clear()

    await harness.cloud.async_refresh()

    assert connection.subjects() == [
        f"app.location.{SID}.*",
        "app.location.LOC0000002.*",
        f"hw.tx.{SID}.>",
        "hw.tx.LOC0000002.>",
    ]
    assert "hw.rx.LOC0000002.dps.BRZ0000002" in dict(connection.published)
    assert harness.cloud.account.device("BRZ0000002") is not None

    harness.transport.answers["GetFullStructureLocations"] = [cloud_structure()]
    await harness.cloud.async_refresh()

    assert connection.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]


THREE_LOCATIONS = structure_response(
    location(SID),
    location("LOC0000002", location_id=UUID(int=2)),
    location("LOC0000003", location_id=UUID(int=3)),
)


async def test_concurrent_refreshes_drop_vanished_locations_once(
    harness: Harness,
) -> None:
    """Overlapping refreshes unsubscribe every vanished location exactly once."""
    harness.transport.answers["GetFullStructureLocations"] = [THREE_LOCATIONS]
    await harness.cloud.async_start()
    connection = harness.broker.last
    harness.transport.answers["GetFullStructureLocations"] = [cloud_structure()]

    await asyncio.gather(harness.cloud.async_refresh(), harness.cloud.async_refresh())

    assert connection.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]


async def test_drop_during_subscription_sync(harness: Harness) -> None:
    """A drop while a refresh drops vanished locations breaks neither of them."""
    harness.transport.answers["GetFullStructureLocations"] = [THREE_LOCATIONS]
    await harness.cloud.async_start()
    connection = harness.broker.last
    harness.transport.answers["GetFullStructureLocations"] = [cloud_structure()]

    refresh = asyncio.create_task(harness.cloud.async_refresh())
    # Drop once the first of the four vanished subscriptions is gone.
    await _eventually(lambda: len(connection.subscriptions) == 5)
    connection.drop(TionConnectionError("gone"))
    await refresh
    await _eventually(lambda: harness.cloud.connected)

    assert harness.broker.last.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]


async def test_refresh_during_reconnect_subscribes_once(harness: Harness) -> None:
    """A refresh overlapping a reconnect does not subscribe a location twice."""
    await harness.cloud.async_start()
    harness.broker.last.drop(TionConnectionError("gone"))
    # The reconnect is subscribing on the new connection now.
    await _eventually(lambda: len(harness.broker.connections) == 2)

    await harness.cloud.async_refresh()
    await _eventually(lambda: harness.cloud.connected)

    assert harness.broker.last.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]


async def test_refresh_while_disconnected_reads_structure(harness: Harness) -> None:
    """Without the live channel, refresh only re-reads the structure."""
    await harness.cloud.async_start()
    await harness.cloud.async_stop()
    harness.transport.calls.clear()

    await harness.cloud.async_refresh()

    assert harness.transport.methods() == ["GetFullStructureLocations"]


async def test_refresh_errors_propagate(harness: Harness) -> None:
    """A failed structure read during refresh is raised."""
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [error_response(2, "x")]

    with pytest.raises(TionApiError):
        await harness.cloud.async_refresh()


async def test_unknown_profile_reloads_catalog(harness: Harness) -> None:
    """A device with an unknown profile triggers one catalog reload."""
    harness.transport.answers["GetFullStructureLocations"] = [UNKNOWN_PROFILE_STRUCTURE]

    await harness.cloud.async_start()

    assert harness.transport.methods() == [
        "GetDeviceProfiles",
        "GetFullStructureLocations",
        "GetDeviceProfiles",
        "GetFullStructureLocations",
    ]
    new_device = harness.cloud.account.device("NEW0000001")
    assert new_device is not None
    assert new_device.profile is None


async def test_unknown_profile_reloads_catalog_only_once(harness: Harness) -> None:
    """A profile the reloaded catalog lacks does not reload it again."""
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [UNKNOWN_PROFILE_STRUCTURE]
    harness.transport.calls.clear()

    await harness.cloud.async_refresh()
    await harness.cloud.async_refresh()

    assert harness.transport.methods() == [
        "GetFullStructureLocations",
        "GetDeviceProfiles",
        "GetFullStructureLocations",
        "GetFullStructureLocations",
    ]


@pytest.mark.parametrize(
    ("breezer_profile", "methods"),
    [
        pytest.param(
            MISSING_PROFILE,
            [
                "GetDeviceProfiles",
                "GetFullStructureLocations",
                "GetDeviceProfiles",
                "GetFullStructureLocations",
                "GetFullStructureLocations",
            ],
            id="reference_not_in_catalog",
        ),
        pytest.param(
            None,
            [
                "GetDeviceProfiles",
                "GetFullStructureLocations",
                "GetFullStructureLocations",
            ],
            id="no_reference",
        ),
    ],
)
async def test_missing_profile_matched_by_model(
    harness: Harness, breezer_profile: UUID | None, methods: list[str]
) -> None:
    """A breezer without its profile in the catalog gets its model's and keeps it."""
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(breezer_profile=breezer_profile, breezer_model=32771)
    ]

    await harness.cloud.async_start()
    await harness.cloud.async_refresh()

    assert harness.transport.methods() == methods
    breezer = harness.cloud.account.device(BREEZER)
    assert breezer is not None
    assert (breezer.profile_id, breezer.product_id) == (breezer_profile, "b4s_ble")
    assert isinstance(view(breezer), Breezer)


def _model_match_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "missing from the catalog" in record.getMessage()
    ]


async def test_profile_matched_by_model_is_logged_once(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """Each device matched by model is logged once, not on every refresh."""
    caplog.set_level(logging.DEBUG, logger=cloud_module.__name__)
    devices = (
        device(BREEZER, MISSING_PROFILE, model=32771),
        device("BRZ0000002", MISSING_PROFILE, model=32771),
        device("NEW0000001", UUID(int=77)),
        device("BRZ0000003", None, model=32771),
    )
    harness.transport.answers["GetFullStructureLocations"] = [
        structure_response(location(SID, devices=devices))
    ]

    await harness.cloud.async_start()
    await harness.cloud.async_refresh()
    # A later unknown reference reloads the catalog again; the earlier ones stay quiet.
    harness.transport.answers["GetFullStructureLocations"] = [
        structure_response(
            location(SID, devices=(*devices, device("NEW0000002", UUID(int=78))))
        )
    ]
    await harness.cloud.async_refresh()

    matched = (
        f"references profile {MISSING_PROFILE} missing from the catalog; "
        f"using b4s_ble ({PROFILE_4S}) by its model"
    )
    assert _model_match_lines(caplog) == [
        f"Device {BREEZER} {matched}",
        f"Device BRZ0000002 {matched}",
    ]


async def test_profile_found_by_the_reload_is_not_logged(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """Guard (passes before the change too): a reference the reload finds is exact.

    The stale catalog holds the 4S under an older id, so the first read matches it
    by model; only the reload may decide, and it finds the reference.
    """
    caplog.set_level(logging.DEBUG, logger=cloud_module.__name__)
    harness.transport.answers["GetDeviceProfiles"] = [
        catalog_renaming(PROFILE_4S, UUID(int=5)),
        PROFILES,
    ]
    harness.transport.answers["GetFullStructureLocations"] = [
        structure_response(
            location(
                SID,
                devices=(
                    device(BREEZER, PROFILE_4S, model=32771, parent_id=STATION),
                    device(STATION, PROFILE_BS310, is_gateway=True),
                ),
            )
        )
    ]

    await harness.cloud.async_start()

    breezer = harness.cloud.account.device(BREEZER)
    assert breezer is not None
    assert breezer.profile is not None
    assert breezer.profile.profile_id == PROFILE_4S
    assert _model_match_lines(caplog) == []


async def test_reconnect_after_drop(harness: Harness) -> None:
    """A dropped channel reconnects with a fresh wstoken and polls again."""
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(wstoken="ws-2")
    ]
    first = harness.broker.last
    disconnected: list[bool] = []
    harness.cloud.add_listener(lambda: disconnected.append(harness.cloud.connected))

    first.drop(TionConnectionError("gone"))
    await _eventually(lambda: len(harness.broker.connections) == 2)
    await _eventually(lambda: harness.cloud.connected)

    assert disconnected[0] is False
    assert harness.sleeps == [1.0]
    assert harness.broker.last.kwargs["auth_token"] == "access-1:ws-2"
    assert harness.broker.last.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]


@pytest.mark.parametrize(
    ("failures", "expected"),
    [
        pytest.param(2, [1.0, 2.0, 4.0], id="doubling"),
        pytest.param(
            8, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0], id="capped"
        ),
    ],
)
async def test_reconnect_backs_off(
    harness: Harness, failures: int, expected: list[float]
) -> None:
    """Failed attempts wait 1, 2, 4 ... seconds, at most 60."""
    await harness.cloud.async_start()
    harness.broker.connect_errors = [TionConnectionError("down")] * failures

    harness.broker.last.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == expected


async def test_reconnect_backoff_resets_after_success(harness: Harness) -> None:
    """The next disconnect starts again at the shortest pause."""
    await harness.cloud.async_start()

    for reason in ("gone", "gone again"):
        harness.broker.connect_errors = [TionConnectionError("down")]
        harness.broker.last.drop(TionConnectionError(reason))
        await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == [1.0, 2.0, 1.0, 2.0]


async def test_reconnect_survives_unexpected_error(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """A bug in one attempt is logged and the next attempt still runs."""
    await harness.cloud.async_start()
    harness.broker.connect_errors = [RuntimeError("connector bug")]

    harness.broker.last.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == [1.0, 2.0]
    assert "connector bug" in caplog.text


async def test_reconnect_survives_unreachable_renewal(harness: Harness) -> None:
    """A token renewal that cannot reach the server is only a failed attempt."""
    await harness.cloud.async_start()
    harness.broker.connect_errors = [TionAuthError("Authorization Violation")]
    harness.transport.answers["RenewAccess"] = [TionConnectionError("offline")]

    harness.broker.last.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == [1.0, 2.0]
    assert harness.cloud.auth_error is None
    assert len(harness.broker.connections) == 2


async def test_reconnect_failure_notifies_when_auth_error_is_set(
    harness: Harness,
) -> None:
    """With the channel down, a failed reconnect notifies once auth_error is set."""
    await harness.cloud.async_start()
    harness.hold.update({1.0, 2.0, 4.0})
    later = SERVER_TIME + RENEW_STALE_AFTER
    harness.transport.answers["RenewAccess"] = [
        TionConnectionError("down"),
        TionConnectionError("down"),
        TionConnectionError("down"),
        token_response("access-2", later + ACCESS_TTL),
    ]
    with pytest.raises(TionConnectionError):
        await harness.auth.async_renew_access()
    harness.broker.last.drop(TionAuthError("User Authentication Expired"))
    await _eventually(lambda: 1.0 in harness.sleeps)
    # The disconnect notification has fired; only failed attempts can notify now.
    harness.transport.now = later - 1
    before = harness.notifications

    harness.release()
    await _eventually(lambda: 2.0 in harness.sleeps)

    assert harness.notifications == before
    assert harness.cloud.auth_error is None

    harness.transport.now = later
    harness.release()
    await _eventually(lambda: 4.0 in harness.sleeps)

    assert harness.notifications == before + 1
    assert isinstance(harness.cloud.auth_error, TionAuthStaleError)
    assert not harness.cloud.connected

    harness.release()
    await _eventually(lambda: harness.cloud.connected)

    assert harness.cloud.auth_error is None


async def test_rpc_auth_error_renews_once(harness: Harness) -> None:
    """A rejected token is renewed once and the call retried."""
    harness.transport.answers["GetDeviceProfiles"] = [
        TionAuthError("401"),
        PROFILES,
    ]

    await harness.cloud.async_start()

    assert harness.transport.calls[:3] == [
        ("GetDeviceProfiles", "access-1"),
        ("RenewAccess", "access-1"),
        ("GetDeviceProfiles", "access-2"),
    ]
    assert harness.transport.methods().count("RenewAccess") == 1


async def test_nats_auth_error_renews_and_rereads_structure(harness: Harness) -> None:
    """A refused CONNECT renews the token and fetches a matching wstoken."""
    harness.broker.connect_errors = [TionAuthError("Authorization Violation")]
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(wstoken="ws-1"),
        cloud_structure(wstoken="ws-2"),
    ]

    await harness.cloud.async_start()

    assert harness.broker.last.kwargs["auth_token"] == "access-2:ws-2"
    assert harness.transport.calls[-1] == ("GetFullStructureLocations", "access-2")


async def test_start_fresh_token_rejected_is_connection_error(harness: Harness) -> None:
    """Two refused CONNECTs in a row: the second one came with a fresh token."""
    harness.broker.connect_errors = [
        TionAuthError("Authorization Violation"),
        TionAuthError("Authorization Violation"),
    ]

    with pytest.raises(TionConnectionError, match="fresh token rejected"):
        await harness.cloud.async_start()

    assert harness.transport.methods().count("RenewAccess") == 1
    assert harness.cloud.auth_error is None
    assert harness.broker.connections == []
    assert not harness.cloud.connected


async def test_rpc_fresh_token_rejected_is_connection_error(harness: Harness) -> None:
    """401 after a successful renewal is a server fault, not a dead session."""
    harness.transport.answers["GetDeviceProfiles"] = [
        TionAuthError("401"),
        TionAuthError("401"),
        PROFILES,
    ]

    with pytest.raises(TionConnectionError, match="fresh token rejected"):
        await harness.cloud.async_start()

    assert harness.transport.methods().count("RenewAccess") == 1
    assert harness.cloud.auth_error is None


async def test_refresh_fresh_token_rejected_is_connection_error(
    harness: Harness,
) -> None:
    """The periodic structure read follows the same rule."""
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [
        TionAuthError("401"),
        TionAuthError("401"),
    ]

    with pytest.raises(TionConnectionError, match="fresh token rejected"):
        await harness.cloud.async_refresh()

    assert harness.cloud.auth_error is None


async def test_refresh_with_a_remembered_refusal(harness: Harness) -> None:
    """Guard: with the token expired, a remembered refusal fails without asking Tion."""
    await harness.cloud.async_start()
    harness.transport.answers["RenewAccess"] = [
        error_response(1, "Renew session expired")
    ]
    harness.transport.now = TOKENS.access_expires_at
    with pytest.raises(TionAuthError) as refused:
        await harness.cloud.async_refresh()

    with pytest.raises(TionAuthError) as remembered:
        await harness.cloud.async_refresh()

    assert harness.transport.methods().count("RenewAccess") == 1
    assert remembered.value is refused.value
    assert harness.cloud.auth_error is refused.value


async def test_one_renewal_per_operation(harness: Harness) -> None:
    """A catalog reload inside a renewed structure read keeps the operation's token.

    Its rejection is a rejection of the fresh token; Tion is not asked to renew twice.
    """
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [
        TionAuthError("401"),
        UNKNOWN_PROFILE_STRUCTURE,
    ]
    harness.transport.answers["GetDeviceProfiles"] = [TionAuthError("401")]
    harness.transport.answers["RenewAccess"] = [
        token_response("access-2", SERVER_TIME + ACCESS_TTL),
        error_response(1, "Renew session expired"),
    ]
    harness.transport.calls.clear()

    with pytest.raises(TionConnectionError, match="fresh token rejected") as raised:
        await harness.cloud.async_refresh()

    assert "RenewAccess" not in str(raised.value)
    assert harness.transport.calls == [
        ("GetFullStructureLocations", "access-1"),
        ("RenewAccess", "access-1"),
        ("GetFullStructureLocations", "access-2"),
        ("GetDeviceProfiles", "access-2"),
    ]
    assert harness.cloud.auth_error is None


async def test_refusal_of_the_only_renewal_in_a_nested_reload(
    harness: Harness,
) -> None:
    """Guard: the refusal of the operation's only renewal stays an auth error."""
    await harness.cloud.async_start()
    harness.transport.answers["GetFullStructureLocations"] = [UNKNOWN_PROFILE_STRUCTURE]
    harness.transport.answers["GetDeviceProfiles"] = [TionAuthError("401")]
    harness.transport.answers["RenewAccess"] = [
        error_response(1, "Renew session expired")
    ]

    with pytest.raises(TionAuthError) as refused:
        await harness.cloud.async_refresh()

    assert harness.transport.methods().count("RenewAccess") == 1
    assert harness.cloud.auth_error is refused.value


async def test_nested_refusal_on_connect_logs_in_with_the_renewed_token(
    harness: Harness,
) -> None:
    """A rejected catalog reload while connecting retries the whole login.

    The live channel gets the renewed token and the wstoken read with it.
    """
    harness.transport.answers["GetFullStructureLocations"] = [UNKNOWN_PROFILE_STRUCTURE]
    harness.transport.answers["GetDeviceProfiles"] = [
        PROFILES,
        TionAuthError("401"),
        PROFILES,
    ]

    await harness.cloud.async_start()

    assert harness.transport.calls == [
        ("GetDeviceProfiles", "access-1"),
        ("GetFullStructureLocations", "access-1"),
        ("GetDeviceProfiles", "access-1"),
        ("RenewAccess", "access-1"),
        ("GetFullStructureLocations", "access-2"),
        ("GetDeviceProfiles", "access-2"),
        ("GetFullStructureLocations", "access-2"),
    ]
    assert len(harness.broker.connections) == 1
    assert harness.broker.last.kwargs["auth_token"] == "access-2:ws-token"


async def test_nested_refusal_of_the_fresh_token_on_connect(
    harness: Harness,
) -> None:
    """A catalog reload that rejects the renewed token fails the login, not the session."""
    harness.transport.answers["GetFullStructureLocations"] = [UNKNOWN_PROFILE_STRUCTURE]
    harness.transport.answers["GetDeviceProfiles"] = [PROFILES, TionAuthError("401")]

    with pytest.raises(TionConnectionError, match="Live channel: fresh token rejected"):
        await harness.cloud.async_start()

    assert harness.transport.calls == [
        ("GetDeviceProfiles", "access-1"),
        ("GetFullStructureLocations", "access-1"),
        ("GetDeviceProfiles", "access-1"),
        ("RenewAccess", "access-1"),
        ("GetFullStructureLocations", "access-2"),
        ("GetDeviceProfiles", "access-2"),
    ]
    assert harness.broker.connections == []
    assert harness.cloud.auth_error is None


async def test_start_failure_after_connect_stops_everything(
    harness: Harness,
) -> None:
    """If the channel drops during the first poll, nothing keeps running."""
    original = harness.broker.on_publish

    def drop_on_first_query(connection: FakeNats, subject: str, payload: bytes) -> None:
        connection.drop(TionConnectionError("gone"))

    harness.broker.on_publish = drop_on_first_query

    with pytest.raises(TionConnectionError):
        await harness.cloud.async_start()
    harness.broker.on_publish = original
    await asyncio.sleep(0)

    assert len(harness.broker.connections) == 1
    assert harness.sleeps == []


@pytest.mark.parametrize("break_poll", BROKEN_POLLS)
async def test_start_fails_when_channel_breaks_during_poll(
    harness: Harness, break_poll: Callable[[Harness], None]
) -> None:
    """A channel that breaks while connecting fails the start and is closed."""
    break_poll(harness)

    with pytest.raises(TionConnectionError):
        await harness.cloud.async_start()
    await asyncio.sleep(0)

    connection = harness.broker.last
    assert connection.close_calls == 1
    assert not harness.cloud.connected
    assert len(harness.broker.connections) == 1
    assert harness.sleeps == []
    published = len(connection.published)
    harness.transport.calls.clear()
    await harness.cloud.async_refresh()
    assert harness.transport.methods() == ["GetFullStructureLocations"]
    assert len(connection.published) == published


@pytest.mark.parametrize("break_poll", BROKEN_POLLS)
async def test_reconnect_retries_when_channel_breaks_during_poll(
    harness: Harness, break_poll: Callable[[Harness], None]
) -> None:
    """A channel that breaks while reconnecting counts as a failed attempt."""
    await harness.cloud.async_start()
    first = harness.broker.last
    break_poll(harness)

    first.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == [1.0, 2.0]
    assert len(harness.broker.connections) == 3
    assert [connection.close_calls for connection in harness.broker.connections] == [
        0,
        1,
        0,
    ]
    assert harness.broker.last.subjects() == [f"app.location.{SID}.*", f"hw.tx.{SID}.>"]


async def test_reconnect_retries_when_lost_during_login(harness: Harness) -> None:
    """A connection already lost when handed over is never reported connected."""
    harness.transport.answers["GetFullStructureLocations"] = [structure_response()]
    await harness.cloud.async_start()
    harness.broker.logins_lost = 1

    harness.broker.last.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == [1.0, 2.0]
    assert len(harness.broker.connections) == 3
    assert not harness.broker.last.closed


@pytest.fixture
async def hanging_up_nats_url() -> AsyncIterator[str]:
    """A NATS server that accepts the login, then reports an error and hangs up."""

    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(protocols=("maprot",))
        await ws.prepare(request)
        await ws.send_bytes(b"INFO {}\r\n")
        async for message in ws:
            if message.type is WSMsgType.BINARY and message.data.startswith(b"CONNECT"):
                await ws.send_bytes(b"PONG\r\n")
                await ws.send_bytes(b"-ERR 'Stale Connection'\r\n")
                await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield str(server.make_url("/")).replace("http://", "ws://")
    await server.close()


@pytest.mark.parametrize("create_task", ["eager"], indirect=True)
@pytest.mark.usefixtures("socket_enabled")
async def test_start_fails_when_real_channel_is_lost_during_login(
    create_task: TaskFactory | None,
    hanging_up_nats_url: str,
    transport: FakeTransport,
    auth: TionAuth,
) -> None:
    """An eager reader that sees the loss inside the connect fails the start."""
    transport.answers["GetFullStructureLocations"] = [structure_response()]
    transport.ssl_context = True

    async with ClientSession() as session:
        transport.session = session
        cloud = TionCloud(
            transport,
            auth,
            create_task=create_task,
            connect=partial(NatsConnection.async_connect, url=hanging_up_nats_url),
        )
        with pytest.raises(TionConnectionError):
            await cloud.async_start()

    assert not cloud.connected


async def test_connected_only_after_the_poll(harness: Harness) -> None:
    """The channel is reported connected once subscriptions and poll are done."""
    seen: list[bool] = []
    original = harness.broker.on_publish

    def record(connection: FakeNats, subject: str, payload: bytes) -> None:
        seen.append(harness.cloud.connected)
        original(connection, subject, payload)

    harness.broker.on_publish = record

    await harness.cloud.async_start()

    assert seen == [False, False]
    assert harness.cloud.connected


async def test_stale_disconnect_is_ignored(harness: Harness) -> None:
    """A late drop report of a replaced connection leaves the new one alone."""
    await harness.cloud.async_start()
    first = harness.broker.last
    first.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)
    second = harness.broker.last
    before = harness.notifications
    published = len(second.published)

    first.kwargs["on_disconnect"](TionConnectionError("stale"))
    await asyncio.sleep(0)

    assert harness.cloud.connected
    assert harness.notifications == before
    assert harness.sleeps == [1.0]
    assert len(harness.broker.connections) == 2
    await harness.cloud.async_refresh()
    assert len(second.published) > published
    assert second.close_calls == 0


async def test_reconnect_auth_failure_waits_and_retries(harness: Harness) -> None:
    """A terminal renew in the background reports auth_error, waits, then tries again."""
    await harness.cloud.async_start()
    harness.hold.add(RENEW_RETRY_INTERVAL)
    # The retry needs no refusal to renew: by then the access token has expired.
    harness.broker.connect_errors = [TionAuthError("Authorization Violation")]
    later = SERVER_TIME + RENEW_RETRY_INTERVAL
    harness.transport.answers["RenewAccess"] = [
        error_response(1, "Renew session expired"),
        token_response("access-2", later + ACCESS_TTL),
    ]
    notified: list[TionAuthError | None] = []
    harness.cloud.add_listener(lambda: notified.append(harness.cloud.auth_error))

    harness.broker.last.drop(TionAuthError("User Authentication Expired"))
    await _eventually(lambda: RENEW_RETRY_INTERVAL in harness.sleeps)

    assert (
        str(harness.cloud.auth_error)
        == "RenewAccess rejected (1): Renew session expired"
    )
    assert notified[-1] is harness.cloud.auth_error
    assert not harness.cloud.connected
    assert len(harness.broker.connections) == 1

    harness.transport.now = later
    harness.release()
    await _eventually(lambda: harness.cloud.connected)

    assert harness.cloud.auth_error is None
    assert notified[-1] is None
    assert [call for call in harness.transport.calls if call[0] == "RenewAccess"] == [
        ("RenewAccess", "access-1"),
        ("RenewAccess", "access-1"),
    ]
    assert harness.sleeps == [1.0, RENEW_RETRY_INTERVAL, 1.0]


async def test_reconnect_with_a_remembered_refusal(harness: Harness) -> None:
    """Guard: with the token expired, a remembered refusal pauses the reconnect."""
    await harness.cloud.async_start()
    harness.hold.add(RENEW_RETRY_INTERVAL)
    harness.transport.answers["RenewAccess"] = [
        error_response(1, "Renew session expired")
    ]
    harness.transport.now = TOKENS.access_expires_at
    with pytest.raises(TionAuthError) as refused:
        await harness.cloud.async_refresh()
    harness.broker.last.drop(TionConnectionError("gone"))
    before = harness.notifications

    await _eventually(lambda: RENEW_RETRY_INTERVAL in harness.sleeps)

    assert harness.transport.methods().count("RenewAccess") == 1
    assert harness.notifications == before + 1
    assert harness.cloud.auth_error is refused.value
    assert harness.sleeps == [1.0, RENEW_RETRY_INTERVAL]
    assert not harness.cloud.connected
    # The reconnect waits on; stop it before the test ends.
    await harness.cloud.async_stop()


async def test_nats_fresh_token_rejected_keeps_reconnecting(harness: Harness) -> None:
    """A refused CONNECT with a fresh token is a failed attempt with normal backoff."""
    await harness.cloud.async_start()
    harness.broker.connect_errors = [
        TionAuthError("Authorization Violation"),
        TionAuthError("Authorization Violation"),
    ]

    harness.broker.last.drop(TionConnectionError("gone"))
    await _eventually(lambda: harness.cloud.connected)

    assert harness.sleeps == [1.0, 2.0]
    assert harness.cloud.auth_error is None


async def test_renewal_elsewhere_wakes_reconnect(harness: Harness) -> None:
    """A token renewed by another path ends the wait at once."""
    await harness.cloud.async_start()
    harness.hold.add(RENEW_RETRY_INTERVAL)
    harness.broker.connect_errors = [TionAuthError("Authorization Violation")]
    later = SERVER_TIME + RENEW_RETRY_INTERVAL
    harness.transport.answers["RenewAccess"] = [
        error_response(1, "Renew session expired"),
        token_response("access-2", later + ACCESS_TTL),
    ]
    harness.broker.last.drop(TionAuthError("User Authentication Expired"))
    await _eventually(lambda: RENEW_RETRY_INTERVAL in harness.sleeps)

    harness.transport.now = later
    await harness.auth.async_renew_access()
    await _eventually(lambda: harness.cloud.connected)

    assert harness.cloud.auth_error is None
    assert harness.sleeps == [1.0, RENEW_RETRY_INTERVAL, 1.0]


async def test_stop_during_renew_wait(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """Stopping while waiting out the interval ends the loop quietly."""
    await harness.cloud.async_start()
    harness.hold.add(RENEW_RETRY_INTERVAL)
    harness.broker.connect_errors = [TionAuthError("Authorization Violation")]
    harness.transport.answers["RenewAccess"] = [
        error_response(1, "Renew session expired")
    ]
    harness.broker.last.drop(TionAuthError("User Authentication Expired"))
    await _eventually(lambda: RENEW_RETRY_INTERVAL in harness.sleeps)

    await harness.cloud.async_stop()
    await asyncio.sleep(0)

    assert len(harness.broker.connections) == 1
    assert "Unexpected error" not in caplog.text
    assert harness.sleeps == [1.0, RENEW_RETRY_INTERVAL]


async def test_cloud_follows_tokens_only_while_started(harness: Harness) -> None:
    """Renewals reach the listeners only between start and stop.

    While started, every renewal is news, so the HA layer can re-read auth_error.
    """
    await harness.auth.async_renew_access()

    assert harness.notifications == 0

    await harness.cloud.async_start()
    before = harness.notifications
    await harness.auth.async_renew_access()

    assert harness.notifications == before + 1

    await harness.cloud.async_stop()
    before = harness.notifications
    await harness.auth.async_renew_access()

    assert harness.notifications == before


async def test_stop(harness: Harness) -> None:
    """Stop closes the channel; a late drop does not reconnect."""
    await harness.cloud.async_start()
    connection = harness.broker.last

    await harness.cloud.async_stop()
    connection.kwargs["on_disconnect"](TionConnectionError("late"))
    await asyncio.sleep(0)

    assert connection.closed
    assert not harness.cloud.connected
    assert len(harness.broker.connections) == 1
    assert harness.sleeps == []


async def test_stop_waits_for_its_tasks(
    transport: FakeTransport, auth: TionAuth, task_recorder: TaskRecorder
) -> None:
    """Stop returns once the background work it cancelled has ended."""
    harness = Harness(transport, auth, task_recorder)
    await harness.cloud.async_start()
    harness.hold.update({1.0, cloud_module.STRUCTURE_REFRESH_DELAY})
    harness.broker.last.deliver(f"app.location.{SID}.DeviceRegistered", b"")
    harness.broker.last.drop(TionConnectionError("gone"))
    await _eventually(lambda: len(harness.held) == 2)

    await harness.cloud.async_stop()

    assert sorted(task.get_name() for task in task_recorder.tasks) == [
        "tion_cloud_reconnect",
        "tion_cloud_structure",
    ]
    assert all(task.done() for task in task_recorder.tasks)


async def test_listeners(harness: Harness) -> None:
    """A failing listener does not stop others; unsubscribing works."""
    calls: list[str] = []

    def broken() -> None:
        raise RuntimeError("listener bug")

    harness.cloud.add_listener(broken)
    unsubscribe = harness.cloud.add_listener(lambda: calls.append("seen"))
    await harness.cloud.async_start()
    unsubscribe()
    count = len(calls)

    harness.broker.last.deliver(
        f"hw.tx.{SID}.dps.{BREEZER}",
        state_report(BREEZER, DPValue(140, DPKind.INT, 2)),
    )

    assert count > 0
    assert len(calls) == count


async def test_command_success(harness: Harness) -> None:
    """A command is published and the answer's state lands in the snapshot."""
    await harness.cloud.async_start()
    connection = harness.broker.last
    connection.published.clear()
    before = harness.notifications

    await harness.cloud.async_command(harness.breezer().command(speed=3))

    ((subject, payload),) = connection.published
    assert subject == f"hw.rx.{SID}.dpu.{BREEZER}"
    request = ProtoMessage.parse(payload)
    assert payload == encode_update_request(
        request.get_int(2), int(SERVER_TIME), [DPValue(140, DPKind.INT, 3)]
    )
    assert harness.breezer().speed == 3
    assert harness.notifications > before


async def test_command_refused(harness: Harness) -> None:
    """A device refusal raises TionCommandError with its code."""
    await harness.cloud.async_start()
    harness.broker.command_error = (5, "busy")

    with pytest.raises(TionCommandError) as caught:
        await harness.cloud.async_command(harness.breezer().command(speed=3))

    assert (caught.value.code, caught.value.message) == (5, "busy")
    assert harness.breezer().speed == 1


@pytest.mark.usefixtures("short_replies")
async def test_command_unanswered(harness: Harness) -> None:
    """A device that does not answer in time is a device timeout, without its ID."""
    await harness.cloud.async_start()
    harness.broker.answer_commands = False
    breezer = harness.breezer()

    with pytest.raises(TionDeviceTimeoutError) as exc_info:
        await harness.cloud.async_command(breezer.command(speed=3))

    assert isinstance(exc_info.value, TionConnectionError)
    assert breezer.id not in str(exc_info.value)


@pytest.mark.usefixtures("short_replies")
async def test_foreign_command_listener(harness: Harness) -> None:
    """Only the answer to a command from elsewhere counts, and it comes first."""
    await harness.cloud.async_start()
    connection = harness.broker.last
    heard: list[tuple[str, dict[int, Any], bool | None]] = []

    def listener(confirmed: Device) -> None:
        breezer = harness.cloud.account.device(BREEZER)
        assert breezer is not None
        heard.append(
            (
                confirmed.id,
                {code: value.value for code, value in confirmed.dps.items()},
                breezer.dps[70].value,
            )
        )

    unsubscribe = harness.cloud.add_foreign_command_listener(listener)
    breezer = harness.cloud.account.device(BREEZER)
    assert breezer is not None
    await harness.cloud.async_command(Breezer(breezer).command(is_on=True))
    harness.broker.answer_commands = False
    with pytest.raises(TionDeviceTimeoutError):
        await harness.cloud.async_command(Breezer(breezer).command(is_on=False))
    connection.answer(
        connection.request_ids("dpu")[-1], DPValue(70, DPKind.BOOL, False)
    )
    connection.report(DPValue(70, DPKind.BOOL, True), command_id=777)
    connection.report(DPValue(70, DPKind.BOOL, False))
    connection.refuse(777)
    assert heard == []

    connection.answer(777, DPValue(70, DPKind.BOOL, True))
    assert heard == [(BREEZER, {70: True}, False)]

    unsubscribe()
    connection.answer(778, DPValue(70, DPKind.BOOL, False))
    assert len(heard) == 1


def _speed(value: int) -> DPValue:
    return DPValue(140, DPKind.INT, value)


@pytest.mark.parametrize(
    ("answered", "reported", "speed"),
    [
        pytest.param([777, 778], 777, 3, id="older_command"),
        pytest.param([777, 778], 778, 5, id="last_command"),
        pytest.param([777], 778, 5, id="command_without_an_answer"),
        pytest.param([777], 0, 5, id="no_command"),
        pytest.param([0, 778], 0, 5, id="no_command_after_an_answer_without_id"),
    ],
)
async def test_report_after_answers(
    harness: Harness, answered: list[int], reported: int, speed: int
) -> None:
    """A later answer beats the report of an older command; the rest is a guard."""
    await harness.cloud.async_start()
    for command_id in answered:
        harness.broker.last.answer(command_id, _speed(3))

    harness.broker.last.report(_speed(5), command_id=reported)

    assert harness.breezer().speed == speed


@pytest.mark.usefixtures("short_replies")
async def test_report_of_a_command_that_timed_out(harness: Harness) -> None:
    """It was sent before the command answered since, so it is older."""
    await harness.cloud.async_start()
    connection = harness.broker.last
    harness.broker.answer_commands = False
    with pytest.raises(TionDeviceTimeoutError):
        await harness.cloud.async_command(harness.breezer().command(speed=5))
    lost = connection.request_ids("dpu")[-1]
    harness.broker.answer_commands = True
    await harness.cloud.async_command(harness.breezer().command(speed=3))

    connection.report(_speed(5), command_id=lost)

    assert harness.breezer().speed == 3


async def test_poll_answered_after_a_command(harness: Harness) -> None:
    """A poll sent before the answer to a command does not undo the command."""
    await harness.cloud.async_start()
    connection = harness.broker.last
    poll = connection.request_ids("dps")[-1]
    await harness.cloud.async_command(harness.breezer().command(speed=3))

    connection.report(_speed(5), DPValue(130, DPKind.INT, 200), command_id=poll)

    assert harness.breezer().speed == 3
    assert harness.breezer().target_temperature == 20


async def test_poll_after_the_answer_of_another_device(harness: Harness) -> None:
    """Answers count per device; a guard."""
    await harness.cloud.async_start()
    connection = harness.broker.last
    poll = connection.request_ids("dps")[-1]
    connection.deliver(f"hw.tx.{SID}.dpu.another", update_response(777, _speed(3)))

    connection.report(_speed(5), command_id=poll)

    assert harness.breezer().speed == 5


async def test_command_when_disconnected(harness: Harness) -> None:
    """Without the live channel commands fail at once, as a connection error."""
    await harness.cloud.async_start()
    command = harness.breezer().command(speed=3)
    await harness.cloud.async_stop()

    with pytest.raises(TionConnectionError) as exc_info:
        await harness.cloud.async_command(command)

    assert not isinstance(exc_info.value, TionDeviceTimeoutError)


async def test_command_interrupted_by_drop(harness: Harness) -> None:
    """A drop while waiting for the answer fails the command."""
    await harness.cloud.async_start()

    def drop_on_command(connection: FakeNats, subject: str, payload: bytes) -> None:
        connection.drop(TionConnectionError("gone"))

    harness.broker.on_publish = drop_on_command

    with pytest.raises(TionConnectionError):
        await harness.cloud.async_command(harness.breezer().command(speed=3))
    # The drop started reconnecting; stop it before the test ends.
    await harness.cloud.async_stop()


async def test_command_for_unknown_device(harness: Harness) -> None:
    """Commands must target a device of the account."""
    await harness.cloud.async_start()

    with pytest.raises(TionDeviceNotFoundError) as exc_info:
        await harness.cloud.async_command(
            DeviceCommand("NOPE000001", (DPValue(70, DPKind.BOOL, True),))
        )

    assert "NOPE000001" not in str(exc_info.value)


def _sent_auto_controls(harness: Harness) -> list[bytes]:
    return [
        payload
        for method, payload in harness.transport.payloads
        if method == "SetAutoControlParams"
    ]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param({"enabled": True}, AutoControl(True, 1, 5, 800, 1), id="enable"),
        pytest.param(
            {"speed_min": 2, "speed_max": 4},
            AutoControl(False, 2, 4, 800, 1),
            id="limits",
        ),
    ],
)
async def test_set_auto_control_merges(
    harness: Harness, changes: dict[str, Any], expected: AutoControl
) -> None:
    """Partial changes are merged onto the room's current auto mode."""
    await harness.cloud.async_start()

    await harness.cloud.async_set_auto_control(ROOM_ID, **changes)

    assert _sent_auto_controls(harness) == [encode_set_auto_control(ROOM_ID, expected)]
    room_info = harness.cloud.account.room(ROOM_ID)
    assert room_info is not None
    assert room_info.auto == expected


async def test_set_auto_control_serializes_per_room(harness: Harness) -> None:
    """Concurrent partial changes of one room do not lose a field."""
    await harness.cloud.async_start()

    await asyncio.gather(
        harness.cloud.async_set_auto_control(ROOM_ID, enabled=True),
        harness.cloud.async_set_auto_control(ROOM_ID, co2_target=900),
    )

    assert _sent_auto_controls(harness)[-1] == encode_set_auto_control(
        ROOM_ID, AutoControl(True, 1, 5, 900, 1)
    )


async def test_set_auto_control_server_error(harness: Harness) -> None:
    """A refusal raises and leaves the room unchanged."""
    await harness.cloud.async_start()
    harness.transport.answers["SetAutoControlParams"] = [error_response(4, "busy")]

    with pytest.raises(TionApiError):
        await harness.cloud.async_set_auto_control(ROOM_ID, enabled=True)

    room_info = harness.cloud.account.room(ROOM_ID)
    assert room_info is not None
    assert room_info.auto == AutoControl(False, 1, 5, 800, 1)


@pytest.mark.parametrize(
    "auto",
    [
        pytest.param(None, id="no_auto"),
        pytest.param(b"", id="empty_auto"),
        pytest.param(
            auto_control(enabled=True, speed_min=0, speed_max=0, co2_target=0),
            id="zero_speed_max",
        ),
    ],
)
async def test_set_auto_control_on_room_without_auto(
    harness: Harness, auto: bytes | None
) -> None:
    """A room without a usable auto mode needs every field; AVERAGE is assumed."""
    harness.transport.answers["GetFullStructureLocations"] = [
        structure_response(location(SID, rooms=(room(auto=auto),)))
    ]
    await harness.cloud.async_start()

    with pytest.raises(TionRoomAutoUnavailableError) as exc_info:
        await harness.cloud.async_set_auto_control(ROOM_ID, enabled=True)
    assert str(ROOM_ID) not in str(exc_info.value)
    await harness.cloud.async_set_auto_control(
        ROOM_ID, enabled=True, speed_min=1, speed_max=3, co2_target=800
    )

    room_info = harness.cloud.account.room(ROOM_ID)
    assert room_info is not None
    assert room_info.auto == AutoControl(True, 1, 3, 800, 1)


@pytest.mark.parametrize(
    ("algorithm", "expected"),
    [
        pytest.param(0, 1, id="unset"),
        pytest.param(2, 2, id="maximum"),
        pytest.param(7, 1, id="unknown"),
    ],
)
async def test_set_auto_control_algorithm(
    harness: Harness, algorithm: int, expected: int
) -> None:
    """A known algorithm is kept; anything else is written as AVERAGE."""
    harness.transport.answers["GetFullStructureLocations"] = [
        structure_response(
            location(
                SID,
                rooms=(
                    room(
                        auto=auto_control(
                            enabled=False,
                            speed_min=1,
                            speed_max=5,
                            co2_target=800,
                            algorithm=algorithm,
                        )
                    ),
                ),
            )
        )
    ]
    await harness.cloud.async_start()

    await harness.cloud.async_set_auto_control(ROOM_ID, enabled=True)

    assert _sent_auto_controls(harness) == [
        encode_set_auto_control(ROOM_ID, AutoControl(True, 1, 5, 800, expected))
    ]


@pytest.mark.parametrize(
    ("room_id", "changes", "error"),
    [
        pytest.param(
            ROOM_ID, {"speed_min": 6}, TionSpeedLimitsError, id="min_above_max"
        ),
        pytest.param(
            UUID(int=404),
            {"enabled": True},
            TionRoomAutoUnavailableError,
            id="unknown_room",
        ),
    ],
)
async def test_set_auto_control_rejects(
    harness: Harness,
    room_id: UUID,
    changes: dict[str, Any],
    error: type[ValueError],
) -> None:
    """Invalid requests fail before reaching the server; the error carries no ID."""
    await harness.cloud.async_start()

    with pytest.raises(error) as exc_info:
        await harness.cloud.async_set_auto_control(room_id, **changes)

    assert str(room_id) not in str(exc_info.value)
    assert _sent_auto_controls(harness) == []


async def test_command_uses_device_location(harness: Harness) -> None:
    """A device of a second location is addressed on that location's subject."""
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(extra_location=True)
    ]
    await harness.cloud.async_start()
    connection = harness.broker.last
    connection.published.clear()
    second = harness.cloud.account.device("BRZ0000002")
    assert second is not None
    second_view = view(second)
    assert isinstance(second_view, Breezer)

    await harness.cloud.async_command(second_view.command(is_on=True))

    assert [subject for subject, _ in connection.published] == [
        "hw.rx.LOC0000002.dpu.BRZ0000002"
    ]


def _location_ids(harness: Harness, method: str) -> list[UUID | None]:
    return [
        location_id
        for called, location_id in harness.transport.location_ids
        if called == method
    ]


@pytest.mark.parametrize(
    ("room_id", "location_id"),
    [
        pytest.param(ROOM_ID, LOCATION_ID, id="first_location"),
        pytest.param(SECOND_ROOM_ID, SECOND_LOCATION_ID, id="second_location"),
    ],
)
async def test_set_auto_control_sends_the_rooms_location_id(
    harness: Harness, room_id: UUID, location_id: UUID
) -> None:
    """The room RPC names the location that holds the room."""
    harness.transport.answers["GetFullStructureLocations"] = [
        cloud_structure(extra_location=True)
    ]
    await harness.cloud.async_start()

    await harness.cloud.async_set_auto_control(room_id, enabled=True)

    assert _location_ids(harness, "SetAutoControlParams") == [location_id]


async def test_set_auto_control_retry_keeps_location_id(harness: Harness) -> None:
    """The retry after a token renewal still carries the location id."""
    await harness.cloud.async_start()
    harness.transport.answers["SetAutoControlParams"] = [
        TionAuthError("401"),
        encode_varint(1, 1),
    ]

    await harness.cloud.async_set_auto_control(ROOM_ID, enabled=True)

    assert _location_ids(harness, "SetAutoControlParams") == [LOCATION_ID] * 2


async def test_structure_and_profile_calls_have_no_location_id(
    harness: Harness,
) -> None:
    """Only room RPCs are location-scoped."""
    await harness.cloud.async_start()

    assert _location_ids(harness, "GetFullStructureLocations") == [None]
    assert _location_ids(harness, "GetDeviceProfiles") == [None]
