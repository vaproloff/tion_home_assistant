"""TionCloud: the account's live state over gRPC and NATS, and its commands."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from functools import partial
import logging
import ssl
from typing import Any, Protocol
from uuid import UUID

from aiohttp import ClientSession

from .auth import RENEW_RETRY_INTERVAL, TionAuth, TionTokens
from .datapoints import (
    SERVICE_STATE,
    SERVICE_UPDATE,
    DPStateReport,
    DPUpdateResponse,
    DPValue,
    decode_state_report,
    decode_update_response,
    device_reports_subject,
    device_subject,
    encode_state_query,
    encode_update_request,
    location_events_subject,
    new_command_id,
    parse_device_subject,
    parse_location_event,
)
from .exceptions import (
    TionApiError,
    TionAuthError,
    TionCommandError,
    TionConnectionError,
    TionDeviceNotFoundError,
    TionDeviceTimeoutError,
    TionError,
    TionRoomAutoUnavailableError,
    TionSpeedLimitsError,
)
from .model import AutoControl, AutoControlAlgorithm, Device, Location, TionAccount
from .nats import DisconnectCallback, NatsConnection, TaskFactory, default_task_factory
from .profiles import METHOD_GET_PROFILES, SVC_PROFILES, DeviceProfile, decode_profiles
from .structure import (
    EVENT_AUTO_CONTROL_CHANGED,
    METHOD_GET_STRUCTURE,
    METHOD_SET_AUTO_CONTROL,
    SVC_LOCATION_READER,
    SVC_ROOM_WRITER,
    Structure,
    check_set_auto_control,
    decode_auto_control_changed,
    decode_structure,
    encode_set_auto_control,
)
from .transport import TionTransport
from .views import Breezer, DeviceCommand, Station, view

_LOGGER = logging.getLogger(__name__)

REPLY_TIMEOUT = 10.0
RECONNECT_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
STRUCTURE_REFRESH_DELAY = 5.0
# How many of our latest requests a late answer or report is recognized by.
SENT_COMMANDS_KEPT = 100
REQUESTS_KEPT = 200
NATS_USER_PREFIX = "mapp"


class Connector(Protocol):
    """Opens the live channel, as NatsConnection.async_connect does."""

    async def __call__(
        self,
        session: ClientSession,
        *,
        user: str,
        auth_token: str,
        on_disconnect: DisconnectCallback,
        ssl_context: ssl.SSLContext | bool,
        create_task: TaskFactory | None,
    ) -> NatsConnection:
        """Open an authenticated connection."""


def _call_listeners[*Ts](
    listeners: Iterable[Callable[[*Ts], None]], *args: *Ts
) -> None:
    for listener in list(listeners):
        try:
            listener(*args)
        except Exception:
            _LOGGER.exception("Error in a Tion cloud listener")


def _discard(future: asyncio.Future[Any]) -> None:
    """Cancel an unanswered reply, or mark a failed one as retrieved."""
    if not future.done():
        future.cancel()
    elif not future.cancelled():
        future.exception()


class TionCloud:
    """Live view of a Tion account and the commands that change it."""

    def __init__(
        self,
        transport: TionTransport,
        auth: TionAuth,
        *,
        create_task: TaskFactory | None = None,
        connect: Connector = NatsConnection.async_connect,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Bind the cloud to a transport and a logged-in session."""
        self._transport = transport
        self._auth = auth
        self._create_task = create_task or default_task_factory
        self._connect_nats = connect
        self._sleep = sleep
        self._profiles: dict[UUID, DeviceProfile] = {}
        self._profiles_retried: set[UUID] = set()
        self._locations: tuple[Location, ...] = ()
        self._wstoken = ""
        self._dps: dict[str, dict[int, DPValue]] = {}
        self._account = TionAccount()
        self._connection: NatsConnection | None = None
        self._attempt: object | None = None
        self._subscriptions: dict[str, list[str]] = {}
        self._pending_queries: dict[int, asyncio.Future[None]] = {}
        self._pending_commands: dict[int, asyncio.Future[DPUpdateResponse]] = {}
        # An answer that comes after its command timed out is still about our command.
        self._sent_commands: deque[int] = deque(maxlen=SENT_COMMANDS_KEPT)
        # Devices answer commands in order, but report a command or a poll seconds
        # later. How many answers had come when a request was sent or answered, and
        # which of them confirmed a datapoint last, tell a stale report.
        self._answers = 0
        self._as_of: dict[int, int] = {}
        self._confirmed: dict[tuple[str, int], int] = {}
        self._foreign_command_listeners: list[Callable[[Device], None]] = []
        self._listeners: list[Callable[[], None]] = []
        self._room_locks: dict[UUID, asyncio.Lock] = {}
        # Server time of the answer to our last auto mode write, per room.
        self._room_written_at: dict[UUID, float] = {}
        # Bumped on every change of a room's auto mode in the snapshot.
        self._room_auto_seq: dict[UUID, int] = {}
        # Serializes structure reloads with the subscription sync that follows.
        self._structure_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None
        self._structure_task: asyncio.Task[None] | None = None
        self._started = False
        self._renew_wakeup = asyncio.Event()
        self._unsub_tokens: Callable[[], None] | None = None

    @property
    def account(self) -> TionAccount:
        """Return the latest snapshot of the account."""
        return self._account

    @property
    def connected(self) -> bool:
        """Return True while the live channel is up."""
        return self._account.connected

    @property
    def auth_error(self) -> TionAuthError | None:
        """Return the remembered refusal or stale-streak error, None once renewed."""
        return self._auth.renew_error

    def add_foreign_command_listener(
        self, listener: Callable[[Device], None]
    ) -> Callable[[], None]:
        """Call listener when a device confirms a command from elsewhere, e.g. the app.

        It gets the device with nothing but the confirmed datapoints, possibly none,
        before the account takes them. Reports and polls are no such news: they may
        lag behind.
        """
        self._foreign_command_listeners.append(listener)
        return lambda: self._foreign_command_listeners.remove(listener)

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener after every change of the snapshot; returns unsubscribe."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def async_start(self) -> None:
        """Load profiles and structure, open the live channel, poll devices."""
        self._unsub_tokens = self._auth.add_update_listener(self._on_tokens)
        try:
            await self._load_profiles()
            await self._connect()
        except BaseException:
            await self.async_stop()
            raise
        self._started = True

    async def async_refresh(self) -> None:
        """Re-read the structure and poll every device again."""
        async with self._structure_lock:
            token = await self._auth.async_ensure_valid()
            try:
                await self._load_structure(token)
            except TionAuthError:
                await self._with_fresh_token(METHOD_GET_STRUCTURE, self._load_structure)
            if (connection := self._connection) is not None:
                await self._sync_subscriptions(connection)
        if self._connection is not None:
            await self._query_all()
        self._rebuild()

    async def async_stop(self) -> None:
        """Close the live channel, cancel background work and wait for it to end."""
        self._started = False
        if self._unsub_tokens is not None:
            self._unsub_tokens()
            self._unsub_tokens = None
        tasks = [
            task
            for task in (self._reconnect_task, self._structure_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        self._fail_pending(TionConnectionError("Tion cloud stopped"))
        self._attempt = None
        if (connection := self._connection) is not None:
            self._connection = None
            await connection.async_close()
        self._set_connected(False)
        if tasks:
            await asyncio.wait(tasks)

    async def async_command(self, command: DeviceCommand) -> None:
        """Send datapoint values to a device and wait for its answer."""
        device = self._account.device(command.device_id)
        location = self._account.location_of(device) if device is not None else None
        if location is None:
            raise TionDeviceNotFoundError("Device is not in the account")
        if (connection := self._connection) is None:
            raise TionConnectionError("Tion live channel is not connected")
        command_id = new_command_id()
        future: asyncio.Future[DPUpdateResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending_commands[command_id] = future
        self._sent_commands.append(command_id)
        self._remember_as_of(command_id)
        try:
            await connection.async_publish(
                device_subject(location.sid, SERVICE_UPDATE, command.device_id),
                encode_update_request(
                    command_id, int(self._transport.server_time()), command.values
                ),
            )
            async with asyncio.timeout(REPLY_TIMEOUT):
                response = await future
        except TimeoutError as err:
            raise TionDeviceTimeoutError("Device did not answer the command") from err
        finally:
            self._pending_commands.pop(command_id, None)
            _discard(future)
        if not response.success:
            raise TionCommandError(response.error_code, response.error_message)

    async def async_set_auto_control(
        self,
        room_id: UUID,
        *,
        enabled: bool | None = None,
        speed_min: int | None = None,
        speed_max: int | None = None,
        co2_target: int | None = None,
    ) -> None:
        """Change a room's auto mode; unset fields keep their current values."""
        changes: dict[str, Any] = {
            name: value
            for name, value in (
                ("enabled", enabled),
                ("speed_min", speed_min),
                ("speed_max", speed_max),
                ("co2_target", co2_target),
            )
            if value is not None
        }
        async with self._room_locks.setdefault(room_id, asyncio.Lock()):
            location = self._account.location_of_room(room_id)
            if location is None or (room := self._account.room(room_id)) is None:
                raise TionRoomAutoUnavailableError("Room is not in the account")
            if (current := room.configured_auto) is not None:
                if current.algorithm not in AutoControlAlgorithm:
                    current = replace(current, algorithm=AutoControlAlgorithm.AVERAGE)
                auto = replace(current, **changes)
            elif len(changes) == 4:
                auto = AutoControl(**changes)
            else:
                raise TionRoomAutoUnavailableError(
                    "Room has no auto mode; pass every field"
                )
            if auto.speed_min > auto.speed_max:
                raise TionSpeedLimitsError("speed_min must not exceed speed_max")
            check_set_auto_control(
                await self._call(
                    SVC_ROOM_WRITER,
                    METHOD_SET_AUTO_CONTROL,
                    encode_set_auto_control(room_id, auto),
                    location_id=location.id,
                )
            )
            self._room_written_at[room_id] = self._transport.server_time()
            self._update_room(room_id, lambda _: auto)

    async def _call(
        self,
        service: str,
        method: str,
        payload: bytes = b"",
        *,
        location_id: UUID | None = None,
    ) -> bytes:
        """Call an RPC, renewing the access token once if the server rejects it."""
        token = await self._auth.async_ensure_valid()
        try:
            return await self._transport.async_call(
                service, method, payload, token, location_id=location_id
            )
        except TionAuthError:
            return await self._with_fresh_token(
                method,
                lambda fresh: self._transport.async_call(
                    service, method, payload, fresh, location_id=location_id
                ),
            )

    async def _with_fresh_token[T](
        self, what: str, call: Callable[[str], Awaitable[T]]
    ) -> T:
        """Renew the access token and retry; a refusal then is a server fault."""
        token = (await self._auth.async_renew_access()).access_token
        try:
            return await call(token)
        except TionAuthError as err:
            raise TionConnectionError(f"{what}: fresh token rejected: {err}") from err

    async def _load_profiles(self) -> None:
        self._profiles = decode_profiles(
            await self._call(SVC_PROFILES, METHOD_GET_PROFILES)
        )

    async def _load_structure(self, token: str) -> None:
        """Read the structure with this token; the wstoken is bound to it."""
        auto_seq = dict(self._room_auto_seq)
        structure = await self._read_structure(token)
        unknown = structure.profile_ids() - self._profiles.keys()
        # One catalog reload per unknown profile;
        # then the device keeps its model's profile, if any.
        if fresh := unknown - self._profiles_retried:
            await self._load_profiles()
            self._profiles_retried |= unknown
            structure = await self._read_structure(token)
            self._log_model_matches(structure, fresh)
        self._locations = self._keep_newer_autos(structure.locations, auto_seq)
        self._wstoken = structure.wstoken

    def _log_model_matches(self, structure: Structure, references: set[UUID]) -> None:
        """Log each device of the new references that got its model's profile."""
        for location in structure.locations:
            for device in location.devices:
                if (
                    device.profile_id in references
                    and device.profile_id not in self._profiles
                    and (profile := device.profile) is not None
                ):
                    _LOGGER.debug(
                        "Device %s references profile %s missing from the catalog; "
                        "using %s (%s) by its model",
                        device.id,
                        device.profile_id,
                        profile.product_id,
                        profile.profile_id,
                    )

    def _keep_newer_autos(
        self, locations: tuple[Location, ...], auto_seq: dict[UUID, int]
    ) -> tuple[Location, ...]:
        """Keep the auto mode of rooms that changed while the structure was read."""
        changed = {
            room_id
            for room_id, seq in self._room_auto_seq.items()
            if auto_seq.get(room_id) != seq
        }
        if not changed:
            return locations
        current = {
            room.id: room.auto
            for location in self._locations
            for room in location.rooms
        }
        return tuple(
            replace(
                location,
                rooms=tuple(
                    replace(room, auto=current[room.id])
                    if room.id in changed and room.id in current
                    else room
                    for room in location.rooms
                ),
            )
            for location in locations
        )

    async def _read_structure(self, token: str) -> Structure:
        payload = await self._transport.async_call(
            SVC_LOCATION_READER, METHOD_GET_STRUCTURE, b"", token
        )
        return decode_structure(payload, self._profiles)

    async def _connect(self) -> None:
        """Open the live channel, renewing the access token once if refused."""
        attempt = object()
        async with self._structure_lock:
            try:
                connection = await self._open_channel(
                    attempt, await self._auth.async_ensure_valid()
                )
            except TionAuthError:
                connection = await self._with_fresh_token(
                    "Live channel", partial(self._open_channel, attempt)
                )
            self._connection = connection
            self._attempt = attempt
            self._subscriptions = {}
            try:
                await self._sync_subscriptions(connection)
            except BaseException:
                await self._abandon(connection)
                raise
        try:
            await self._poll_connecting(connection)
        except BaseException:
            await self._abandon(connection)
            raise
        self._set_connected(True)

    async def _poll_connecting(self, connection: NatsConnection) -> None:
        await self._query_all()
        # An eager reader can lose the connection before async_connect returns,
        # when its disconnect report still looks stale.
        if self._connection is not connection or connection.closed:
            raise TionConnectionError("Live channel lost while connecting")

    async def _abandon(self, connection: NatsConnection) -> None:
        """Forget and close a connection whose setup failed."""
        if self._connection is connection:
            self._connection = None
            self._attempt = None
            self._subscriptions = {}
            self._fail_pending(TionConnectionError("Live channel closed"))
        await connection.async_close()

    async def _open_channel(self, attempt: object, token: str) -> NatsConnection:
        await self._load_structure(token)
        return await self._connect_nats(
            self._transport.session,
            user=NATS_USER_PREFIX + self._auth.device_key.key_id(),
            auth_token=f"{token}:{self._wstoken}",
            on_disconnect=partial(self._on_disconnect, attempt),
            ssl_context=self._transport.ssl_context,
            create_task=self._create_task,
        )

    async def _sync_subscriptions(self, connection: NatsConnection) -> None:
        """Subscribe to new locations and drop vanished ones."""
        # A disconnect replaces the dict; keep working on this connection's one.
        subscriptions = self._subscriptions
        wanted = {location.sid for location in self._locations}
        for sid in set(subscriptions) - wanted:
            for subscription in subscriptions.pop(sid):
                await connection.async_unsubscribe(subscription)
        for sid in wanted - set(subscriptions):
            subscriptions[sid] = [
                await connection.async_subscribe(
                    device_reports_subject(sid), self._on_device_message
                ),
                await connection.async_subscribe(
                    location_events_subject(sid), self._on_location_event
                ),
            ]

    async def _query_all(self) -> None:
        await asyncio.gather(
            *(
                self._query(location, device_view)
                for location in self._locations
                for device in location.devices
                if (device_view := view(device)) is not None
            )
        )

    async def _query(self, location: Location, device_view: Breezer | Station) -> None:
        """Ask a device for its datapoints; silence is not an error."""
        if (connection := self._connection) is None:
            return
        command_id = new_command_id()
        future = asyncio.get_running_loop().create_future()
        self._pending_queries[command_id] = future
        self._remember_as_of(command_id)
        try:
            await connection.async_publish(
                device_subject(location.sid, SERVICE_STATE, device_view.id),
                encode_state_query(device_view.query_dp_ids(), command_id),
            )
            async with asyncio.timeout(REPLY_TIMEOUT):
                await future
        except TimeoutError:
            _LOGGER.debug("Device %s did not answer the state query", device_view.id)
        finally:
            self._pending_queries.pop(command_id, None)
            _discard(future)

    def _on_device_message(self, subject: str, payload: bytes) -> None:
        if (parsed := parse_device_subject(subject)) is None:
            return
        _, service, device_id = parsed
        try:
            if service == SERVICE_STATE:
                report = decode_state_report(payload)
                self._merge(device_id, self._fresh(device_id, report))
                self._resolve(self._pending_queries, report.original_command_id, None)
            elif service == SERVICE_UPDATE:
                response = decode_update_response(payload)
                if response.success:
                    if response.original_command_id not in self._sent_commands:
                        self._notify_foreign_command(device_id, response.dps)
                    self._answers += 1
                    self._remember_as_of(response.original_command_id)
                    for value in response.dps:
                        self._confirmed[device_id, value.dp_id] = self._answers
                    self._merge(device_id, response.dps)
                self._resolve(
                    self._pending_commands, response.original_command_id, response
                )
            else:
                _LOGGER.debug("Ignoring %s message from %s", service, device_id)
        except TionApiError as err:
            _LOGGER.warning("Skipping malformed message on %s: %s", subject, err)

    def _remember_as_of(self, request_id: int) -> None:
        if not request_id:
            return
        self._as_of[request_id] = self._answers
        if len(self._as_of) > REQUESTS_KEPT:
            del self._as_of[next(iter(self._as_of))]

    def _fresh(self, device_id: str, report: DPStateReport) -> tuple[DPValue, ...]:
        """Drop the values that a later answer has already replaced."""
        as_of = self._as_of.get(report.original_command_id, self._answers)
        return tuple(
            value
            for value in report.dps
            if self._confirmed.get((device_id, value.dp_id), 0) <= as_of
        )

    def _on_location_event(self, subject: str, payload: bytes) -> None:
        if (parsed := parse_location_event(subject)) is None:
            return
        _, event = parsed
        if event != EVENT_AUTO_CONTROL_CHANGED:
            self._schedule_structure_refresh()
            return
        try:
            change = decode_auto_control_changed(payload)
        except TionApiError as err:
            _LOGGER.warning("Skipping malformed %s: %s", event, err)
            return
        written_at = self._room_written_at.get(change.room_id)
        if (
            change.occurred_at is not None
            and written_at is not None
            and change.occurred_at < written_at
        ):
            # Our later full-set write already replaced what this event reports.
            _LOGGER.debug("Skipping %s older than our last write", event)
            return
        self._update_room(change.room_id, change.apply)

    @staticmethod
    def _resolve(pending: dict[int, asyncio.Future[Any]], key: int, value: Any) -> None:
        if (future := pending.get(key)) is not None and not future.done():
            future.set_result(value)

    def _merge(self, device_id: str, values: tuple[DPValue, ...]) -> None:
        """Apply reported values in arrival order (NATS keeps it per publisher)."""
        if not values:
            return
        current = self._dps.setdefault(device_id, {})
        for value in values:
            current[value.dp_id] = value
        self._rebuild()

    def _update_room(
        self,
        room_id: UUID,
        update: Callable[[AutoControl | None], AutoControl | None],
    ) -> None:
        """Replace the room's auto mode with update(current auto mode)."""
        self._room_auto_seq[room_id] = self._room_auto_seq.get(room_id, 0) + 1
        self._locations = tuple(
            replace(
                location,
                rooms=tuple(
                    replace(room, auto=update(room.auto))
                    if room.id == room_id
                    else room
                    for room in location.rooms
                ),
            )
            for location in self._locations
        )
        self._rebuild()

    def _schedule_structure_refresh(self) -> None:
        if self._structure_task is not None and not self._structure_task.done():
            return
        self._structure_task = self._create_task(
            self._refresh_structure_later(), "tion_cloud_structure"
        )

    async def _refresh_structure_later(self) -> None:
        await self._sleep(STRUCTURE_REFRESH_DELAY)
        try:
            await self.async_refresh()
        except TionError as err:
            _LOGGER.debug("Structure refresh after a location event failed: %s", err)

    def _on_disconnect(self, attempt: object, error: TionError) -> None:
        if attempt is not self._attempt:
            _LOGGER.debug("Ignoring a stale live channel disconnect: %s", error)
            return
        _LOGGER.debug("Tion live channel lost: %s", error)
        self._connection = None
        self._attempt = None
        self._subscriptions = {}
        self._fail_pending(TionConnectionError(f"Live channel lost: {error}"))
        self._set_connected(False)
        # Before a successful start the caller sees the error instead.
        if not self._started or (
            self._reconnect_task is not None and not self._reconnect_task.done()
        ):
            return
        self._reconnect_task = self._create_task(
            self._reconnect(), "tion_cloud_reconnect"
        )

    async def _reconnect(self) -> None:
        attempt = 0
        while self._started:
            await self._sleep(RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)])
            try:
                await self._connect()
            except TionAuthError as err:
                _LOGGER.debug("Reconnect paused, the session cannot renew: %s", err)
                self._notify()
                await self._wait_renew_retry()
                attempt = 0
            except TionError as err:
                _LOGGER.debug("Reconnect attempt %s failed: %s", attempt + 1, err)
                # With the channel down, refresh is otherwise the only way
                # listeners see auth_error.
                if self.auth_error is not None:
                    self._notify()
                attempt += 1
            except Exception:
                _LOGGER.exception(
                    "Unexpected error in reconnect attempt %s", attempt + 1
                )
                attempt += 1
            else:
                return

    async def _wait_renew_retry(self) -> None:
        """Wait out the renewal retry interval, or until the tokens are renewed."""

        async def sleep() -> None:
            await self._sleep(RENEW_RETRY_INTERVAL)

        async def wakeup() -> None:
            await self._renew_wakeup.wait()

        self._renew_wakeup.clear()
        waiters = [
            self._create_task(sleep(), "tion_cloud_renew_retry"),
            self._create_task(wakeup(), "tion_cloud_renew_wakeup"),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    def _on_tokens(self, tokens: TionTokens) -> None:
        self._renew_wakeup.set()
        self._notify()

    def _fail_pending(self, error: TionError) -> None:
        for pending in (self._pending_queries, self._pending_commands):
            for future in pending.values():
                if not future.done():
                    future.set_exception(error)
            pending.clear()

    def _set_connected(self, connected: bool) -> None:
        if self._account.connected != connected:
            self._rebuild(connected=connected)

    def _rebuild(self, *, connected: bool | None = None) -> None:
        locations = tuple(
            replace(
                location,
                devices=tuple(
                    replace(device, dps=dict(self._dps.get(device.id, {})))
                    for device in location.devices
                ),
            )
            for location in self._locations
        )
        self._account = TionAccount(
            locations,
            self._account.connected if connected is None else connected,
        )
        self._notify()

    def _notify(self) -> None:
        _call_listeners(self._listeners)

    def _notify_foreign_command(
        self, device_id: str, values: tuple[DPValue, ...]
    ) -> None:
        if (device := self._account.device(device_id)) is not None:
            confirmed = replace(device, dps={value.dp_id: value for value in values})
            _call_listeners(self._foreign_command_listeners, confirmed)
