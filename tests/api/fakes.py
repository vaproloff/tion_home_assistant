"""Fake gRPC and NATS for the Tion core, with simulated devices."""

import asyncio
from collections.abc import Callable, Coroutine
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from custom_components.tion.api.auth import TionTokens
from custom_components.tion.api.datapoints import DPKind, DPValue, decode_dp_value
from custom_components.tion.api.device_key import TionDeviceKey
from custom_components.tion.api.exceptions import TionConnectionError, TionError
from custom_components.tion.api.nats import TaskFactory
from custom_components.tion.api.protobuf import (
    ProtoMessage,
    encode_bytes,
    encode_guid,
    encode_varint,
)

from .payloads import (  # noqa: TID251
    ACCESS_TTL,
    PROFILE_4S,
    PROFILE_BS310,
    PROFILE_CLEVER,
    PROFILES_FILE,
    REFRESH_TTL,
    auto_control,
    device,
    location,
    room,
    state_report,
    structure_response,
    token_response,
    update_response,
)

PROFILES = PROFILES_FILE.read_bytes()
SID = "LOC0000001"
BREEZER = "BRZ0000001"
STATION = "MAG0000001"
SERVER_TIME = 1_790_865_786.0
SECOND_LOCATION_ID = UUID(int=9)
SECOND_ROOM_ID = UUID(int=10)
DEVICE_KEY = TionDeviceKey.generate()
TOKENS = TionTokens(
    access_token="access-1",
    renew_session_token="renew-1",
    access_expires_at=SERVER_TIME + ACCESS_TTL,
    refresh_expires_at=SERVER_TIME + REFRESH_TTL,
)
MISSING_PROFILE = UUID("0199bbbb-0000-7000-8000-000000000002")
NOW = 1_790_000_000.0
TOKEN_RESPONSE = token_response(
    "access-2", NOW + ACCESS_TTL, renew="renew-1", refresh_expires_at=NOW + REFRESH_TTL
)

ScriptedResponse = bytes | Exception | Callable[[], bytes]


def catalog_renaming(profile_id: UUID, new_id: UUID) -> bytes:
    """Return the recorded catalog with one profile under another id."""
    entries = []
    for raw in ProtoMessage.parse(PROFILES).get_all(1):
        assert isinstance(raw, bytes)
        entry = ProtoMessage.parse(raw)
        wrapper = entry.get_message(1)
        if wrapper is not None and wrapper.get_guid(1) == profile_id:
            raw = encode_bytes(1, encode_guid(1, new_id)) + encode_bytes(
                2, entry.get_bytes(2)
            )
        entries.append(encode_bytes(1, raw))
    return b"".join(entries)


def cloud_structure(
    *,
    wstoken: str = "ws-1",
    extra_location: bool = False,
    breezer_profile: UUID | None = PROFILE_4S,
    breezer_model: int = 0,
) -> bytes:
    """Return a structure with a 4S behind a BS310, and an unsupported device."""
    home = location(
        SID,
        rooms=(
            room(
                auto=auto_control(
                    enabled=False, speed_min=1, speed_max=5, co2_target=800
                )
            ),
        ),
        devices=(
            device(BREEZER, breezer_profile, model=breezer_model, parent_id=STATION),
            device(STATION, PROFILE_BS310, is_gateway=True),
            device("CLV0000001", PROFILE_CLEVER),
        ),
    )
    locations = [home]
    if extra_location:
        locations.append(
            location(
                "LOC0000002",
                location_id=SECOND_LOCATION_ID,
                rooms=(
                    room(
                        SECOND_ROOM_ID,
                        auto=auto_control(
                            enabled=False, speed_min=1, speed_max=5, co2_target=800
                        ),
                    ),
                ),
                devices=(device("BRZ0000002", PROFILE_4S, room_id=None),),
            )
        )
    return structure_response(*locations, wstoken=wstoken)


class FakeTransport:
    """gRPC calls answered from per-method queues (the last answer repeats).

    `now` is the server clock; tests move it. The default RenewAccess answer
    expires at SERVER_TIME + ACCESS_TTL whatever `now` is.
    """

    def __init__(self) -> None:
        """Answer profiles, structure and token renewals."""
        self.session = object()
        self.ssl_context = object()
        self.now = SERVER_TIME
        self.calls: list[tuple[str, str | None]] = []
        self.payloads: list[tuple[str, bytes]] = []
        self.location_ids: list[tuple[str, UUID | None]] = []
        self.answers: dict[str, list[bytes | Exception]] = {
            "GetDeviceProfiles": [PROFILES],
            "GetFullStructureLocations": [cloud_structure()],
            "SetAutoControlParams": [encode_varint(1, 1)],
            "RenewAccess": [token_response("access-2", SERVER_TIME + ACCESS_TTL)],
        }

    async def async_call(
        self,
        service: str,
        method: str,
        payload: bytes,
        token: str | None = None,
        *,
        location_id: UUID | None = None,
    ) -> bytes:
        """Record the call and answer it, yielding like real I/O."""
        self.calls.append((method, token))
        self.location_ids.append((method, location_id))
        self.payloads.append((method, payload))
        await asyncio.sleep(0)
        queue = self.answers[method]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def server_time(self) -> float:
        """Return the server clock."""
        return self.now

    def methods(self) -> list[str]:
        """Return the called methods in order."""
        return [method for method, _ in self.calls]


class ScriptedTransport:
    """TionTransport stand-in answering from one queue; `now` is the server clock."""

    def __init__(self, *responses: ScriptedResponse) -> None:
        """Queue the responses returned by successive calls."""
        self.responses = list(responses)
        self.calls: list[SimpleNamespace] = []
        self.now = NOW

    def server_time(self) -> float:
        """Return the fake server clock."""
        return self.now

    async def async_call(
        self, service: str, method: str, payload: bytes, token: str | None = None
    ) -> bytes:
        """Record the call and pop the next scripted response."""
        self.calls.append(
            SimpleNamespace(
                service=service,
                method=method,
                request=ProtoMessage.parse(payload),
                token=token,
            )
        )
        await asyncio.sleep(0)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response()
        return response


def _matches(pattern: str, subject: str) -> bool:
    pattern_parts, subject_parts = pattern.split("."), subject.split(".")
    for index, part in enumerate(pattern_parts):
        if part == ">":
            return len(subject_parts) > index
        if index >= len(subject_parts) or part not in ("*", subject_parts[index]):
            return False
    return len(pattern_parts) == len(subject_parts)


class FakeNats:
    """One fake NATS connection routed through the broker."""

    def __init__(self, broker: FakeBroker, kwargs: dict[str, Any]) -> None:
        """Remember how the cloud connected."""
        self.broker = broker
        self.kwargs = kwargs
        self.subscriptions: dict[str, tuple[str, Callable[[str, bytes], None]]] = {}
        self.published: list[tuple[str, bytes]] = []
        self.closed = False
        self.close_calls = 0

    async def async_subscribe(
        self, subject: str, callback: Callable[[str, bytes], None]
    ) -> str:
        """Register a subscription, yielding like real I/O."""
        await asyncio.sleep(0)
        sid = str(len(self.subscriptions) + len(self.published) + 1)
        while sid in self.subscriptions:
            sid += "x"
        self.subscriptions[sid] = (subject, callback)
        return sid

    async def async_unsubscribe(self, sid: str) -> None:
        """Drop a subscription, yielding like real I/O."""
        await asyncio.sleep(0)
        self.subscriptions.pop(sid)

    async def async_publish(self, subject: str, payload: bytes) -> None:
        """Hand the message to the simulated devices."""
        if self.closed:
            raise TionConnectionError("closed")
        self.published.append((subject, payload))
        self.broker.on_publish(self, subject, payload)

    async def async_close(self) -> None:
        """Close silently."""
        self.closed = True
        self.close_calls += 1

    def subjects(self) -> list[str]:
        """Return the subscribed subjects."""
        return sorted(subject for subject, _ in self.subscriptions.values())

    def request_ids(self, service: str, device_id: str = BREEZER) -> list[int]:
        """Return the ids of the queries (dps) or commands (dpu) sent to a device."""
        id_field = {"dps": 4, "dpu": 2}[service]
        return [
            ProtoMessage.parse(payload).get_int(id_field)
            for subject, payload in self.published
            if subject == f"hw.rx.{SID}.{service}.{device_id}"
        ]

    def report(self, *values: DPValue, command_id: int = 0) -> None:
        """Deliver a state report of the breezer, about a request of ours or not."""
        self.deliver(
            f"hw.tx.{SID}.dps.{BREEZER}",
            state_report(BREEZER, *values, command_id=command_id),
        )

    def answer(self, command_id: int, *values: DPValue) -> None:
        """Deliver the breezer's answer to a command."""
        self.deliver(f"hw.tx.{SID}.dpu.{BREEZER}", update_response(command_id, *values))

    def refuse(self, command_id: int) -> None:
        """Deliver the breezer's refusal of a command."""
        self.deliver(
            f"hw.tx.{SID}.dpu.{BREEZER}",
            update_response(command_id, success=False, error_code=5),
        )

    def deliver(self, subject: str, payload: bytes) -> None:
        """Deliver a message to matching subscriptions."""
        for pattern, callback in list(self.subscriptions.values()):
            if _matches(pattern, subject):
                callback(subject, payload)

    def drop(self, error: TionError) -> None:
        """Simulate the server dropping the connection."""
        self.closed = True
        self.kwargs["on_disconnect"](error)


class FakeBroker:
    """Simulated devices answering queries and commands."""

    def __init__(self) -> None:
        """Devices report a few recorded values."""
        self.connections: list[FakeNats] = []
        self.connect_errors: list[Exception] = []
        self.state: dict[str, tuple[DPValue, ...]] = {
            BREEZER: (
                DPValue(70, DPKind.BOOL, True),
                DPValue(130, DPKind.INT, 150),
                DPValue(140, DPKind.INT, 1),
            ),
            STATION: (DPValue(100, DPKind.INT, 244), DPValue(113, DPKind.INT, 405)),
        }
        self.silent: set[str] = set()
        self.command_error: tuple[int, str] | None = None
        self.answer_commands = True
        self.logins_lost = 0

    async def connect(self, session: object, **kwargs: Any) -> FakeNats:
        """Open a connection, or fail as scripted."""
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        connection = FakeNats(self, {"session": session, **kwargs})
        self.connections.append(connection)
        if self.logins_lost:
            # An eager reader can see the loss before the connect returns.
            self.logins_lost -= 1
            connection.drop(TionConnectionError("lost after login"))
        return connection

    @property
    def last(self) -> FakeNats:
        """Return the newest connection."""
        return self.connections[-1]

    def on_publish(self, connection: FakeNats, subject: str, payload: bytes) -> None:
        """Answer a query or a command like a device would."""
        _, _, sid, service, device_id = subject.split(".")
        message = ProtoMessage.parse(payload)
        if service == "dps" and device_id not in self.silent:
            connection.deliver(
                f"hw.tx.{sid}.dps.{device_id}",
                state_report(
                    device_id,
                    *self.state.get(device_id, ()),
                    command_id=message.get_int(4),
                ),
            )
        elif service == "dpu" and self.answer_commands:
            command_id = message.get_int(2)
            if self.command_error is not None:
                code, text = self.command_error
                answer = update_response(
                    command_id, success=False, error_code=code, error_message=text
                )
            else:
                values = [decode_dp_value(item) for item in message.get_messages(4)]
                answer = update_response(command_id, *values)
            connection.deliver(f"hw.tx.{sid}.dpu.{device_id}", answer)


class TaskRecorder:
    """A task factory that keeps every task it creates."""

    def __init__(self, create_task: TaskFactory) -> None:
        """Create the tasks with create_task."""
        self._create_task = create_task
        self.tasks: list[asyncio.Task[None]] = []

    def __call__(
        self, coro: Coroutine[Any, Any, None], name: str
    ) -> asyncio.Task[None]:
        """Create the task and keep it."""
        task = self._create_task(coro, name)
        self.tasks.append(task)
        return task
