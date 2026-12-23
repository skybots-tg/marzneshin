import asyncio
import atexit
import logging
import ssl
import tempfile
import time
from collections import deque

from grpclib import GRPCError
from grpclib.client import Channel
from grpclib.exceptions import StreamTerminatedError

from .base import MarzNodeBase
from .database import MarzNodeDB
from .update_buffer import PendingUserUpdates
from .marznode_grpc import MarzServiceStub
from .marznode_pb2 import (
    UserData,
    UsersData,
    Empty,
    User,
    Inbound,
    BackendConfig,
    BackendLogsRequest,
    Backend,
    RestartBackendRequest,
    BackendStats,
    UserDevicesRequest,
    UserDevicesHistory,
    AllUsersDevices,
    SystemStats,
    UsersDigest,
)
from ..models.node import NodeStatus

logger = logging.getLogger(__name__)


def string_to_temp_file(content: str):
    file = tempfile.NamedTemporaryFile(mode="w+t")
    file.write(content)
    file.flush()
    return file


def _root_cause(exc: BaseException) -> BaseException:
    """Walk ``__context__`` / ``__cause__`` to find the most informative
    underlying exception.

    grpclib has a known cosmetic bug: when the remote side abruptly tears
    down the H2 stream (``StreamTerminatedError: Connection lost``), the
    ``async with stream`` ``__aexit__`` calls ``Stream.reset_nowait()``,
    which in turn does ``self._transport.write(...)`` on an already
    half-closed SSL transport. asyncio's ``_SSLProtocolTransport.write``
    then dereferences ``self._ssl_protocol`` (already nulled by a prior
    ``close()``) and raises::

        AttributeError: 'NoneType' object has no attribute '_write_appdata'

    That AttributeError gets re-raised on top of the *real* cause, which
    Python preserves in ``__context__`` / ``__cause__``. This helper
    digs that real cause out so we can log
    ``StreamTerminatedError: Connection lost`` (= node killed the stream)
    instead of the misleading ``_write_appdata`` noise.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    best: BaseException = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        # Prefer anything that isn't the spurious AttributeError or a
        # generic CancelledError.
        if not isinstance(cur, (AttributeError, asyncio.CancelledError)):
            best = cur
        cur = cur.__cause__ or cur.__context__
    return best


def _is_spurious_appdata_error(exc: BaseException) -> bool:
    """True iff ``exc`` is the cosmetic ``_write_appdata`` AttributeError
    raised by grpclib/asyncio on a torn-down SSL transport."""
    return (
        isinstance(exc, AttributeError)
        and "_write_appdata" in str(exc)
    )


def _was_cancelled(exc: BaseException) -> bool:
    """True iff a CancelledError is somewhere under ``exc``.

    The spurious ``_write_appdata`` AttributeError above is raised by
    ``__aexit__`` *while* another exception is unwinding, and it replaces it.
    When that other exception is the CancelledError from
    ``_streaming_task.cancel()`` — every reconnect does this — the
    ``except asyncio.CancelledError`` branch never sees it, and an ordinary
    reconnect gets logged as an unexpected error with a full traceback.
    ``_root_cause`` deliberately skips CancelledError, so the chain is walked
    here separately.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, asyncio.CancelledError):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# A node that just blipped deserves a prompt retry; one that has been gone for
# days does not. Nodes 13, 24 and 33 were dead for weeks and wrote 34,503 log
# lines between them in 48 hours -- one connect attempt, one status write and one
# warning every fifteen seconds each. That is not a diagnosis, it is a place for
# real errors to hide. The streak resets the moment a node answers, so a healthy
# fleet keeps the old cadence.
RECONNECT_BASE_SEC = 10
RECONNECT_MAX_SEC = 300
# marznode keeps its users in memory, so a node that comes back lets nobody in
# until we are back too. For about the first hour the wait stays short; past
# that it is not a reboot any more.
RECONNECT_SOON_SEC = 60
RECONNECT_SOON_TRIES = 60
# Past the first few attempts, one line in this many stays at warning level so a
# permanent outage remains visible in the log without flooding it.
RECONNECT_QUIET_EVERY = 20

# An established TCP connection proves nothing: a node that lost power leaves it
# open on our side, and node 14 was "healthy" through thirteen minutes of being
# switched off (21.12.2026). So ask it something small. Two misses in a row, not
# one: a single stall on a Russian leg is weather.
PING_EVERY_SEC = 30
PING_TIMEOUT_SEC = 10
PING_MISSES = 2
# Full lists sent in a row while changes keep landing in the middle of them.
SYNC_PASSES = 3


class MarzNodeGRPCLIB(MarzNodeBase, MarzNodeDB):
    def __init__(
        self,
        node_id: int,
        address: str,
        port: int,
        ssl_key: str,
        ssl_cert: str,
        usage_coefficient: int = 1,
        start_delay: float = 0.0,
    ):
        self.id = node_id
        # Задержка первого коннекта. Весь парк поднимается одной секундой, и
        # каждая нода при первой сверке тянет из БД свой полный список юзеров
        # — двадцать пять таких запросов разом упираются в семафор ровно
        # тогда, когда панель после рестарта разгребает наплыв подписок.
        # Ручное пересоздание ноды задержки не получает: там ждать нечего.
        self._start_delay = start_delay
        self._address = address
        self._port = port

        self._key_file = string_to_temp_file(ssl_key)
        self._cert_file = string_to_temp_file(ssl_cert)

        ctx = ssl.create_default_context()
        ctx.load_cert_chain(self._cert_file.name, self._key_file.name)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        self._channel = Channel(self._address, self._port, ssl=ctx)
        self._stub = MarzServiceStub(self._channel)
        self._connect_fail_streak = 0
        self._monitor_task = asyncio.create_task(self._monitor_channel())
        self._streaming_task = None

        self._pending_updates = PendingUserUpdates(node_id)
        self.synced = False
        # The connection the users were last sent over. A different one means
        # the node may have restarted, and a restarted node is empty.
        self._synced_protocol = None
        self._update_missed = False
        self._last_ping = 0.0
        self._ping_misses = 0
        self.usage_coefficient = usage_coefficient
        # Ring buffer of recent sync/runtime errors. Drives the AI tool
        # `get_node_recent_errors` so the agent can see *why* the node
        # is detached without grepping container logs (which are not
        # available from inside the panel process).
        self.recent_errors: deque = deque(maxlen=50)
        atexit.register(self._channel.close)

    def _record_error(self, kind: str, message: str) -> None:
        """Append a structured error event to the ring buffer.

        `kind` is a short tag like ``"sync"``, ``"connect"``, ``"ssl"``,
        ``"restart"``, ``"resync"``. The agent reads `kind` to bucket
        repeating failures and tell e.g. an mTLS reset apart from a
        SQL statement timeout that masquerades as a sync failure.
        """
        try:
            self.recent_errors.append({
                "ts": time.time(),
                "kind": kind,
                "message": message,
            })
        except Exception:
            # Diagnostics must never break sync — swallow anything weird
            # (e.g. deque mutated during iteration).
            pass

    async def stop(self):
        self._monitor_task.cancel()
        if self._streaming_task:
            self._streaming_task.cancel()
        for task in (self._monitor_task, self._streaming_task):
            if task:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._channel.close()

    def _force_close_channel(self) -> None:
        """Drop the underlying H2 protocol/SSL transport so the next
        ``__connect__`` call creates a fresh connection.

        Background: when the SSL transport gets torn down by asyncio
        (e.g. node restart, abrupt TCP RST, or a timeout) the
        ``_SSLProtocolTransport`` instance may have its ``_ssl_protocol``
        attribute nulled, while ``H2Protocol.connection_lost`` is never
        called. From grpclib's point of view ``Channel._connected`` then
        keeps returning ``True`` (the cached ``handler.connection_lost``
        flag stays ``False``), so ``__connect__`` short-circuits and
        every subsequent RPC tries to write through the dead transport,
        producing::

            AttributeError: 'NoneType' object has no attribute '_write_appdata'

        Calling ``Channel.close()`` clears ``_protocol``, which forces
        ``_connected -> False`` and lets the monitor loop reconnect on
        the next iteration.
        """
        try:
            self._channel.close()
        except Exception:
            logger.exception(
                "Node %i: error while force-closing channel", self.id
            )

    def _note_connect_failure(self, error_msg: str) -> None:
        """Count a failed reconnect and decide whether it earns a log line."""
        self._connect_fail_streak += 1
        n = self._connect_fail_streak
        line = "Node %i: %s (attempt %d)"
        if n <= 3 or n % RECONNECT_QUIET_EVERY == 0:
            logger.warning(line, self.id, error_msg, n)
        else:
            logger.debug(line, self.id, error_msg, n)

    def _reconnect_delay(self) -> float:
        """How long to wait before trying this node again."""
        n = self._connect_fail_streak
        if n <= 0:
            return RECONNECT_BASE_SEC
        ceiling = (RECONNECT_SOON_SEC if n <= RECONNECT_SOON_TRIES
                   else RECONNECT_MAX_SEC)
        return min(RECONNECT_BASE_SEC * 2 ** min(n - 1, 8), ceiling)

    async def _drop_stream(self) -> None:
        """Stop the update stream and wait for it: its ``finally`` clears
        ``synced`` and the buffer, which must not happen after the next sync."""
        task, self._streaming_task = self._streaming_task, None
        if task and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=5)

    async def _answers(self) -> bool:
        """Whether a marznode is still there behind the connection."""
        now = time.monotonic()
        if now - self._last_ping < PING_EVERY_SEC:
            return True
        self._last_ping = now
        try:
            await asyncio.wait_for(
                self._stub.GetUsersDigest(Empty()), PING_TIMEOUT_SEC
            )
        except GRPCError:
            pass  # an old marznode without this call, but it did answer
        except asyncio.TimeoutError:
            self._ping_misses += 1
            return self._ping_misses < PING_MISSES
        except Exception as e:  # the connection fell apart under the call
            logger.info("Node %i: ping failed: %s", self.id, _root_cause(e))
            return False
        self._ping_misses = 0
        return True

    async def _check_synced(self, protocol) -> None:
        """Take ``synced`` back if it no longer describes the node.

        Any RPC reopens a lost connection by itself, so a node that restarts
        between two turns of the loop never fails a connect: from here it looks
        connected and synced all along, while it is up with no users at all.
        """
        if protocol is not self._synced_protocol:
            logger.info(
                "Node %i: connection was replaced, sending the users again",
                self.id,
            )
        elif await self._answers():
            return
        else:
            error_msg = (
                f"no answer from {self._address}:{self._port} "
                "on an open connection"
            )
            logger.warning("Node %i: %s", self.id, error_msg)
            self._record_error("ping", error_msg)
            await self._set_unhealthy(error_msg)
            self._force_close_channel()
        self._ping_misses = 0
        await self._drop_stream()
        self.synced = False

    async def _monitor_channel(self):
        if self._start_delay:
            await asyncio.sleep(self._start_delay)
        while state := self._channel._state:
            logger.debug("node %i channel state: %s", self.id, state.value)
            try:
                protocol = await asyncio.wait_for(
                    self._channel.__connect__(), timeout=5
                )
            except asyncio.TimeoutError:
                error_msg = f"connection timeout (5s) to {self._address}:{self._port}"
                self._note_connect_failure(error_msg)
                self._record_error("connect", error_msg)
                await self._set_unhealthy(error_msg)
                self.synced = False
                if self._streaming_task:
                    self._streaming_task.cancel()
            except ssl.SSLError as e:
                error_msg = f"SSL error: {e}"
                self._note_connect_failure(error_msg)
                self._record_error("ssl", error_msg)
                await self._set_unhealthy(error_msg)
                self.synced = False
                if self._streaming_task:
                    self._streaming_task.cancel()
            except ConnectionRefusedError:
                error_msg = f"connection refused by {self._address}:{self._port}"
                self._note_connect_failure(error_msg)
                self._record_error("connect", error_msg)
                await self._set_unhealthy(error_msg)
                self.synced = False
                if self._streaming_task:
                    self._streaming_task.cancel()
            except OSError as e:
                error_msg = f"network error: {e}"
                self._note_connect_failure(error_msg)
                self._record_error("network", error_msg)
                await self._set_unhealthy(error_msg)
                self.synced = False
                if self._streaming_task:
                    self._streaming_task.cancel()
            except Exception as e:
                error_msg = f"{type(e).__name__}: {e}"
                logger.warning("Node %i connection failed: %s", self.id, error_msg)
                self._record_error("connect", error_msg)
                await self._set_unhealthy(error_msg)
                self.synced = False
                if self._streaming_task:
                    self._streaming_task.cancel()
            else:
                if self.synced:
                    await self._check_synced(protocol)
                    if not self.synced:
                        continue  # connect anew first: this one may be gone
                if not self.synced:
                    try:
                        await self._sync()
                    except Exception as e:
                        # Unwrap the spurious AttributeError(_write_appdata)
                        # noise so the operator sees the real reason
                        # (typically ``StreamTerminatedError: Connection
                        # lost`` = node killed the gRPC stream right after
                        # accepting our TLS handshake — usually means the
                        # marznode service on the node is misconfigured /
                        # crashing on the first RPC, not a panel issue).
                        real = _root_cause(e)
                        if _is_spurious_appdata_error(e) and real is not e:
                            error_msg = (
                                f"sync failed: {type(real).__name__}: "
                                f"{real} (node likely rejected the RPC; "
                                "check marznode logs on that node)"
                            )
                        else:
                            error_msg = (
                                f"sync failed: {type(e).__name__}: {e}"
                            )
                        self._note_connect_failure(error_msg)
                        self._record_error("sync", error_msg)
                        await self._set_unhealthy(error_msg)
                        # Drop the protocol so the next iteration starts
                        # from a fresh SSL transport. Even with the
                        # underlying-cause unwrapping above, we still
                        # want a clean reconnect because grpclib's
                        # ``__aexit__`` may have left the channel in a
                        # half-broken state.
                        self._force_close_channel()
                    else:
                        # Taken before the sync: had it been replaced midway,
                        # the next turn will see that and send everything again.
                        self._synced_protocol = protocol
                        self._last_ping = time.monotonic()
                        self._streaming_task = asyncio.create_task(
                            self._stream_user_updates()
                        )
                        await asyncio.to_thread(self.set_status, NodeStatus.healthy)
                        if self._connect_fail_streak:
                            logger.info(
                                "Node %i: back after %d failed attempt(s)",
                                self.id, self._connect_fail_streak,
                            )
                        self._connect_fail_streak = 0
                        logger.info("Connected to node %i", self.id)
            await asyncio.sleep(self._reconnect_delay())

    async def _stream_user_updates(self):
        try:
            async with self._stub.SyncUsers.open() as stream:
                logger.debug("opened the stream")
                while True:
                    user_update = await self._pending_updates.pop()
                    logger.debug("got something from queue")
                    user = user_update["user"]

                    user_proto = User(
                        id=user.id,
                        username=user.username,
                        key=user.key,
                    )
                    device_limit = user_update.get("device_limit")
                    if device_limit is not None:
                        user_proto.device_limit = device_limit
                        try:
                            user_proto.enforce_device_limit = True
                        except (ValueError, AttributeError):
                            # Поле появилось в proto позже некоторых образов; без
                            # защиты присваивание рвёт весь стрим обновлений.
                            pass
                    fingerprints = user_update.get("allowed_fingerprints")
                    if fingerprints:
                        user_proto.allowed_fingerprints.extend(fingerprints)

                    await stream.send_message(
                        UserData(
                            user=user_proto,
                            inbounds=[
                                Inbound(tag=t) for t in user_update["inbounds"]
                            ],
                        )
                    )
        except asyncio.CancelledError:
            raise
        except (OSError, ConnectionError, GRPCError, StreamTerminatedError) as e:
            logger.info("node %i detached: %s", self.id, e)
        except Exception as e:
            if _is_spurious_appdata_error(e) and _was_cancelled(e):
                # Обычная отмена стрима при переподключении, надетая на
                # косметическую ошибку grpclib. Задача должна кончиться
                # отменой, а не «неожиданной ошибкой» с трейсбеком.
                logger.debug(
                    "node %i: стрим отменён при переподключении", self.id
                )
                raise asyncio.CancelledError from None
            # Catch-all so a transient internal error (e.g. AttributeError
            # from grpclib/h2 on a torn-down channel) does not silently
            # kill the streaming task and leave self.synced=True forever,
            # which would strand every later update in the pending buffer.
            logger.exception(
                "node %i: unexpected error in _stream_user_updates", self.id
            )
            # Same rationale as in _monitor_channel: a stale SSL
            # transport will keep raising ``_write_appdata`` on every
            # subsequent stream.send_message; force-recreate the
            # underlying H2 protocol so the next reconnect is healthy.
            self._force_close_channel()
        finally:
            self.synced = False
            self._pending_updates.clear()

    async def update_user(
        self,
        user,
        inbounds: set[str] | None = None,
        device_limit: int | None = None,
        allowed_fingerprints: list[str] | None = None
    ):
        if inbounds is None:
            inbounds = set()
        if allowed_fingerprints is None:
            allowed_fingerprints = []

        # With no live stream there is nothing to hand the update to, and
        # buffering it would only grow a backlog describing a node state
        # that the reconnect path rebuilds from scratch anyway. Drop it with
        # a clear log; ``_sync`` replays the full user list on reconnect.
        streaming_alive = (
            self._streaming_task is not None and not self._streaming_task.done()
        )
        payload = {
            "user": user,
            "inbounds": inbounds,
            "device_limit": device_limit,
            "allowed_fingerprints": allowed_fingerprints,
        }
        if not streaming_alive or not self.synced:
            self._update_missed = True
            logger.warning(
                "Node %i: dropping user update (streaming alive=%s, "
                "synced=%s) for user id=%s",
                self.id,
                streaming_alive,
                self.synced,
                getattr(user, "id", "?"),
            )
            return

        self._pending_updates.push(payload)

    async def _repopulate_users(self, users_data: list[dict]) -> None:
        updates = []
        for u in users_data:
            user_proto = User(
                id=u["id"],
                username=u["username"],
                key=u["key"],
            )
            device_limit = u.get("device_limit")
            if device_limit is not None:
                user_proto.device_limit = device_limit
                try:
                    user_proto.enforce_device_limit = True
                except (ValueError, AttributeError):
                    # Поле появилось в proto позже некоторых образов; без
                    # защиты присваивание рвёт весь стрим обновлений.
                    pass
            fingerprints = u.get("allowed_fingerprints")
            if fingerprints:
                user_proto.allowed_fingerprints.extend(fingerprints)

            updates.append(
                UserData(
                    user=user_proto,
                    inbounds=[Inbound(tag=t) for t in u["inbounds"]],
                )
            )

        try:
            await self._stub.RepopulateUsers(UsersData(users_data=updates))
        except GRPCError as e:
            # Handle EmailExistsError gracefully - if user already exists,
            # it's not a critical error during repopulation
            # Check both message and details for "already exists" pattern
            error_text = ""
            if e.message:
                error_text += e.message.lower()
            if e.details:
                error_text += " " + str(e.details).lower()
            
            if e.status == 2 and ("already exists" in error_text or "emailexistserror" in error_text):
                logger.warning(
                    "Node %i: Some users already exist during repopulation (this is expected): %s",
                    self.id, e.message or str(e.details) or "User already exists"
                )
                # Don't raise - this is not a critical error
                return
            # Re-raise other GRPC errors
            raise

    async def fetch_users_stats(self):
        response = await self._stub.FetchUsersStats(Empty())
        return response.users_stats

    async def _fetch_backends(self) -> list:
        response = await self._stub.FetchBackends(Empty())
        return response.backends

    async def _sync(self):
        backends = await self._fetch_backends()
        await asyncio.to_thread(self.store_backends, backends)
        for _ in range(SYNC_PASSES):
            # A change made after the list was read and before the node is
            # synced has nowhere to go (``update_user`` drops it), so the list
            # is sent again. No await between the check and ``synced``.
            self._update_missed = False
            users = await asyncio.to_thread(self.list_users)
            await self._repopulate_users(users)
            if not self._update_missed:
                break
        self.synced = True

    async def get_logs(self, name: str = "xray", include_buffer=True):
        async with self._stub.StreamBackendLogs.open() as stm:
            await stm.send_message(
                BackendLogsRequest(
                    backend_name=name, include_buffer=include_buffer
                )
            )
            while True:
                response = await stm.recv_message()
                yield response.line

    async def restart_backend(
        self, name: str, config: str, config_format: int
    ):
        try:
            await self._stub.RestartBackend(
                RestartBackendRequest(
                    backend_name=name,
                    config=BackendConfig(
                        configuration=config, config_format=config_format
                    ),
                )
            )
            await self._sync()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Log the full traceback so we can localize obscure errors
            # (e.g. AttributeError on a torn-down channel) instead of
            # only seeing the bare message bubbling up to the API caller.
            logger.exception(
                "node %i: restart_backend(%s) failed", self.id, name
            )
            self._record_error("restart", f"restart_backend({name}) failed")
            self.synced = False
            try:
                await self._set_unhealthy()
            except Exception:
                logger.exception(
                    "node %i: _set_unhealthy after restart_backend failed",
                    self.id,
                )
            # Drop the underlying H2 protocol so the monitor loop
            # rebuilds the SSL transport instead of hammering the dead
            # one with every retry from the panel UI.
            self._force_close_channel()
            raise
        else:
            await asyncio.to_thread(self.set_status, NodeStatus.healthy)

    async def get_backend_config(self, name: str):
        response: BackendConfig = await self._stub.FetchBackendConfig(
            Backend(name=name)
        )
        return response.configuration, response.config_format

    async def get_backend_stats(self, name: str):
        response: BackendStats = await self._stub.GetBackendStats(
            Backend(name=name)
        )
        return response

    async def fetch_user_devices(self, uid: int, active_only: bool = False):
        """Fetch device history for a specific user"""
        try:
            response: UserDevicesHistory = await self._stub.FetchUserDevices(
                UserDevicesRequest(uid=uid, active_only=active_only)
            )
            return response
        except GRPCError as e:
            if "content-type" in str(e).lower() or e.status.value == 12:
                raise NotImplementedError(
                    "Node does not support FetchUserDevices — update the node software"
                ) from e
            raise

    async def fetch_all_devices(self):
        """Fetch device history for all users"""
        try:
            response: AllUsersDevices = await self._stub.FetchAllDevices(Empty())
            return response
        except GRPCError as e:
            if "content-type" in str(e).lower() or e.status.value == 12:
                raise NotImplementedError(
                    "Node does not support FetchAllDevices — update the node software"
                ) from e
            raise

    async def get_users_digest(self) -> tuple[int, str, str]:
        """(сколько юзеров, отпечаток, отпечаток с ключами) по хранилищу ноды.

        Один хэш вместо выгрузки всего списка, поэтому сверять можно часто.
        Ноды, не знающие этого RPC, поднимают NotImplementedError — вызывающий
        решает, молчать про них или обновлять.
        """
        try:
            response: UsersDigest = await self._stub.GetUsersDigest(Empty())
        except GRPCError as e:
            if "content-type" in str(e).lower() or e.status.value == 12:
                raise NotImplementedError(
                    "Node does not support GetUsersDigest — update the node software"
                ) from e
            raise
        # keyed_digest пуст у нод на старом образе: поля 3 они не знают.
        return response.count, response.digest, response.keyed_digest

    async def resync_users(self) -> None:
        """Force resync all users with the node"""
        try:
            users = await asyncio.to_thread(self.list_users)
            await self._repopulate_users(users)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("node %i: resync_users failed", self.id)
            self._record_error("resync", f"{type(e).__name__}: {e}")
            self.synced = False
            # If the channel is in the half-dead SSL state, every retry
            # from the panel will keep raising '_write_appdata'. Force
            # the protocol to be rebuilt before bubbling up.
            self._force_close_channel()
            raise
        logger.info("Resynced %d users with node %d", len(users), self.id)

    async def get_system_stats(self) -> SystemStats:
        """Fetch CPU/RAM/disk snapshot. Older nodes raise NotImplementedError."""
        try:
            response: SystemStats = await self._stub.GetSystemStats(Empty())
            return response
        except GRPCError as e:
            if "content-type" in str(e).lower() or e.status.value == 12:
                raise NotImplementedError(
                    "Node does not support GetSystemStats — update the node software"
                ) from e
            raise
