"""
The async nodes: AsyncRouter, AsyncClient, and the node that runs services.

Usage::

    from daffi.aio import AsyncClient, AsyncRouter

    async def main():
        client = AsyncClient(client_name="caller")
        conn = await client.connect(TCPTransport("127.0.0.1", 6000))

        result = await conn.rpc("calc", timeout=5).multiply(6, 7)

        await client.stop()

These classes take the arguments of their sync counterparts and inherit the
logger, name generation, transport selection, and event-handler
registration from the sync :class:`~daffi.app.Application` base.  Only the
threading primitives and the async lifecycle methods (``connect``, ``join``,
``stop``) are overridden.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os

from .. import dfcore

from daffi.app import (
    Application,
    CallerMixin,
    MultipleTransportMixin,
    Runtime,
    ServerMode,
    ServiceNodeMixin,
    SingleTransportMixin,
    _coerce_serde,
)
from daffi._serialization import SerdeFormat
from daffi.exceptions import Disconnected, Evicted, InitializationError
from daffi._bindings import invalidate_members
from daffi._signals import SIGNAL_POLL_S
from daffi._rpc_proxy import RpcProxy
from daffi.transports import TCPTransport, Transport, TransportArg, UnixTransport

from daffi.aio._rpc_proxy import (
    AsyncRpcProxy,
    AsyncClientConnection,
    AsyncResponseNotifier,
)
from daffi.aio._task_dispatcher import AsyncTaskDispatcher
from daffi.aio._workers import AsyncWorkers

# ---------------------------------------------------------------------------
# AsyncApplication — base with asyncio primitives
# ---------------------------------------------------------------------------


class AsyncApplication(Application):
    """Base for async Router, Service, and Client.

    Inherits all non-threading logic from :class:`~daffi.app.Application`
    (name, logger, transport config, event-handler registration) and replaces
    the threading primitives with their ``asyncio`` counterparts.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Replace threading.Event / threading.Lock with asyncio equivalents.
        self._stop_event: asyncio.Event = asyncio.Event()
        self._stop_lock: asyncio.Lock = asyncio.Lock()
        self._reconnect_lock: asyncio.Lock = asyncio.Lock()
        # The loop that started this application; signals schedule stop() on it.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_tasks: set[asyncio.Task] = set()
        self._send_pool: concurrent.futures.ThreadPoolExecutor | None = None

    # Native sends may block on a full socket buffer.  They get their own
    # threads so that blocked sends never delay the handshake or stop(),
    # which use the loop's default executor.
    SEND_THREADS = 4

    def _send_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """The executor for outgoing messages; created on first use."""
        pool = self._send_pool
        if pool is None:
            pool = self._send_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=self.SEND_THREADS, thread_name_prefix="daffi-aio-send"
            )
        return pool

    def _shutdown_send_executor(self) -> None:
        """A send still blocked returns once the native connection closes."""
        pool, self._send_pool = self._send_pool, None
        if pool is not None:
            pool.shutdown(wait=False)

    def _signal_stop(self) -> None:
        """Schedule ``stop()`` on the application's loop, from any thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_stop)
        except RuntimeError:
            pass

    def _schedule_stop(self) -> None:
        task = asyncio.ensure_future(self.stop())
        self._stop_tasks.add(task)
        task.add_done_callback(self._stop_tasks.discard)

    async def _wait_stopped(self) -> None:
        while not self._stop_event.is_set():
            if self._disconnected:
                return
            try:
                await asyncio.wait_for(self._stop_event.wait(), SIGNAL_POLL_S)
            except asyncio.TimeoutError:
                pass

    async def join(self) -> None:
        """Block until :meth:`stop` is called or a signal fires."""
        self._joining = True
        try:
            if not self._disconnected:
                await self._wait_stopped()
        finally:
            self._joining = False
        if self._connection_error is not None:
            raise self._connection_error

    async def stop(self, *args, **kwargs) -> None:
        """Abstract async teardown — subclasses implement the actual logic."""


# ---------------------------------------------------------------------------
# AsyncServerMixin — async start / stop for Router and Service
# ---------------------------------------------------------------------------


class AsyncServerMixin:
    """Async counterpart of :class:`~daffi.app.ServerMixin`."""

    async def start(self) -> None:
        """Bind the server and launch the dispatcher.

        All or nothing: if any step fails, every listener is closed, every
        peer that already connected is dropped, and the error is raised.
        """
        if self._conn_num is not None:
            raise RuntimeError(f"{self.__class__.__name__} is already started")
        self._loop = asyncio.get_running_loop()
        # A server can start again after stop(); stop() must then work again.
        self._intentionally_stopped = False
        self._stop_event.clear()
        try:
            if self.server_mode == ServerMode.SERVICE:
                if not self._task_dispatcher:
                    self._task_dispatcher = AsyncTaskDispatcher()
            loop = asyncio.get_running_loop()
            self._conn_num = await loop.run_in_executor(
                None, self._add_native_listeners
            )
            self.logger.debug(
                f"has been started successfully. connection info: {self.info}"
            )
            if self.server_mode == ServerMode.SERVICE:
                self._task_dispatcher.start_for_connection(self)
                RpcProxy._advertise_service_methods(
                    self._conn_num, self._exposed_names()
                )
            await loop.run_in_executor(None, dfcore.startServer, self._conn_num)
        except BaseException:
            await self._abort_start()
            raise

    async def _abort_start(self) -> None:
        """Async counterpart of :meth:`daffi.app.ServerMixin._abort_start`."""
        dispatcher, self._task_dispatcher = self._task_dispatcher, None
        try:
            if dispatcher is not None:
                await dispatcher.stop_for_connection(self)
        finally:
            if self._conn_num is not None:
                conn_num, self._conn_num = self._conn_num, None
                await asyncio.get_running_loop().run_in_executor(
                    None, dfcore.stopServer, conn_num
                )
            self._shutdown_send_executor()

    async def stop(self, *_, **__) -> None:
        """Stop the server and release resources."""
        self._intentionally_stopped = True
        async with self._stop_lock:
            if self._stop_event.is_set():
                return
            # Stop the dispatcher first, while ``_conn_num`` is still set: it
            # needs it to find the lifecycle fd that wakes the poller.
            try:
                conn_num = self._conn_num
                if self._task_dispatcher:
                    await self._task_dispatcher.stop_for_connection(self)
                if conn_num is not None:
                    self._conn_num = None
                    # Waits for every connection to drain; keep the loop running.
                    await asyncio.get_running_loop().run_in_executor(
                        None, dfcore.stopServer, conn_num
                    )
            finally:
                self._shutdown_send_executor()
                self._stop_event.set()


# ---------------------------------------------------------------------------
# AsyncRouter
# ---------------------------------------------------------------------------


class AsyncRouter(AsyncServerMixin, AsyncApplication[MultipleTransportMixin]):
    """Async routing server.

    Example::

        async def main():
            router = AsyncRouter()
            await router.start(TCPTransport("127.0.0.1", 6000))
            await router.join()
    """

    server_mode = ServerMode.ROUTER

    def __init__(self) -> None:
        super().__init__()

    async def start(
        self,
        transport: TransportArg,
        *,
        auth_token: str | None = None,
        runtime: Runtime | str | None = None,
    ) -> None:
        """Listen on *transport*.  See :meth:`daffi.Router.start`."""
        if self._conn_num is not None:
            raise RuntimeError("AsyncRouter is already started")
        self._configure(transport, runtime, auth_token)
        await super().start()


# ---------------------------------------------------------------------------
# AsyncConnectionMixin — the connecting side of AsyncClient and service nodes
# ---------------------------------------------------------------------------


class AsyncConnectionMixin:
    """Async counterpart of :class:`~daffi.app.ConnectionMixin`."""

    async def _open_connection(self) -> None:
        """Connect for the first time, or again after ``stop()``."""
        self._loop = asyncio.get_running_loop()
        self._intentionally_stopped = False
        self._stop_event.clear()
        self._connection_error = None
        self._disconnected = False
        await self._do_connect()

    def _check_peer(self, peer_type: str) -> None:
        """Raise if this node must not connect to a server of *peer_type*
        (``"router"`` or ``"service"``)."""

    async def _close_connection(self) -> None:
        """Stop for good: cancel the dispatcher tasks, then destroy the
        native connection.

        Idempotent and safe to call from multiple coroutines concurrently.
        """
        self._intentionally_stopped = True
        async with self._stop_lock:
            try:
                await self._release_connection()
            finally:
                self._shutdown_send_executor()
                self._stop_event.set()

    async def _release_connection(self) -> None:
        """Detach from the dispatcher and free the native connection.

        Callers hold ``_stop_lock``.  Calls still waiting for a response
        fail with :class:`~daffi.exceptions.Disconnected`.
        """
        if self._task_dispatcher:
            await self._task_dispatcher.stop_for_connection(self)
        if self._conn_num is not None:
            AsyncResponseNotifier.unregister(self._conn_num)
            invalidate_members(self._conn_num)
            conn_num, self._conn_num = self._conn_num, None
            # Joins the native receiver thread; keep the loop running.
            await asyncio.get_running_loop().run_in_executor(
                None, dfcore.stopClient, conn_num
            )

    async def _do_connect(self) -> None:
        """Low-level async connect: native slot → notifier → handshake →
        dispatcher → executors."""
        if self._task_dispatcher is None:
            self._task_dispatcher = AsyncTaskDispatcher()

        t = self._transports[0]
        try:
            loop = asyncio.get_running_loop()
            self._conn_num = await loop.run_in_executor(
                None,
                dfcore.startClient,
                t.native_host,
                t.native_port,
                self.name,
                t.tls,
                t.ca,
                t.cert,
                t.key,
                t.verify,
                self.auth_token,
            )
        except Exception as exc:
            raise InitializationError(
                f"Failed to connect to the server: {exc}. connection info: {self.info}"
            ) from exc
        if self._conn_num is None:
            raise InitializationError(
                f"Failed to connect to the server. connection info: {self.info}"
            )

        AsyncResponseNotifier.register(self._conn_num)

        try:
            # The handshake waits in the native layer; an executor thread
            # keeps that wait off the event loop.
            loop = asyncio.get_running_loop()
            handshake = await loop.run_in_executor(
                None,
                AsyncRpcProxy._process_client_handshake,
                self._conn_num,
                self._exposed_names(),
            )
            self._check_peer(handshake["meta"]["type"])
        except Exception as exc:
            AsyncResponseNotifier.unregister(self._conn_num)
            conn_num, self._conn_num = self._conn_num, None
            try:
                await loop.run_in_executor(None, dfcore.stopClient, conn_num)
            except Exception:
                pass
            raise InitializationError(
                f"Failed to connect to the server: {exc}. connection info: {self.info}"
            ) from exc

        self._conn_type = handshake["meta"]["type"]
        self.logger.debug(
            f"has been connected successfully. connection info: {self.info}"
        )
        self._task_dispatcher.start_for_connection(self)

    async def _try_reconnect(self) -> bool:
        """Attempt one reconnection after a background disconnect.

        Thread-safe — a lock prevents concurrent reconnect races.
        Returns ``True`` on success, ``False`` otherwise.
        """
        async with self._reconnect_lock:
            if self._intentionally_stopped:
                return False
            if not self._disconnected:
                if self._conn_num is not None:
                    return True
                # Inconsistent: looks connected but has no handle — heal it.
                self._disconnected = True
            if isinstance(self._connection_error, Evicted):
                # The name now belongs to a newer connection.
                return False
            saved_error = self._connection_error
            try:
                async with self._stop_lock:
                    if self._intentionally_stopped:
                        return False
                    await self._release_connection()
                    self._stop_event.clear()
                    self._connection_error = None
                    self._disconnected = False
                    self._task_dispatcher = None  # force a fresh dispatcher + poller
                    await self._do_connect()
                    if self._intentionally_stopped:
                        await self._release_connection()
                        self._stop_event.set()
                        return False
                return True
            except Exception as exc:
                self.logger.warning(f"Reconnect attempt failed: {exc!r}")
                # Restore disconnected state so join()/RPC do not treat a
                # missing handle as a healthy connection (and so join does
                # not hang on a cleared _stop_event).
                async with self._stop_lock:
                    if self._conn_num is not None:
                        try:
                            await self._release_connection()
                        except Exception:
                            pass
                    self._disconnected = True
                    self._connection_error = saved_error
                    self._stop_event.set()
                return False


# ---------------------------------------------------------------------------
# AsyncServiceNode
# ---------------------------------------------------------------------------


class AsyncServiceNode(
    ServiceNodeMixin,
    AsyncConnectionMixin,
    AsyncServerMixin,
    AsyncApplication[MultipleTransportMixin],
):
    """Async counterpart of :class:`daffi.app.ServiceNode`."""

    _kind = "asyncservice"
    workers_class = AsyncWorkers

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._announce_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        if self.server_mode is None:
            await self._open_connection()
        else:
            await super().start()

    async def stop(self, *_, **__) -> None:
        if self._pid != os.getpid():
            return
        try:
            if self.server_mode is None:
                await self._close_connection()
            else:
                await super().stop()
        finally:
            self.hosted.close()

    async def announce(self) -> None:
        # Waits for the router's answer, so not on the loop.
        await asyncio.get_running_loop().run_in_executor(None, super().announce)

    async def announce_quietly(self) -> None:
        try:
            await self.announce()
        except Exception as exc:
            if not self._disconnected:
                self.logger.warning(f"Could not announce the methods: {exc}")

    def refresh(self) -> None:
        self.hosted.refresh()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._schedule_announce)

    def _schedule_announce(self) -> None:
        task = asyncio.ensure_future(self.announce_quietly())
        self._announce_tasks.add(task)
        task.add_done_callback(self._announce_tasks.discard)


async def join_nodes(nodes: list[AsyncServiceNode]) -> None:
    """Async counterpart of :func:`daffi.app.join_nodes`."""
    while waiting := [node for node in nodes if not node._finished]:
        for node in waiting:
            if not node._disconnected:
                continue
            error = node._connection_error
            node.logger.info("Connection to the router lost; reconnecting once...")
            if not await node._try_reconnect() and not node._intentionally_stopped:
                raise error or Disconnected("The router disconnected.")
        try:
            await asyncio.wait_for(waiting[0]._stop_event.wait(), SIGNAL_POLL_S)
        except asyncio.TimeoutError:
            pass


# ---------------------------------------------------------------------------
# AsyncClient
# ---------------------------------------------------------------------------


class AsyncClient(
    CallerMixin, AsyncConnectionMixin, AsyncApplication[SingleTransportMixin]
):
    """Connects to a Router or a stand-alone Service and calls the methods
    that services offer.  It offers nothing itself.

    Example::

        async def main():
            client = AsyncClient(client_name="caller")
            conn = await client.connect(TCPTransport("127.0.0.1", 6000))

            result = await conn.rpc("calc", timeout=5).multiply(6, 7)

            await client.stop()
    """

    def __init__(
        self,
        *,
        client_name: str | None = None,
        serde: SerdeFormat | None = None,
    ) -> None:
        """
        Args:
            client_name: Name of this client among its peers.  When omitted,
                        the ``client_name`` of the class, else a generated
                        one.  Must be unique: a newer connection takes the
                        place of an older one of the same name.
            serde:      The :class:`~daffi.SerdeFormat` of every call that does
                        not name its own.  When omitted, calls use MSGPACK and
                        streams OPAQUE.
        """
        self.serde = _coerce_serde(serde)
        super().__init__(name=client_name or self.client_name)
        self.client_name = self.name

    async def connect(
        self,
        transport: Transport,
        *,
        auth_token: str | None = None,
        runtime: Runtime | str | None = None,
    ) -> AsyncClientConnection:
        """Connect to the Router or stand-alone Service at *transport*.

        Args:
            transport:  The server's address.  Set ``tls=True`` (and ``ca``) on
                        a :class:`~daffi.TCPTransport` to authenticate it.
            auth_token: Shared secret the server expects, if it has one.
            runtime:    Native runtime of the process, see :class:`Runtime`.

        Raises:
            RuntimeError: If the client is already connected.
            InitializationError: If the connection fails.
        """
        if self._conn_num is not None:
            raise RuntimeError("Client is already connected")
        if not isinstance(transport, (TCPTransport, UnixTransport)):
            raise InitializationError(
                "transport must be a TCPTransport or UnixTransport"
            )
        self._configure(transport, runtime, auth_token)
        await self._open_connection()
        return AsyncClientConnection(self)

    async def join(self) -> None:
        """Block until stopped; attempt one reconnect on a background disconnect.

        On success returns normally — call :meth:`join` again to keep
        blocking.  On failure re-raises the original disconnect error.
        """
        self._joining = True
        try:
            if not self._disconnected:
                await self._wait_stopped()
        finally:
            self._joining = False

        if self._disconnected:
            err = self._connection_error
            self.logger.info(
                "Connection lost while joining; attempting one reconnect..."
            )
            if await self._try_reconnect():
                return
            if err is not None:
                raise err
            return

        if self._connection_error is not None:
            raise self._connection_error

    async def stop(self, *_, **__) -> None:
        """Stop the client and destroy its native connection.

        Idempotent and safe to call from multiple coroutines concurrently.
        """
        await self._close_connection()
