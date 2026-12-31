"""
The nodes: Router, Client, and the node that runs services.
"""

import os
import socket
import threading

from abc import ABC
from enum import Enum, IntEnum
from threading import Event
from collections.abc import Iterable
from typing import Optional, List, Callable, Any

from . import dfcore
from daffi._serialization import SerdeFormat

from daffi.utils import colors
from daffi.utils.logger import get_daffi_logger, sync_native_log_level
from daffi.exceptions import Disconnected, Evicted, InitializationError
from daffi.utils.misc import MAX_NAME_LEN, generated_member_name
from daffi._rpc_proxy import (
    RpcProxy,
    ClientConnection,
    system_exception_handler,
)
from daffi._bindings import invalidate_members
from daffi._signals import SIGNAL_POLL_S, release_signal_handler, set_signal_handler
from daffi._task_dispatcher import TaskDispatcher, shared_dispatcher
from daffi._workers import WorkerThreads
from daffi.transports import (
    TCPTransport,
    Transport,
    TransportArg,
    UnixTransport,
    normalize_transports,
)


class Runtime(str, Enum):
    """Process-wide native runtime.

    ``threads`` serves every connection on its own OS thread. ``evented``
    multiplexes connections over a few event-loop threads. A
    :class:`Client` uses the same runtime as a :class:`Router` or
    :class:`Service`: the native core locks it once per process.
    """

    THREADS = "threads"
    EVENTED = "evented"


def _coerce_runtime(value: "Runtime | str") -> Runtime:
    if isinstance(value, Runtime):
        return value
    try:
        return Runtime(value)
    except ValueError:
        raise InitializationError(
            "runtime must be 'threads' or 'evented', " f"got {value!r}"
        ) from None


def _coerce_serdes(value: "Iterable[int] | None") -> frozenset:
    if value is None:
        return SerdeFormat.ALL
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise InitializationError(
            f"serdes must be a collection of SerdeFormat values, got {value!r}"
        )
    serdes = frozenset(value)
    unknown = sorted(serdes - SerdeFormat.ALL, key=repr)
    if unknown:
        raise InitializationError(
            f"serdes has unknown formats {unknown!r}; use SerdeFormat values"
        )
    if not serdes:
        raise InitializationError("serdes must name at least one format")
    return serdes


def _coerce_serde(value: "int | None") -> "SerdeFormat | None":
    if value is None:
        return None
    try:
        return SerdeFormat(value)
    except ValueError:
        raise InitializationError(
            f"serde must be a SerdeFormat, got {value!r}"
        ) from None


def _coerce_auth_token(value: "str | None") -> "str | None":
    if value is None:
        return None
    if not isinstance(value, str):
        raise InitializationError(
            f"auth_token must be a str, got {type(value).__name__}"
        )
    if not value or "\0" in value:
        raise InitializationError(
            "auth_token must be a non-empty string without NUL characters"
        )
    return value


class ServerMode(IntEnum):
    """Numeric codes passed to the native ``dfcore.addListeners`` C extension."""

    ROUTER = 0
    SERVICE = 1


class EventsMixin:
    """Typed event-handler registration for :class:`Service` and :class:`Client`.

    Provides two decorator / callable registration methods:

    * :meth:`on_member_added`   — fires when a peer joins (``"connected"``).
    * :meth:`on_member_removed` — fires when a peer leaves (``"disconnected"``).

    On :class:`Service` and :class:`Client`, handlers run on daffi's event
    thread (one per process), one event at a time in arrival order; a slow
    handler delays later events, not calls.

    Both can be used as plain method calls **or** as decorators::

        client = Client(client_name="watcher")

        @client.on_member_added
        def handle_join(member: str) -> None:
            print(f"{member} joined")

        @client.on_member_removed
        def handle_leave(member: str) -> None:
            print(f"{member} left")

        conn = client.connect(TCPTransport("127.0.0.1", 6000))
    """

    def __init_events__(self) -> None:
        self._on_member_added_handlers: List[Callable[[str], Any]] = []
        self._on_member_removed_handlers: List[Callable[[str], Any]] = []

    def on_member_added(self, handler: Callable[[str], Any]) -> Callable[[str], Any]:
        """Register *handler* to be called whenever a peer joins the network.

        The handler receives the peer's name as its sole argument: a client's
        ``client_name``, or the generated id of a node that runs services.
        Can be used as a decorator or as a plain method call.

        Args:
            handler: ``Callable[[str], Any]`` — receives the joining peer's name.

        Returns:
            The *handler* unchanged (so the method can be used as a decorator).
        """
        self._on_member_added_handlers.append(handler)
        return handler

    def on_member_removed(self, handler: Callable[[str], Any]) -> Callable[[str], Any]:
        """Register *handler* to be called whenever a peer leaves the network.

        The handler receives the peer's name as its sole argument: a client's
        ``client_name``, or the generated id of a node that runs services.
        Can be used as a decorator or as a plain method call.

        Args:
            handler: ``Callable[[str], Any]`` — receives the departing peer's name.

        Returns:
            The *handler* unchanged (so the method can be used as a decorator).
        """
        self._on_member_removed_handlers.append(handler)
        return handler


class SingleTransportMixin:
    """Public single-address API used by Client and AsyncClient."""

    _transports: list[Transport]

    @property
    def transport(self) -> Optional[Transport]:
        """The address given to ``connect()``; ``None`` before that."""
        return self._transports[0] if self._transports else None


class MultipleTransportMixin:
    """Public multi-address API used by Router and service nodes."""

    _transports: list[Transport]

    @property
    def transports(self) -> list[Transport]:
        """The addresses given to ``start()``; empty before that."""
        return self._transports

    @property
    def info(self) -> str:
        """Human-readable listen addresses."""
        listed = ", ".join(item.describe() for item in self._transports)
        return f"transports: [ {listed} ]"


class Application(EventsMixin, ABC):
    """Abstract base shared by :class:`Router`, :class:`Service`, and
    :class:`Client`.

    Owns common lifecycle state only; what it takes to run services is in
    :class:`ServiceNodeMixin`. Subscribe it with a transport mixin,
    ``Application[SingleTransportMixin]`` or
    ``Application[MultipleTransportMixin]``. That subscription is a real base
    class, placed ahead of ``Application``.

    A node is created without an address.  ``start()`` or ``connect()`` gives
    it one, with :meth:`_configure`.
    """

    _transport_specializations: dict[tuple[type, type], type] = {}

    def __class_getitem__(cls, transport_api: type) -> type:
        if not isinstance(transport_api, type):
            raise TypeError("transport API must be a mixin class")
        key = (cls, transport_api)
        specialized = Application._transport_specializations.get(key)
        if specialized is None:
            specialized = type(
                f"{cls.__name__}[{transport_api.__name__}]",
                (transport_api, cls),
                {"__module__": cls.__module__},
            )
            Application._transport_specializations[key] = specialized
        return specialized

    # None for a node that connects to a server instead of being one.
    server_mode: ServerMode = None
    # The services this node runs; only a :class:`ServiceNode` has any.
    hosted: Any = None
    # What log lines call this node; the class name if None.
    _kind: Optional[str] = None
    _task_dispatcher: TaskDispatcher = None

    def __init__(self, name: Optional[str] = None) -> None:
        """
        Args:
            name: What this node is called among its peers, unique on a
                  router.  Generated when omitted; only a Client lets its user
                  choose it.
        """
        self.name = name
        # Set by _configure().
        self._transports: "list[Transport]" = []
        self.runtime: Optional[Runtime] = None
        self.auth_token: Optional[str] = None
        self._conn_num = None
        self._conn_type = None
        self._stop_event = Event()
        # Serialises calls to ``stop()`` so concurrent callers (e.g. the
        # user thread + the disconnect watcher) cannot race on native
        # teardown — without it both threads could read ``_conn_num`` as
        # non-None and both call ``dfcore.stopClient`` (double-free).
        self._stop_lock = threading.RLock()
        # Serialises Client reconnect attempts (unused by Router / Service).
        self._reconnect_lock = threading.Lock()
        self._stopping = False
        self._connection_error: Optional[Exception] = None
        # Set to True by the background lifecycle watcher when an unexpected
        # disconnect or eviction is detected.  Cleared by a successful
        # reconnect.  Checked at the start of every RPC call so a clear,
        # actionable error (or a transparent reconnect) is surfaced instead of
        # a cryptic native-layer failure.
        self._disconnected: bool = False
        # True only while a thread is parked in :meth:`join` waiting on
        # ``_stop_event``.  Used by the disconnect watcher to decide whether
        # an unexpected disconnect can be surfaced via ``join`` (which will
        # re-raise ``_connection_error``) or whether it must be raised
        # directly from the watcher thread to avoid being silently swallowed.
        self._joining: bool = False
        # Backs :attr:`_intentionally_stopped`; the handler is registered below.
        self._stopped_on_purpose: bool = False
        self.__init_events__()

        if self.name is None:
            self.name = generated_member_name(socket.gethostname())
        self.name = str(self.name)
        if not self.name or len(self.name.encode()) > MAX_NAME_LEN:
            raise InitializationError(
                f"name must be 1 to {MAX_NAME_LEN} bytes (got {self.name!r})"
            )
        if "," in self.name:
            raise InitializationError(
                f"client_name cannot contain a comma (got {self.name!r})"
            )

        process_ident = f"{self._kind or type(self).__name__.lower()}[{self.name}]"
        if self.server_mode == ServerMode.ROUTER:
            color = colors.blue
        elif self.server_mode == ServerMode.SERVICE:
            color = colors.yellow
        else:
            color = colors.magenta
        self.logger = get_daffi_logger(process_ident, color)

        # Propagate Python's current log level to the native Zig layer so that
        # std.log.debug / .info / .warn calls in the extension respect whatever
        # level the caller configured (e.g. logging.basicConfig(level=DEBUG)).
        sync_native_log_level()

        set_signal_handler(self._signal_stop)

    def _configure(
        self,
        transport: TransportArg,
        runtime: Optional[Runtime | str],
        auth_token: Optional[str],
    ) -> None:
        """Take the settings of the connection about to be opened.  Changes
        nothing if one of them is wrong.

        Args:
            transport:  Where to listen or connect to.
            runtime:    Native runtime of the process, by default
                        :attr:`Runtime.THREADS`.  Every node of a process
                        shares it; a conflicting value raises.
            auth_token: Shared secret: a server refuses peers without it, a
                        client sends it.  Needs TLS on TCP.
        """
        transports = normalize_transports(transport)
        token = _coerce_auth_token(auth_token)
        if token is not None and any(
            isinstance(t, TCPTransport) and not t.tls for t in transports
        ):
            raise InitializationError(
                "auth_token on a TCP transport requires tls=True; "
                "the token is sent in the handshake JSON. "
                "Unix sockets may use auth_token without TLS."
            )
        chosen = _coerce_runtime(Runtime.THREADS if runtime is None else runtime)
        try:
            dfcore.setRuntime(chosen.value)
        except ValueError as exc:
            raise InitializationError(str(exc)) from exc
        self._transports, self.runtime, self.auth_token = transports, chosen, token

    @property
    def _intentionally_stopped(self) -> bool:
        """Set by :meth:`stop`; cleared by :meth:`connect` / :meth:`start`.

        Reconnect must not resurrect a client the user shut down.  A node
        stopped this way also stops taking SIGINT / SIGTERM, so Ctrl+C
        behaves as without daffi once every node is stopped; starting it
        again takes them back.
        """
        return self._stopped_on_purpose

    @_intentionally_stopped.setter
    def _intentionally_stopped(self, value: bool) -> None:
        self._stopped_on_purpose = value
        if value:
            release_signal_handler(self._signal_stop)
        else:
            set_signal_handler(self._signal_stop)

    def _signal_stop(self) -> None:
        """Stop on SIGINT / SIGTERM / interpreter exit."""
        self.stop()

    def _add_native_listeners(self) -> int:
        """Bind every transport at once and return the node's one conn_num.

        This only adds the listeners.  Accepting starts later, from
        ``dfcore.startServer``, after a service node has published its methods.
        All or nothing: if one cannot be bound, none stays bound, and the
        error names that transport.
        """
        allow_any_ws = self.auth_token is not None
        listeners = [
            (
                t.native_listener(allow_any_origin=allow_any_ws)
                if isinstance(t, TCPTransport)
                else t.native_listener()
            )
            for t in self._transports
        ]
        try:
            return dfcore.addListeners(
                listeners,
                self.server_mode,
                self.name,
                self.auth_token,
            )
        except ValueError as exc:
            reason, *where = exc.args
            failed = self._transports[where[0]] if where else None
            with system_exception_handler(
                "{}",
                InitializationError,
                conn_info=failed.conn_info() if failed else (),
            ):
                raise ValueError(reason) from None

    def _exposed_names(self) -> "list[str]":
        """The methods this node announces, by full name."""
        return self.hosted.names() if self.hosted is not None else []

    def _wait_stopped(self) -> None:
        while not self._stop_event.wait(SIGNAL_POLL_S):
            if self._disconnected:
                return

    def join(self):
        """Block the calling thread until :meth:`stop` is called (or until a
        registered signal handler triggers it).

        Works on every node type — :class:`Router`, :class:`Service`, and
        :class:`Client` alike.  This is the idiomatic way to keep a process
        alive without importing ``signal``::

            client = Client(client_name="watcher")
            client.connect(TCPTransport("127.0.0.1", 6001))
            client.join()   # blocks until Ctrl+C (SIGINT/SIGTERM → stop())

        For :class:`Client` nodes the method also re-raises any connection
        error that was not handled by the application (e.g. the server
        disconnecting unexpectedly).  If you want to suppress the error wrap
        the call in a ``try/except``::

            try:
                client.join()
            except Disconnected:
                pass   # silent disconnect
        """
        self._joining = True
        try:
            if not self._disconnected:
                self._wait_stopped()
        finally:
            self._joining = False
        # ``_stop_event`` is flipped only at the *end* of ``stop()``, so by
        # the time ``wait()`` returns the client (or server) is guaranteed
        # to be fully torn down — we can safely re-raise without doing any
        # additional cleanup ourselves.
        if self._connection_error is not None:
            raise self._connection_error

    def stop(self, *args, **kwargs):
        """Stop the application. Subclasses provide the actual teardown logic."""
        return super().stop(*args, **kwargs)


class ServerMixin:
    """Mixin that adds ``start()`` / ``stop()`` to the nodes that listen
    (:class:`Router`, and :class:`ServiceNode` when it stands alone).

    ``join()`` is inherited from :class:`Application` and available on all
    node types.
    """

    def start(self):
        """Start the server and, for a node that runs services, the task
        dispatcher.

        Connection-level protection (encryption + peer authentication) is
        delegated to TLS — set ``tls=True`` with ``cert`` / ``key`` on each
        listening :class:`~daffi.transports.TCPTransport`.

        All or nothing: if any step fails, every listener is closed, every
        peer that already connected is dropped, and the error is raised.

        Raises:
            RuntimeError: If the server is already started.
            InitializationError: If the native layer fails to bind.
        """
        if self._conn_num is not None:
            raise RuntimeError(f"{self.__class__.__name__} is already started")
        # A server can start again after stop(); stop() must then work again.
        self._intentionally_stopped = False
        self._stop_event.clear()
        try:
            if self.server_mode == ServerMode.SERVICE:
                if not self._task_dispatcher:
                    self._task_dispatcher = shared_dispatcher()
            self._conn_num = self._add_native_listeners()
            self.logger.debug(
                f"has been started successfully. connection info: {self.info}"
            )
            if self.server_mode == ServerMode.SERVICE:
                self._task_dispatcher.start_for_connection(self)
                # Before any socket accepts, so the first handshake already
                # carries the method list.
                RpcProxy._advertise_service_methods(
                    self._conn_num, self._exposed_names()
                )
            dfcore.startServer(self._conn_num)
        except BaseException:
            self._abort_start()
            raise

    def _abort_start(self) -> None:
        """Undo a :meth:`start` that failed part-way, so it can be retried.

        The dispatcher goes first, while ``_conn_num`` still names the
        lifecycle fd that wakes its poller; then the native server, which
        closes every listener and drops every peer on all of them.
        """
        dispatcher, self._task_dispatcher = self._task_dispatcher, None
        try:
            if dispatcher is not None:
                dispatcher.stop_for_connection(self)
        finally:
            if self._conn_num is not None:
                dfcore.stopServer(self._conn_num)
                self._conn_num = None

    def stop(self, *_, **__):
        """Stop the server and release the native connection.

        The task dispatcher is stopped **before** the native server is torn
        down, and while ``_conn_num`` is still set: ``stop_for_connection``
        uses it to find the lifecycle fd it must signal to wake the poller
        thread.  Clearing it first (as an earlier version did) made the signal
        go nowhere and ``stop()`` block forever joining the poller.
        """
        self._intentionally_stopped = True
        with self._stop_lock:
            if self._stopping or self._stop_event.is_set():
                return
            self._stopping = True
            try:
                conn_num = self._conn_num
                if self._task_dispatcher:
                    self._task_dispatcher.stop_for_connection(self)
                if conn_num is not None:
                    dfcore.stopServer(conn_num)
                    self._conn_num = None
            finally:
                self._stopping = False
                self._stop_event.set()


class Router(Application[MultipleTransportMixin], ServerMixin):
    """A routing server that forwards the calls of connected clients to the
    services connected to it (see :meth:`daffi.Service.connect_to_router`).

    The Router does not execute calls itself; it only routes messages based
    on the receiver name embedded in each request.

    Example::

        router = Router()
        router.start(TCPTransport("0.0.0.0", 6001))
        # or on several addresses, all with the same members:
        # router.start([TCPTransport("0.0.0.0", 6001), UnixTransport("/tmp/daffi.sock")])
        router.join()
    """

    server_mode = ServerMode.ROUTER

    def __init__(self) -> None:
        super().__init__()

    def start(
        self,
        transport: TransportArg,
        *,
        auth_token: Optional[str] = None,
        runtime: Optional[Runtime | str] = None,
    ) -> None:
        """Listen on *transport*.

        Args:
            transport:  One transport to listen on, or several.
            auth_token: Shared secret that peers must send.  Needs TLS on TCP.
            runtime:    Native runtime of the process, see :class:`Runtime`.

        Raises:
            RuntimeError: If the router is already started.
            InitializationError: If an address cannot be bound; then none is.
        """
        if self._conn_num is not None:
            raise RuntimeError("Router is already started")
        self._configure(transport, runtime, auth_token)
        super().start()


class ConnectionMixin:
    """The connecting side of a node: a :class:`Client`, or a
    :class:`ServiceNode` on a router."""

    def _open_connection(self) -> None:
        """Connect for the first time, or again after ``stop()``."""
        self._intentionally_stopped = False
        self._stop_event.clear()
        self._connection_error = None
        self._disconnected = False
        self._do_connect()

    def _check_peer(self, peer_type: str) -> None:
        """Raise if this node must not connect to a server of *peer_type*
        (``"router"`` or ``"service"``)."""

    def _do_connect(self) -> None:
        """Low-level connect: allocate native slot, handshake, start dispatcher.

        The dispatcher's poller thread monitors both task-arrival fds and
        the lifecycle fd so no separate watcher thread is needed.
        """
        # One shared poller for every connection in this process.
        if self._task_dispatcher is None:
            self._task_dispatcher = shared_dispatcher()

        t = self._transports[0]
        try:
            self._conn_num = dfcore.startClient(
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
        try:
            handshake = RpcProxy._process_client_handshake(
                self._conn_num, self._exposed_names()
            )
            self._check_peer(handshake["meta"]["type"])
        except Exception as exc:
            # Tear the native slot down so the caller can retry connect()
            # without hitting the "already connected" guard.  Remap to
            # InitializationError so mTLS / TLS rejects look like a failed
            # connect (TLS 1.3 can let startClient succeed before the server
            # alert is visible).
            try:
                dfcore.stopClient(self._conn_num)
            except Exception:
                pass
            self._conn_num = None
            raise InitializationError(
                f"Failed to connect to the server: {exc}. connection info: {self.info}"
            ) from exc
        self._conn_type = handshake["meta"]["type"]
        self.logger.debug(
            f"has been connected successfully. connection info: {self.info}"
        )
        try:
            self._task_dispatcher.start_for_connection(self)
        except BaseException:
            # Out of fds or threads: undo it all, so connect() can be retried
            # instead of reporting "already connected" on a dead handle.
            conn_num = self._conn_num
            try:
                self._task_dispatcher.stop_for_connection(self)
            except Exception:
                self.logger.exception("Could not detach a half-started connection")
            try:
                dfcore.stopClient(conn_num)
            except Exception:
                pass
            invalidate_members(conn_num)
            self._conn_num = None
            raise

    def _try_reconnect(self) -> bool:
        """Attempt one reconnection after a background disconnect.

        Thread-safe — :attr:`_reconnect_lock` prevents two threads from racing
        to reconnect at the same time.  The second thread to acquire the lock
        finds ``_disconnected`` already cleared and returns immediately.

        The dead connection is released first, then all internal state is
        reset so :meth:`_do_connect` starts from a clean slate.

        Returns:
            ``True`` when the reconnect succeeded, ``False`` otherwise.
        """
        with self._reconnect_lock:
            if self._intentionally_stopped:
                return False
            if not self._disconnected:
                # Another thread already finished while we were waiting.
                if self._conn_num is not None:
                    return True
                # Inconsistent: looks connected but has no handle — heal it.
                self._disconnected = True
            if isinstance(self._connection_error, Evicted):
                # The name now belongs to a newer connection.
                return False
            saved_error = self._connection_error
            try:
                with self._stop_lock:
                    if self._intentionally_stopped:
                        return False
                    self._release_connection()
                    self._stop_event.clear()
                    self._connection_error = None
                    self._disconnected = False
                    self._do_connect()
                    if self._intentionally_stopped:
                        self._release_connection()
                        self._stop_event.set()
                        return False
                return True
            except Exception as exc:
                self.logger.warning(f"Reconnect attempt failed: {exc!r}")
                # Restore disconnected state so join()/RPC do not treat a
                # missing handle as a healthy connection (and so join does
                # not hang on a cleared _stop_event).
                with self._stop_lock:
                    if self._conn_num is not None:
                        try:
                            self._release_connection()
                        except Exception:
                            pass
                    self._disconnected = True
                    self._connection_error = saved_error
                    self._stop_event.set()
                return False

    def _close_connection(self) -> None:
        """Stop for good: detach from the dispatcher, then destroy the native
        connection.

        Idempotent and safe to call from multiple threads.  Two invariants:

        * The full teardown is serialised by ``_stop_lock`` so concurrent
          callers (e.g. user thread + disconnect watcher) cannot both call
          ``dfcore.stopClient`` on the same handle (double-free).

        * ``_stop_event`` is flipped **last**, after every resource has been
          released.  Anyone waiting on it (notably ``join()``) is therefore
          guaranteed to observe a fully-stopped node — no half-torn-down race
          window where ``_conn_num`` is still set.
        """
        self._intentionally_stopped = True
        with self._stop_lock:
            self._release_connection()
            self._stop_event.set()

    def _release_connection(self) -> None:
        """Detach from the dispatcher and free the native connection.

        Callers hold ``_stop_lock``.
        """
        if self._task_dispatcher:
            self._task_dispatcher.stop_for_connection(self)
        if self._conn_num is not None:
            conn_num = self._conn_num
            invalidate_members(conn_num)
            try:
                dfcore.stopClient(conn_num)
            finally:
                # Also drops what a reader stored while the handle was closing.
                invalidate_members(conn_num)
            self._conn_num = None


class ServiceNodeMixin:
    """What :class:`ServiceNode` and its async counterpart share.

    ``server_mode`` is ``SERVICE`` for a node that listens and ``None`` for one
    that is connected to a router, where it is not a server.
    """

    _kind = "service"

    def __init__(
        self,
        hosted: Any,
        *,
        mode: Optional[ServerMode],
        transport: TransportArg,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: Optional[Runtime | str] = None,
    ) -> None:
        transports = normalize_transports(transport)
        if mode is None and len(transports) > 1:
            raise InitializationError(
                "connect_to_router() takes the one address of the router, "
                f"got {len(transports)} transports"
            )
        self.hosted = hosted
        self.server_mode = mode
        self.serdes = _coerce_serdes(serdes)
        # A forked child has a copy of this object, but not of the node.
        self._pid = os.getpid()
        self._announce_lock = threading.Lock()
        super().__init__()
        try:
            self._configure(transports, runtime, auth_token)
        except BaseException:
            # Nobody will ever stop this node.
            release_signal_handler(self._signal_stop)
            raise

    @property
    def alive(self) -> bool:
        """Running, and neither stopped by a signal nor cut off from its
        router."""
        return (
            self._conn_num is not None
            and not self._disconnected
            and not self._intentionally_stopped
            and self._pid == os.getpid()
        )

    @property
    def info(self) -> str:
        """Human-readable listen addresses, or the router's address."""
        if self.server_mode is None:
            return f"router: {self._transports[0].describe()}"
        return super().info

    def announce(self) -> None:
        """Tell the router, or the clients still to come, what this node
        offers now."""
        # One at a time, so that the last one sent names everything.
        with self._announce_lock:
            conn_num, names = self._conn_num, self._exposed_names()
            if conn_num is None:
                return
            if self.server_mode is None:
                RpcProxy._process_client_handshake(conn_num, names)
            else:
                RpcProxy._advertise_service_methods(conn_num, names)

    def announce_quietly(self) -> None:
        """:meth:`announce` where nobody waits for it to succeed.  A node cut
        off from its router announces everything when it reconnects."""
        try:
            self.announce()
        except Exception as exc:
            if not self._disconnected:
                self.logger.warning(f"Could not announce the methods: {exc}")

    def refresh(self) -> None:
        """Offer the functions given to a service since it started."""
        self.hosted.refresh()
        self.announce_quietly()

    def _check_peer(self, peer_type: str) -> None:
        if peer_type != "router":
            raise InitializationError(
                f"the peer is a {peer_type}, not a router; "
                "only a Client can connect to a Service"
            )

    @property
    def _finished(self) -> bool:
        """Stopped, and not merely cut off from its router."""
        return self._stop_event.is_set() and (
            self._intentionally_stopped or not self._disconnected
        )


class ServiceNode(
    ServiceNodeMixin, ConnectionMixin, Application[MultipleTransportMixin], ServerMixin
):
    """Listens, or connects to a router, for the services it hosts.

    Internal: :class:`~daffi.Service` creates it and shares it between the
    services on one address.
    """

    workers_class = WorkerThreads

    def start(self) -> None:
        if self.server_mode is None:
            self._open_connection()
        else:
            super().start()

    def stop(self, *_, **__) -> None:
        if self._pid != os.getpid():
            return
        try:
            if self.server_mode is None:
                self._close_connection()
            else:
                super().stop()
        finally:
            self.hosted.close()


def join_nodes(nodes: "list[ServiceNode]") -> None:
    """Block until all of *nodes* are stopped, reconnecting the ones that lose
    their router."""
    while waiting := [node for node in nodes if not node._finished]:
        for node in waiting:
            if not node._disconnected:
                continue
            error = node._connection_error
            node.logger.info("Connection to the router lost; reconnecting once...")
            if not node._try_reconnect() and not node._intentionally_stopped:
                raise error or Disconnected("The router disconnected.")
        waiting[0]._stop_event.wait(SIGNAL_POLL_S)


class CallerMixin:
    """What :class:`Client` and :class:`~daffi.aio.AsyncClient` share."""

    # A subclass can set it, like ``service_name`` of a service.
    client_name: Optional[str] = None

    @property
    def info(self) -> str:
        """Human-readable connection string (includes the connection type once
        the handshake has completed)."""
        if self.transport is None:
            return "not connected"
        described = self.transport.describe()
        type_part = (
            f", type: {self._conn_type!r}" if self._conn_type is not None else ""
        )
        return f"transport: {described}{type_part}"


class Client(CallerMixin, ConnectionMixin, Application[SingleTransportMixin]):
    """Connects to a :class:`Router` or a stand-alone :class:`Service` and
    calls the methods that services offer.

    A client offers nothing itself; that is what a :class:`~daffi.Service` is
    for.

    Example::

        client = Client(client_name="my-client")
        conn = client.connect(TCPTransport("127.0.0.1", 5000))
        result = conn.rpc("calc", timeout=5).add(1, 2)
        client.stop()
    """

    def __init__(
        self,
        *,
        client_name: Optional[str] = None,
        serde: Optional[SerdeFormat] = None,
    ) -> None:
        """
        Args:
            client_name: Name of this client among its peers.  When omitted,
                        the ``client_name`` of the class, else a generated
                        one.  Must be unique: a newer connection takes the
                        place of an older one of the same name.
            serde:      The :class:`SerdeFormat` of every call that does not
                        name its own.  When omitted, calls use MSGPACK and
                        streams OPAQUE.
        """
        self.serde = _coerce_serde(serde)
        super().__init__(name=client_name or self.client_name)
        self.client_name = self.name

    def connect(
        self,
        transport: Transport,
        *,
        auth_token: Optional[str] = None,
        runtime: Optional[Runtime | str] = None,
    ) -> "ClientConnection":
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
        self._open_connection()
        return ClientConnection(self)

    def join(self):
        """Block until stopped; attempt one reconnect on a background disconnect.

        Overrides :meth:`Application.join` so that an unexpected disconnect
        while this call is blocking triggers a single reconnection attempt
        instead of immediately surfacing the error.  On success the method
        returns normally — the caller may call :meth:`join` again to keep
        blocking or issue new RPC calls.  On failure the original disconnect
        error is re-raised.
        """
        self._joining = True
        try:
            if not self._disconnected:
                self._wait_stopped()
        finally:
            self._joining = False

        if self._disconnected:
            err = self._connection_error
            self.logger.info(
                "Connection lost while joining; attempting one reconnect..."
            )
            if self._try_reconnect():
                return  # reconnected — caller can re-join or proceed
            if err is not None:
                raise err
            return

        if self._connection_error is not None:
            raise self._connection_error

    def stop(self, *_, **__):
        """Stop the client and destroy its native connection.

        Idempotent and safe to call from multiple threads.
        """
        self._close_connection()
