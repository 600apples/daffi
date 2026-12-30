"""
Background threads that run the incoming calls of the methods a node offers.

Notification strategy
---------------------
For Service connections the native layer writes to a per-connection
``os.eventfd`` (Linux) or pipe (macOS / other) whenever a new message is pushed
onto the queue the poller reads.  The poller thread blocks in one long-lived
``selectors.DefaultSelector`` over all registered fds — zero CPU when idle,
sub-millisecond wake latency.

A Service connected to a Router is a client connection to the native layer
and is served the same way.  A Client executes no callbacks: the poller only
waits for its disconnect, eviction, handshake and member notices.

Execution
---------
The native layer queues the calls of each service apart, in a lane, and the
workers of that service (see :mod:`daffi._workers`) take them from there
without the poller.  So no service holds up another, or the notices of a
connection.  What is left to the poller: the notices, calls nobody offers, and
calls that came before the lane was open.  It never runs one itself.
"""

import json
import os
import selectors
import sys
import threading
from queue import SimpleQueue
from threading import Thread, Event
from typing import Any, Callable, NamedTuple

from . import _workers, dfcore
from daffi._serialization import Serializer, SerdeFormat
from daffi._wakeup import LifecycleSignal, WakeupFd, note_descriptors
from daffi._bindings import (
    invalidate_members,
    set_request_fd,
    set_lifecycle_fd,
    MessageFlag,
)
from daffi.exceptions import Evicted, SerdeNotAllowed
from daffi._rpc_proxy import RpcProxy, connection_lost_error

_tblib_installed = False
try:
    import tblib.pickling_support

    tblib.pickling_support.install()
    _tblib_installed = True
except ImportError:
    # tblib is optional; without it, exception tracebacks in RPC errors will
    # not be picklable and will arrive without a full remote stack trace.
    pass


# A plain int is cheaper to get at than an enum member; every call does.
_RESPONSE = int(MessageFlag.RESPONSE)

# (is a server, conn_num).  The native layer numbers servers and clients
# separately, so a Service and a Client of one process can hold the same
# conn_num; the number alone does not identify a connection here.
_ConnKey = tuple[bool, int]


def _conn_key(connection) -> "_ConnKey | None":
    """The dispatcher's key for *connection*; None without a native handle."""
    conn_num = getattr(connection, "_conn_num", None)
    if conn_num is None:
        return None
    return bool(connection.server_mode), conn_num


class _ConnEntry(NamedTuple):
    """All fd-related state for one registered connection."""

    conn: Any
    wakeup: WakeupFd  # task-arrival channel (eventfd on Linux, pipe on macOS)
    lifecycle: WakeupFd  # lifecycle / stop channel (always a pipe)


class _Plan(NamedTuple):
    """How the poller serves one connection; fixed when it is registered."""

    take: Callable  # native: next queued task of this connection, or None
    server_mode: bool
    accepted: frozenset
    exposed: Any


class EventType(str):
    """String constants for the two peer-lifecycle event types emitted by daffi."""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"


# One poller for the whole process. A poller thread per client makes a few
# thousand clients exhaust the OS thread cap before they have done any work.
# Workers are never shared: every service has its own.
_shared_dispatcher: "TaskDispatcher | None" = None
_shared_dispatcher_lock = threading.Lock()


def shared_dispatcher() -> "TaskDispatcher":
    """Return the process-wide poller."""
    global _shared_dispatcher
    with _shared_dispatcher_lock:
        if _shared_dispatcher is None:
            _shared_dispatcher = TaskDispatcher()
        return _shared_dispatcher


def _drop_shared_dispatcher_after_fork() -> None:
    """The child keeps the object and loses the poller thread.

    macOS does not give the child the parent's kqueue, so the inherited
    selector cannot be waited on. Drop it. The next connection in the child
    opens its own. The parent is unchanged.
    """
    global _shared_dispatcher, _shared_dispatcher_lock
    old = _shared_dispatcher
    _shared_dispatcher = None
    _shared_dispatcher_lock = threading.Lock()
    if old is None:
        return
    try:
        old._close_selector()
    except Exception:
        pass
    channels = [old._control]
    for entry in old._conns.values():
        channels.append(entry.wakeup)
        channels.append(entry.lifecycle)
    for channel in channels:
        try:
            channel.close()
        except Exception:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_drop_shared_dispatcher_after_fork)


def _accepted(connection) -> frozenset:
    """The request formats *connection* accepts (``serdes=``)."""
    return getattr(connection, "serdes", SerdeFormat.ALL)


def _handle_lifecycle_signal(conn, conn_num: int, reason: bytes) -> None:
    """React to a lifecycle byte written by the native layer into the
    lifecycle fd of a Client, or of a Service on a router.  Executed inline
    on the poller thread.

    ``LifecycleSignal.INIT`` re-runs the handshake and returns normally.

    A disconnect or eviction stores the error on *conn*; in-flight calls
    already learnt it from the native wait.  A thread parked in ``join()``
    is woken and makes the reconnect attempt itself.  Nothing is stopped
    here: ``stop()`` would mark the client as shut down on purpose, which
    forbids that reconnect, and could tear down the new connection.
    """
    if reason == LifecycleSignal.INIT:
        Thread(
            target=_run_init_handshake,
            args=(conn, conn_num),
            name="daffi-init",
            daemon=True,
        ).start()
        return

    if reason == LifecycleSignal.NORMAL:
        _stop_in_background(conn)
        return

    evicted = reason == LifecycleSignal.EVICTED
    if not evicted and isinstance(conn._connection_error, Evicted):
        # The server closes an evicted connection; that close is not news.
        return
    err = connection_lost_error(evicted, conn.name)
    conn._connection_error = err
    conn._disconnected = True

    if conn._joining:
        conn._stop_event.set()
    else:
        conn.logger.error(f"Error in connection {conn_num}: {err}")


def _run_init_handshake(conn, conn_num: int) -> None:
    try:
        RpcProxy._process_client_handshake(conn_num, conn._exposed_names())
    except Exception:
        conn.logger.exception("INIT handshake failed")


def _stop_in_background(conn) -> None:
    Thread(target=conn.stop, name="daffi-stop", daemon=True).start()


def _error_result(serde: "SerdeFormat") -> "tuple[tuple, int, SerdeFormat]":
    """Describe the exception being handled as an ERROR reply.

    OPAQUE has no structure to carry it, so OPAQUE errors go out as JSON.
    """
    if serde == SerdeFormat.OPAQUE:
        serde = SerdeFormat.JSON
    err_type, err_obj, tb = sys.exc_info()
    # Without tblib a traceback cannot be pickled.
    include_tb = _tblib_installed and serde == SerdeFormat.PICKLE
    result = (
        err_type.__name__,
        err_type.__module__,
        str(err_obj),
        tb if include_tb else None,
    )
    return result, MessageFlag.ERROR, serde


def _exposed(connection) -> Any:
    """The services *connection* runs, or None."""
    return getattr(connection, "hosted", None)


def _not_offered(func_name: str) -> LookupError:
    return LookupError(f"Method {func_name!r} is not offered.")


def _check_serde(serde: int, accepted: frozenset) -> None:
    """Refuse a request before its payload is decoded: unpickling is enough
    to run the sender's code."""
    if serde not in accepted:
        raise SerdeNotAllowed(
            f"This node does not accept {SerdeFormat.name_of(serde)} requests "
            f"(its serdes= does not include that format)."
        )


def _reply_serde(serde: int, accepted: frozenset) -> int:
    """Format for the reply to a request in *serde*: a refused format is
    answered in JSON."""
    return serde if serde in accepted else SerdeFormat.JSON


def _invoke_callback(
    cb: Any,
    serde: "SerdeFormat",
    data: bytes,
    accepted: frozenset = SerdeFormat.ALL,
) -> "tuple[Any, int, SerdeFormat]":
    """Deserialise *data*, call the executor *cb*, and return the outcome.

    Returns:
        ``(result, flag, serde)`` where *flag* is ``MessageFlag.RESPONSE`` on
        success or ``MessageFlag.ERROR`` on failure (see :func:`_error_result`).
    """
    try:
        if serde not in accepted:
            _check_serde(serde, accepted)
        if cb.is_coroutine:
            raise TypeError(
                f"Method {cb.name!r} is an async def coroutine and cannot be "
                "offered by a daffi.Service. Use daffi.aio.AsyncService instead."
            )
        return Serializer.invoke(serde, cb, data), _RESPONSE, serde
    except BaseException:
        # sys.exit() too: it would end the worker, and the caller would wait.
        return _error_result(_reply_serde(serde, accepted))


def _refusal(error: Exception, serde: int, accepted: frozenset) -> tuple:
    """The outcome of a call that is not run, because of *error*."""
    try:
        raise error
    except Exception:
        return _error_result(_reply_serde(serde, accepted))


def _encode_reply(result: Any, flag: int, serde: "SerdeFormat") -> tuple:
    """``(data, is_bytes, flag, serde)`` for a reply.  A result that cannot
    be serialised becomes a JSON error describing why."""
    try:
        data, is_bytes = Serializer.serialize(serde, result)
        return data, is_bytes, flag, serde
    except Exception:
        error, flag, serde = _error_result(SerdeFormat.JSON)
        data, is_bytes = Serializer.serialize(serde, error)
        return data, is_bytes, flag, serde


def _run_call(
    live: Callable[[], bool], conn, conn_num: int, plan: _Plan, task: tuple, cb: Any
) -> None:
    """Worker thread: run *task* with the executor *cb* and send the reply."""
    # The connection may be gone since the call was queued.
    if not live():
        return
    uuid, data, _, serde, transmitter, _, func_name, return_result = task
    if cb is None:
        outcome = _refusal(_not_offered(func_name), serde, plan.accepted)
    else:
        outcome = _invoke_callback(cb, serde, data, plan.accepted)
    # A connection stopped during the call gets no reply.
    if return_result and live():
        _send_reply(
            plan.server_mode,
            conn_num,
            uuid,
            transmitter,
            func_name,
            outcome,
            conn.logger,
        )


def _send_reply(
    server_mode: bool,
    conn_num: int,
    uuid: int,
    transmitter: str,
    func_name: str,
    outcome: tuple,
    logger,
) -> None:
    data, is_bytes, flag, serde = _encode_reply(*outcome)
    try:
        (dfcore.sendMessageFromServer if server_mode else dfcore.sendMessageFromClient)(
            data, uuid, flag, serde, is_bytes, transmitter, func_name, False, conn_num
        )
    except Exception as exc:
        logger.warning(
            f"Could not send the result of {func_name!r} to {transmitter!r}: {exc}"
        )


class _Call:
    """One incoming call."""

    __slots__ = ("_live", "_conn", "_conn_num", "_plan", "_task", "_cb", "size")

    def __init__(self, live, conn, conn_num: int, plan: _Plan, task, cb) -> None:
        self._live = live
        self._conn = conn
        self._conn_num = conn_num
        self._plan = plan
        self._task = task
        self._cb = cb
        self.size = len(task[1])

    def run(self) -> None:
        _run_call(
            self._live, self._conn, self._conn_num, self._plan, self._task, self._cb
        )

    def refuse(self, error: Exception) -> None:
        uuid, _, _, serde, transmitter, _, func_name, return_result = self._task
        if return_result and self._live():
            outcome = _refusal(error, serde, self._plan.accepted)
            _send_reply(
                self._plan.server_mode,
                self._conn_num,
                uuid,
                transmitter,
                func_name,
                outcome,
                self._conn.logger,
            )


class _Lane:
    """The calls of one service on one connection, for its workers."""

    __slots__ = ("_live", "_conn", "_conn_num", "_plan", "_id")

    def __init__(self, live, conn, conn_num: int, plan: _Plan, service: str) -> None:
        self._live = live
        self._conn = conn
        self._conn_num = conn_num
        self._plan = plan
        self._id = dfcore.openTaskLane(
            plan.server_mode,
            conn_num,
            service,
            _workers.MAX_PENDING,
            _workers.MAX_PENDING_BYTES,
        )

    def serve(self) -> bool:
        """Worker thread: run calls until :meth:`wake` or :meth:`close`.
        Returns whether there can be more."""
        take = dfcore.takeTask
        live, conn, conn_num, plan = self._live, self._conn, self._conn_num, self._plan
        server_mode, method, lane = plan.server_mode, plan.exposed.get, self._id
        while True:
            try:
                task = take(server_mode, conn_num, lane, True)
            except Exception:
                # The native layer has already dropped that message.
                conn.logger.exception("Could not read a queued task")
                continue
            if not task:
                return task is None
            try:
                _run_call(live, conn, conn_num, plan, task, method(task[6]))
            except Exception:
                conn.logger.exception("Task dispatch failed")
            # An idle worker must not keep the last payload alive.
            del task

    def wake(self) -> None:
        """Make one worker return from :meth:`serve`."""
        dfcore.wakeTaskLane(self._plan.server_mode, self._conn_num, self._id)

    def close(self) -> None:
        dfcore.closeTaskLane(self._plan.server_mode, self._conn_num, self._id)

    def refuse_rest(self, error: Exception) -> None:
        """After :meth:`close`: answer the calls still in the lane."""
        while True:
            try:
                task = dfcore.takeTask(
                    self._plan.server_mode, self._conn_num, self._id, False
                )
            except Exception:
                self._conn.logger.exception("Could not read a queued task")
                continue
            if not task:
                return
            _Call(
                self._live, self._conn, self._conn_num, self._plan, task, None
            ).refuse(error)


class TaskDispatcher:
    """Polls the server and client connections of the process, and opens the
    lanes their calls reach the workers by."""

    def __init__(self) -> None:
        self.connections: set = set()
        self.pollers = (
            dfcore.getMessageForClientWorker,
            dfcore.getMessageForServerWorker,
        )

        self.stop_event = Event()
        # _ConnKey → _Plan, set while the connection is registered.
        self._plans: dict[_ConnKey, _Plan] = {}
        # Poller thread — always a Thread; None until first start_for_connection.
        self._poller: "Thread | None" = None
        self._poller_lock = threading.Lock()
        # Whether ``_poller`` is past its selector (handing out calls and
        # handling lifecycle notices).  Only then may another thread take over
        # polling without waiting for it.  Written under ``_poller_lock``.
        self._dispatching = False
        # Set whenever ``_rfd_to_key`` changes, so the poller only
        # compares it with the selector after a change.
        self._fds_dirty = True
        # Peer events, run in arrival order on one thread of their own.
        self._events: SimpleQueue = SimpleQueue()
        self._event_worker: "Thread | None" = None
        self._event_worker_lock = threading.Lock()
        # Stays open for the life of the dispatcher. Writing it wakes the
        # poller so it can register a new connection, or drop an fd from
        # kqueue before that fd is closed. Closing an fd a kqueue is still
        # waiting on is undefined on macOS.
        self._control = WakeupFd(pipe=True)
        self._retire_lock = threading.Lock()
        # fds (with their close) the poller must drop and close.  Only
        # accepted while ``_poller_running``; afterwards the closer closes.
        self._retired: list[tuple[int, Any]] = []
        self._poller_running = False

        # _ConnKey → _ConnEntry  (all fd-related state for a connection)
        self._conns: dict[_ConnKey, _ConnEntry] = {}
        # read_fd → _ConnKey  (covers both wakeup and lifecycle fds; used to
        # route readable events back to the right _ConnEntry without scanning)
        self._rfd_to_key: dict[int, _ConnKey] = {}
        # One selector for the life of the poller. Rebuilt only when an fd
        # disappears out from under a wait (see handle_task_queue).
        self._selector: selectors.BaseSelector | None = None
        self._selector_fds: set[int] = set()

    def stop_for_connection(self, connection) -> None:
        """Deregister *connection*; the last one also stops the poller.

        Returns at once.  A callback still running is abandoned, and its
        reply is dropped.  Closing an fd a kqueue is still waiting on is
        undefined on macOS, so while the poller runs it closes the fds
        itself (see :meth:`_retire`).
        """
        key = _conn_key(connection)
        # The poller stays up while anyone is left.
        if key is not None:
            self._plans.pop(key, None)
        hosted = _exposed(connection)
        if hosted is not None:
            hosted.unbind()
        # Deciding to stop and adding a connection share one lock, so a
        # connection added meanwhile either keeps this poller or starts a
        # new one; it is never left with a poller that is exiting.
        with self._poller_lock:
            self.connections.discard(connection)
            if not self.connections:
                self.stop_event.set()
        # Wakeup first, then lifecycle: the native layer gives each fd up
        # before it is closed.
        self._deregister_fds(key)
        self._close_lifecycle(key)
        self._control.signal()

    def _retire(self, fd: int, close) -> None:
        """Unregister *fd* from the poller's selector, then call *close*.

        While the poller runs, the close is handed to it and nobody waits.
        """
        if threading.current_thread() is self._poller:
            self._forget_fd(fd)
            close()
            return
        with self._retire_lock:
            handed_off = self._poller_running
            if handed_off:
                self._retired.append((fd, close))
        if handed_off:
            self._control.signal()
        else:
            close()

    def _release_retired(self) -> None:
        """Poller thread: unregister and close the fds handed to it."""
        with self._retire_lock:
            pending, self._retired = self._retired, []
        for fd, close in pending:
            self._forget_fd(fd)
            close()

    def _forget_fd(self, fd: int) -> None:
        if self._selector is not None:
            try:
                self._selector.unregister(fd)
            except (KeyError, ValueError, OSError):
                pass
        self._selector_fds.discard(fd)

    def _deregister_fds(self, key) -> None:
        """Close the wakeup fd of connection *key* and remove it from the reverse map.

        The native layer gives the fd up first, so it never writes to a
        closed (or reused) descriptor.  The lifecycle fd is left open here —
        it is closed by :meth:`_close_lifecycle` only after the poller has
        exited.
        """
        if key is None:
            return
        entry = self._conns.get(key)
        if entry is not None:
            server_mode, conn_num = key
            set_request_fd(conn_num, -1, server_mode=server_mode)
            fd = entry.wakeup.read_fd
            self._rfd_to_key.pop(fd, None)
            self._fds_dirty = True
            self._retire(fd, entry.wakeup.close)

    def _close_lifecycle(self, key) -> None:
        """Close the lifecycle fd and remove the entire entry for *key*.

        The poller unregisters the fd before it is closed. After the poller
        has exited the close happens immediately.
        """
        entry = self._conns.pop(key, None)
        if entry is not None:
            server_mode, conn_num = key
            if not server_mode:
                set_lifecycle_fd(conn_num, -1)
            fd = entry.lifecycle.read_fd
            self._rfd_to_key.pop(fd, None)
            self._fds_dirty = True
            self._retire(fd, entry.lifecycle.close)

    def start_for_connection(self, connection) -> None:
        """Register *connection* and make sure a poller runs."""
        assert connection._conn_num is not None
        key = _conn_key(connection)
        server_mode, conn_num = key
        self._plans[key] = self._plan(connection)

        wakeup = WakeupFd()
        try:
            # Lifecycle fd is always a pipe so reason bytes survive the
            # round-trip.  Only Client connections hand the write end to the
            # native layer.
            lc = WakeupFd(pipe=True)
        except BaseException:
            wakeup.close()
            raise

        entry = _ConnEntry(conn=connection, wakeup=wakeup, lifecycle=lc)
        self._conns[key] = entry
        self._rfd_to_key[wakeup.read_fd] = key
        self._rfd_to_key[lc.read_fd] = key
        self._fds_dirty = True

        # The connection is registered before the native layer gets the fd:
        # a wakeup for a connection the poller does not know yet would be
        # drained and lost, and the queue signals only once.
        self._admit(connection)

        # Before the poller hears of any call: those that came already move
        # into the lanes.
        if self._plans[key].exposed is not None:
            self._plans[key].exposed.bind(self._lanes(connection, key, entry))

        set_request_fd(conn_num, wakeup.write_fd, server_mode=server_mode)
        if not server_mode:
            set_lifecycle_fd(conn_num, lc.write_fd)
        # The poller may already be blocked in select. This wakes it so the
        # new fds are registered before the next wait.
        self._control.signal()

    def _lanes(self, connection, key, entry) -> "Callable[[str], _Lane | None]":
        plan = self._plans[key]

        def live() -> bool:
            return self._conns.get(key) is entry

        def open_lane(service: str) -> "_Lane | None":
            try:
                return _Lane(live, connection, key[1], plan, service)
            except ValueError:  # The native connection is gone.
                return None

        return open_lane

    def _plan(self, connection) -> _Plan:
        return _Plan(
            take=self.pollers[bool(connection.server_mode)],
            server_mode=bool(connection.server_mode),
            accepted=_accepted(connection),
            exposed=_exposed(connection),
        )

    def _admit(self, connection) -> None:
        """Add *connection* and make sure a poller is running for it.

        A poller that the last connection is stopping is not waited for
        while it is busy: a new one takes over.  One still at its selector
        exits as soon as it is woken; that wait happens without the lock.
        """
        while True:
            with self._poller_lock:
                self.connections.add(connection)
                poller = self._poller
                if poller is not None and poller.is_alive():
                    if not self.stop_event.is_set():
                        return
                    if (
                        not self._dispatching
                        and poller is not threading.current_thread()
                    ):
                        exiting = poller
                    else:
                        exiting = None
                else:
                    exiting = None
                if exiting is None:
                    self.stop_event.clear()
                    self._start_poller()
                    return
            self._control.signal()
            exiting.join()

    def _start_poller(self) -> None:
        """Make a new thread ``_poller``.  Callers hold ``_poller_lock``.

        The thread it replaces, if any, is past its selector and never goes
        back to it, so the selector passes to the new thread as it is.
        """
        previous = self._poller
        with self._retire_lock:
            self._poller_running = True
        self._poller = poller = Thread(
            target=self.handle_task_queue, name="daffi-poller", daemon=True
        )
        self._dispatching = False
        try:
            poller.start()
        except BaseException:
            self._poller = previous
            if previous is None or not previous.is_alive():
                self._shut_selector()
            else:
                self._dispatching = True
            raise

    # ------------------------------------------------------------------

    def handle_task_queue(self) -> None:
        """Wait for native notifications, then hand out what has arrived:
        EVENTS messages to the event thread (see :meth:`_dispatch_event`),
        calls that are in no lane to the workers of their service.

        Disconnect fds are also monitored here.  When one fires the registered
        callback is invoked directly in this thread.

        I/O multiplexing strategy
        -------------------------
        The poller uses one ``selectors.DefaultSelector`` (kqueue on macOS,
        epoll on Linux) with ``timeout=None`` (infinite wait).  This has two
        advantages over ``select.select``:

        1. **No fd-number limit.** ``select.select`` silently misbehaves or
           raises ``ValueError`` when any fd number ≥ 1024 (macOS / POSIX
           ``FD_SETSIZE``).  With N router-connected clients each holding 7-9
           fds this threshold is reached around N = 110-140.  kqueue and epoll
           have no such limitation.

        2. **Zero idle GIL pressure.** A fixed poll interval (e.g. 1 ms)
           forces every idle poller to wake up, acquire the GIL, find nothing
           to do, and sleep again — with N clients this creates N spurious GIL
           acquisitions per millisecond, starving the main thread.  With
           ``timeout=None`` idle threads stay fully asleep.

        The selector stays open for the life of the poller.  Descriptors are
        registered when a connection is added and dropped when it leaves, so a
        call does not pay for a new kqueue plus ``kevent``/``epoll_ctl`` on
        every wakeup.  If a wait fails because an fd was closed underneath it,
        the selector is discarded and the next iteration registers whatever
        is still in the map.

        Shutdown sets ``stop_event`` and signals the control pipe, which makes
        the selector return; the loop then sees ``stop_event``.
        """
        try:
            self._poll_loop()
        finally:
            # A thread that was replaced leaves the selector to its successor.
            with self._poller_lock:
                if self._poller is threading.current_thread():
                    self._shut_selector()

    def _shut_selector(self) -> None:
        """Close the selector and the fds handed to the poller for closing.
        Callers hold ``_poller_lock`` and no thread polls any more."""
        self._close_selector()
        # The selector is shut, so closing is no longer racing a wait.
        with self._retire_lock:
            self._poller_running = False
            pending, self._retired = self._retired, []
        for _, close in pending:
            close()

    def _poll_loop(self) -> None:
        me = threading.current_thread()
        while True:
            with self._poller_lock:
                if self._poller is not me or self.stop_event.is_set():
                    return
                self._dispatching = False
            if not self._sync_selector():
                # No fds yet (or all of them failed to register). Don't spin.
                self.stop_event.wait(0.001)
                continue
            assert self._selector is not None
            try:
                events = self._selector.select(timeout=None)
                readable = {key.fd for key, _ in events}
            except (OSError, ValueError):
                # OSError: an fd was closed under the wait. ValueError: the
                # kqueue object itself was closed (a forked child, or stop).
                self._close_selector()
                continue

            if self._control.read_fd in readable:
                self._control.drain()
                self._release_retired()
                readable.discard(self._control.read_fd)

            with self._poller_lock:
                if self._poller is not me or self.stop_event.is_set():
                    return
                # From here on another thread may take over polling.
                self._dispatching = True

            # --- Dispatch all readable fds in one pass ---
            notified: list = []
            for rfd in readable:
                if self._poller is not me:
                    # Replaced: what is left unread stays readable for the
                    # new poller.
                    return
                key = self._rfd_to_key.get(rfd)
                if key is None:
                    continue
                entry = self._conns.get(key)
                if entry is None:
                    continue
                if rfd == entry.lifecycle.read_fd:
                    reason = entry.lifecycle.read(1)
                    if not reason:
                        continue
                    try:
                        _handle_lifecycle_signal(entry.conn, key[1], reason)
                    except Exception:
                        entry.conn.logger.exception("Lifecycle handling failed")
                elif rfd == entry.wakeup.read_fd:
                    entry.wakeup.drain()
                    if entry.conn not in notified:
                        notified.append(entry.conn)

            for conn in notified:
                if self._poller is not me:
                    return
                if conn in self.connections:
                    self._drain_tasks(conn, me)

    def _drain_tasks(self, conn, me: Thread) -> None:
        """Take every queued task of *conn*.

        The native layer signals the fd once and not again until the queue
        has been seen empty, so this must keep going until it is: one failing
        task is logged and the rest still run.
        """
        conn_num = conn._conn_num
        plan = self._plans.get(_conn_key(conn)) or self._plan(conn)
        take = plan.take
        while (
            conn in self.connections
            and not self.stop_event.is_set()
            and self._poller is me
        ):
            try:
                task = take(conn_num)
            except Exception:
                # The native layer has already dropped that message.
                conn.logger.exception("Could not read a queued task")
                continue
            if task is None:
                return
            try:
                self._dispatch_task(conn, conn_num, task, plan)
            except Exception:
                conn.logger.exception("Task dispatch failed")

    def _dispatch_task(self, conn, conn_num: int, task: tuple, plan: _Plan) -> None:
        _, data, flag, *_, func_name, _ = task
        if flag == MessageFlag.EVENTS:
            self._dispatch_event(conn, json.loads(data))
            return
        cb = plan.exposed.get(func_name) if plan.exposed is not None else None
        key = _conn_key(conn)
        entry = self._conns.get(key)
        if entry is None:
            return
        call = _Call(
            lambda: self._conns.get(key) is entry, conn, conn_num, plan, task, cb
        )
        error = _not_offered(func_name) if cb is None else cb.workers.submit(call)
        if error is not None:
            call.refuse(error)

    def _sync_selector(self) -> bool:
        """Make the long-lived selector match ``_rfd_to_key``.

        Returns whether at least one fd is registered.  Without a change to
        the map since the last call this costs nothing.
        """
        if self._selector is not None and not self._fds_dirty:
            return bool(self._selector_fds)
        # Cleared before the map is read: a change made meanwhile sets it again.
        self._fds_dirty = False
        current = set(self._rfd_to_key)
        current.add(self._control.read_fd)
        if self._selector is None:
            note_descriptors(1)
            try:
                self._selector = selectors.DefaultSelector()
            except BaseException:
                note_descriptors(-1)
                raise
        for fd in self._selector_fds - current:
            try:
                self._selector.unregister(fd)
            except (KeyError, ValueError, OSError):
                pass
        watched = set(current)
        for fd in current - self._selector_fds:
            try:
                self._selector.register(fd, selectors.EVENT_READ)
            except (ValueError, OSError):
                watched.discard(fd)
        self._selector_fds = watched
        return bool(watched)

    def _close_selector(self) -> None:
        selector = self._selector
        self._selector = None
        self._selector_fds = set()
        if selector is not None:
            selector.close()
            note_descriptors(-1)

    def _dispatch_event(self, conn, payload: dict) -> None:
        """Route an EVENTS payload to the typed handlers registered on *conn*.

        The member cache is invalidated here, on the poller.  The handlers
        run on the dispatcher's one event thread, never on the poller, in
        the order the events arrived (across every connection), so a slow
        handler delays later events but no callback.

        Routing rules
        -------------
        * ``EventType.CONNECTED``    → :attr:`_on_member_added_handlers`   (receives member name)
        * ``EventType.DISCONNECTED`` → :attr:`_on_member_removed_handlers` (receives member name)

        Both handler lists are iterated in registration order.
        """
        event_type: str = payload["type"]
        member: str = payload["member"]

        invalidate_members(getattr(conn, "_conn_num", None))
        if event_type == EventType.CONNECTED:
            handlers = conn._on_member_added_handlers
        elif event_type == EventType.DISCONNECTED:
            handlers = conn._on_member_removed_handlers
        else:
            return
        if not handlers:
            return
        if self._event_worker is None:
            with self._event_worker_lock:
                if self._event_worker is None:
                    worker = Thread(
                        target=self._run_events, name="daffi-event", daemon=True
                    )
                    worker.start()
                    self._event_worker = worker
        self._events.put((conn, event_type, member, tuple(handlers)))

    def _run_events(self) -> None:
        """Event thread body: run each event's handlers, one event at a time."""
        for conn, event_type, member, handlers in iter(self._events.get, None):
            for handler in handlers:
                try:
                    handler(member)
                except BaseException:  # sys.exit() too, see _invoke_callback.
                    conn.logger.exception(f"{event_type} handler {handler!r} failed")
