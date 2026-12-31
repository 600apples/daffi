"""
Async task dispatcher — mirrors ``daffi._task_dispatcher`` but uses asyncio
primitives throughout.

The native Zig layer communicates entirely via OS file-descriptors (eventfd /
pipes).  ``asyncio`` monitors raw fds with ``loop.add_reader()``, so the C
extension requires **zero changes** for async support.

Execution model
---------------
* The sync poller thread becomes a single ``asyncio.Task`` —
  :meth:`AsyncTaskDispatcher.handle_task_queue`.
* It hands every request to the workers of its service (see
  :mod:`daffi.aio._workers`), which run it in an ``asyncio.Task`` of its own.
  The poller never waits for one, so lifecycle signals, member events and the
  other services are handled meanwhile.
* Every fd has its own ``add_reader`` callback that records the fd as ready
  and wakes the poller, which then services exactly those fds.
* Coroutine methods are ``await``ed directly.  Sync ones run on daemon
  threads of their service, so a slow one never stalls the event loop.
* ``stop`` cancels whatever is still running and does not wait for it.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import os
from typing import Any

from .. import dfcore
from daffi._serialization import Serializer, SerdeFormat
from daffi._wakeup import WakeupFd, LifecycleSignal
from daffi._bindings import (
    set_request_fd,
    set_lifecycle_fd,
    invalidate_members,
    MessageFlag,
)
from daffi.exceptions import Evicted
from daffi._rpc_proxy import connection_lost_error
from daffi.aio._workers import DaemonExecutor
from daffi._task_dispatcher import (
    _ConnEntry,
    EventType,
    _accepted,
    _exposed,
    _check_serde,
    _error_result,
    _not_offered,
    _refusal,
    _reply_serde,
    _send_reply,
)

# Runs sync event handlers.
_event_executor: DaemonExecutor


def _new_event_executor() -> None:
    """A forked child has none of the parent's threads."""
    global _event_executor
    _event_executor = DaemonExecutor(
        min(32, (os.cpu_count() or 1) + 4), "daffi-aio-event"
    )


_new_event_executor()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_new_event_executor)


async def _invoke_callback_async(
    cb: Any,
    serde: SerdeFormat,
    data: bytes,
    accepted: frozenset = SerdeFormat.ALL,
) -> tuple:
    """Async counterpart of :func:`daffi._task_dispatcher._invoke_callback`."""
    try:
        _check_serde(serde, accepted)
        if serde == SerdeFormat.OPAQUE:
            call = functools.partial(cb, data)
        else:
            args, kwargs = Serializer.deserialize(serde, data)
            call = functools.partial(cb, *args, **kwargs)
        if cb.is_coroutine:
            result = await call()
        else:
            result = await asyncio.get_running_loop().run_in_executor(
                cb.workers.threads, call
            )
        return result, MessageFlag.RESPONSE, serde
    except asyncio.CancelledError:
        raise
    except (Exception, SystemExit):
        # sys.exit() would end the event loop, and the caller would wait.
        return _error_result(_reply_serde(serde, accepted))


class _Call:
    """One incoming call, on its way from the poller to a worker."""

    __slots__ = ("_dispatcher", "_entry", "_conn_num", "_task", "_cb", "size")

    def __init__(self, dispatcher, entry, conn_num: int, task: tuple, cb) -> None:
        self._dispatcher = dispatcher
        self._entry = entry
        self._conn_num = conn_num
        self._task = task
        self._cb = cb
        self.size = len(task[1])

    def live(self) -> bool:
        """Whether the connection it came from is still served."""
        return self._dispatcher._conns.get(self._conn_num) is self._entry

    def start(self) -> asyncio.Task:
        """Run it in a task, which is cancelled if the connection stops."""
        running = self._dispatcher._running
        task = asyncio.get_running_loop().create_task(self._run())
        running[task] = self._conn_num
        task.add_done_callback(lambda done: running.pop(done, None))
        return task

    async def _run(self) -> None:
        conn = self._entry.conn
        try:
            _, data, _, serde, *_ = self._task
            await self._reply(
                await _invoke_callback_async(self._cb, serde, data, _accepted(conn))
            )
        except Exception:
            conn.logger.exception("Task execution failed")

    async def refuse(self, error: Exception) -> None:
        await self._reply(_refusal(error, self._task[3], _accepted(self._entry.conn)))

    def refuse_soon(self, error: Exception) -> None:
        if self.live():
            self._dispatcher._keep(asyncio.ensure_future(self.refuse(error)))

    async def _reply(self, outcome: tuple) -> None:
        uuid, _, _, _, transmitter, _, func_name, return_result = self._task
        # A connection stopped during the call gets no reply.
        if return_result and self.live():
            conn = self._entry.conn
            # The native send may block on a full socket buffer.
            await asyncio.get_running_loop().run_in_executor(
                conn._send_executor(),
                _send_reply,
                bool(conn.server_mode),
                self._conn_num,
                uuid,
                transmitter,
                func_name,
                outcome,
                conn.logger,
            )


class AsyncTaskDispatcher:
    """Async counterpart of :class:`~daffi._task_dispatcher.TaskDispatcher`.

    The public API (``start_for_connection`` / ``stop_for_connection``) mirrors
    the sync version except that ``stop_for_connection`` is ``async def``.
    """

    # Queued requests handed out before other tasks of the loop get a turn.
    BATCH = 64

    def __init__(self) -> None:
        self.connections: set = set()
        self.pollers = (
            dfcore.getMessageForClientWorker,
            dfcore.getMessageForServerWorker,
        )

        self._poller: asyncio.Task | None = None
        # Background tasks (stop() calls, INIT handshakes, event handlers)
        # started by the poller; held here until done.
        self._stop_tasks: set[asyncio.Task] = set()
        # Last event-handler task of each connection; the next one waits for it.
        self._event_tails: dict[int | None, asyncio.Task] = {}
        # Request tasks still running, with the conn_num they answer.
        self._running: dict[asyncio.Task, int] = {}
        self._conns: dict[int, _ConnEntry] = {}
        self._rfd_to_conn_num: dict[int, int] = {}
        self._ready: set[int] = set()
        self._kick: asyncio.Future | None = None

    # ------------------------------------------------------------------
    # Fd management
    # ------------------------------------------------------------------

    def _watch(self, fd: int, conn_num: int) -> None:
        self._rfd_to_conn_num[fd] = conn_num
        asyncio.get_running_loop().add_reader(fd, self._on_readable, fd)

    def _unwatch(self, fd: int) -> None:
        self._rfd_to_conn_num.pop(fd, None)
        self._ready.discard(fd)
        try:
            asyncio.get_running_loop().remove_reader(fd)
        except (OSError, ValueError):
            pass

    def _on_readable(self, fd: int) -> None:
        self._ready.add(fd)
        self._wake_poller()

    def _wake_poller(self) -> None:
        kick = self._kick
        if kick is not None and not kick.done():
            kick.set_result(None)

    def _deregister_fds(self, conn_num: int | None) -> None:
        """The native layer gives the fd up first, so it never writes to a
        closed (or reused) descriptor."""
        entry = self._conns.pop(conn_num, None)
        if entry is None:
            return
        set_request_fd(conn_num, -1, server_mode=bool(entry.conn.server_mode))
        self._unwatch(entry.wakeup.read_fd)
        entry.wakeup.close()
        if entry.conn.server_mode is None:
            set_lifecycle_fd(conn_num, -1)
        self._unwatch(entry.lifecycle.read_fd)
        entry.lifecycle.close()

    # ------------------------------------------------------------------
    # Connection registration
    # ------------------------------------------------------------------

    def start_for_connection(self, connection: Any) -> None:
        """Register *connection* and start the poller task if not running."""
        assert connection._conn_num is not None
        conn_num: int = connection._conn_num

        wakeup = WakeupFd()
        lc = WakeupFd(pipe=True)
        self._conns[conn_num] = _ConnEntry(conn=connection, wakeup=wakeup, lifecycle=lc)
        self._watch(wakeup.read_fd, conn_num)
        self._watch(lc.read_fd, conn_num)

        set_request_fd(
            conn_num, wakeup.write_fd, server_mode=bool(connection.server_mode)
        )
        if connection.server_mode is None:
            set_lifecycle_fd(conn_num, lc.write_fd)

        self.connections.add(connection)
        if self._poller is None:
            self._poller = asyncio.get_running_loop().create_task(
                self.handle_task_queue(), name="daffi-aio-poller"
            )

    async def stop_for_connection(self, connection: Any) -> None:
        """Deregister *connection*; the last one also cancels every task.

        Nothing is awaited: a callback still running is cancelled, or, if it
        is sync, abandoned on its thread, and its reply is dropped.
        """
        conn_num = getattr(connection, "_conn_num", None)
        self.connections.discard(connection)
        self._deregister_fds(conn_num)
        current = asyncio.current_task()
        last = not self.connections
        for task, owner in list(self._running.items()):
            if (last or owner == conn_num) and task is not current:
                task.cancel()
        if not last:
            return

        # A new poller may start while this one winds down; the old one exits
        # as soon as it sees it is no longer the current poller.
        poller, self._poller = self._poller, None
        self._wake_poller()
        if poller is not None and poller is not current:
            poller.cancel()

    # ------------------------------------------------------------------
    # Poller coroutine
    # ------------------------------------------------------------------

    async def handle_task_queue(self) -> None:
        """Service ready fds one at a time until this task is retired."""
        loop = asyncio.get_running_loop()
        me = asyncio.current_task()
        while self._poller is me:
            if not self._ready:
                self._kick = loop.create_future()
                try:
                    await self._kick
                finally:
                    self._kick = None
                continue
            await self._service(self._ready.pop())

    async def _service(self, fd: int) -> None:
        conn_num = self._rfd_to_conn_num.get(fd)
        entry = self._conns.get(conn_num) if conn_num is not None else None
        if entry is None:
            return
        if fd == entry.lifecycle.read_fd:
            reason = entry.lifecycle.read(1)
            if reason:
                try:
                    await self._handle_lifecycle_signal(entry.conn, conn_num, reason)
                except Exception:
                    entry.conn.logger.exception("Lifecycle handling failed")
        else:
            entry.wakeup.drain()
            await self._drain_tasks(entry.conn, conn_num)

    async def _drain_tasks(self, conn: Any, conn_num: int) -> None:
        """Take every queued task of *conn*.

        The native layer signals the fd once and not again until the queue
        has been seen empty, so this must keep going until it is.
        """
        poller = self.pollers[bool(conn.server_mode)]
        taken = 0
        while conn in self.connections:
            taken += 1
            if taken % self.BATCH == 0:
                await asyncio.sleep(0)
                continue
            try:
                task = poller(conn_num)
            except Exception:
                # The native layer has already dropped that message.
                conn.logger.exception("Could not read a queued task")
                continue
            if task is None:
                return
            try:
                await self._dispatch_task(conn, conn_num, task)
            except Exception:
                conn.logger.exception("Task dispatch failed")

    async def _dispatch_task(self, conn: Any, conn_num: int, task: tuple) -> None:
        _, data, flag, *_, func_name, _ = task
        if flag == MessageFlag.EVENTS:
            await self._dispatch_event(conn, json.loads(data))
            return
        entry = self._conns.get(conn_num)
        if entry is None:
            return
        exposed = _exposed(conn)
        cb = exposed.get(func_name) if exposed is not None else None
        call = _Call(self, entry, conn_num, task, cb)
        error = _not_offered(func_name) if cb is None else cb.workers.submit(call)
        if error is not None:
            # Awaited: refusals must not pile up faster than they are sent.
            await call.refuse(error)

    async def _handle_lifecycle_signal(
        self, conn: Any, conn_num: int, reason: bytes
    ) -> None:
        """Async counterpart of ``_task_dispatcher._handle_lifecycle_signal``.

        ``stop()`` cancels the poller, so it runs as its own task.
        """
        from daffi.aio._rpc_proxy import AsyncResponseNotifier, AsyncRpcProxy

        if reason == LifecycleSignal.INIT:
            self._keep(asyncio.ensure_future(self._run_init_handshake(conn, conn_num)))
            return

        if reason == LifecycleSignal.NORMAL:
            self._stop_in_background(conn)
            return

        evicted = reason == LifecycleSignal.EVICTED
        if not evicted and isinstance(conn._connection_error, Evicted):
            # The server closes an evicted connection; that close is not news.
            return
        err = connection_lost_error(evicted, conn.name)
        AsyncResponseNotifier.signal_lifecycle_error(conn_num, err)
        conn._connection_error = err
        conn._disconnected = True

        if not conn._joining:
            conn.logger.error(f"Error in connection {conn_num}: {err}")
        elif evicted:
            # The name belongs to a newer connection: nothing to reconnect.
            self._stop_in_background(conn)
        # Otherwise join() wakes on ``_disconnected`` and reconnects once;
        # stop() would mark the client as stopped on purpose and prevent it.

    async def _run_init_handshake(self, conn: Any, conn_num: int) -> None:
        from daffi.aio._rpc_proxy import AsyncRpcProxy

        try:
            await asyncio.get_running_loop().run_in_executor(
                None,
                AsyncRpcProxy._process_client_handshake,
                conn_num,
                conn._exposed_names(),
            )
        except Exception:
            conn.logger.exception("INIT handshake failed")

    def _stop_in_background(self, conn: Any) -> None:
        self._keep(asyncio.ensure_future(conn.stop()))

    def _keep(self, task: asyncio.Task) -> None:
        """Hold a strong reference until *task* is done; the loop keeps
        only weak ones."""
        self._stop_tasks.add(task)
        task.add_done_callback(self._stop_tasks.discard)

    async def _dispatch_event(self, conn: Any, payload: dict) -> None:
        """Route an EVENTS payload to the connection's typed handlers.

        Both sync and coroutine handlers are supported; one failing handler
        does not stop the others.  Sync handlers run on a thread, like in
        the sync dispatcher.  Events of one connection are handled in the
        order they arrived.
        """
        event_type: str = payload["type"]
        member: str = payload["member"]
        conn_num = getattr(conn, "_conn_num", None)
        invalidate_members(conn_num)
        if event_type == EventType.CONNECTED:
            handlers = conn._on_member_added_handlers
        elif event_type == EventType.DISCONNECTED:
            handlers = conn._on_member_removed_handlers
        else:
            return
        previous = self._event_tails.get(conn_num)

        async def _run():
            if previous is not None:
                await asyncio.wait((previous,))
            loop = asyncio.get_running_loop()
            for handler in list(handlers):
                try:
                    if inspect.iscoroutinefunction(handler):
                        await handler(member)
                        continue
                    result = await loop.run_in_executor(
                        _event_executor, handler, member
                    )
                    if asyncio.iscoroutine(result):
                        await result
                except (Exception, SystemExit):
                    conn.logger.exception(f"Event handler {handler!r} failed")

        task = asyncio.ensure_future(_run())
        self._event_tails[conn_num] = task
        self._keep(task)

        def _forget(t: asyncio.Task) -> None:
            if self._event_tails.get(conn_num) is t:
                del self._event_tails[conn_num]

        task.add_done_callback(_forget)
