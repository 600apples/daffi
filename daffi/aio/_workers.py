"""
The workers of an async service, see :mod:`daffi._workers`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import threading
from collections import deque
from typing import Any

from daffi._workers import MAX_PENDING, MAX_PENDING_BYTES, overloaded, stopped


class DaemonExecutor(concurrent.futures.Executor):
    """Runs sync functions on daemon threads.

    Unlike ``ThreadPoolExecutor`` (and so the loop's default executor),
    neither ``stop()`` nor interpreter exit waits for a function that is
    still running.
    """

    def __init__(self, max_workers: int, name: str) -> None:
        self._max_workers = max_workers
        self._name = name
        self._tasks: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._threads = 0
        self._idle = 0

    def submit(self, fn, /, *args, **kwargs) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            if self._idle:
                self._idle -= 1
                spawn = False
            else:
                spawn = self._threads < self._max_workers
                self._threads += spawn
        self._tasks.put((future, fn, args, kwargs))
        if spawn:
            threading.Thread(target=self._work, name=self._name, daemon=True).start()
        return future

    def close(self) -> None:
        """Let the threads end.  Call it after the last :meth:`submit`."""
        with self._lock:
            for _ in range(self._threads):
                self._tasks.put(None)

    def _work(self) -> None:
        while (item := self._tasks.get()) is not None:
            future, fn, args, kwargs = item
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn(*args, **kwargs))
                except BaseException as exc:
                    future.set_exception(exc)
            # An idle thread must not keep the last payload alive.
            del item, future, fn, args, kwargs
            with self._lock:
                self._idle += 1


class AsyncWorkers:
    """Runs the calls of one service, at most *count* at a time, each in an
    ``asyncio.Task``.  Used on the event loop only."""

    def __init__(self, count: int, service_name: str) -> None:
        self._name = service_name
        self._count = count
        self._running = 0
        self._waiting: deque = deque()
        self._bytes = 0
        self._closed = False
        # For sync methods; it has no thread until one is called.
        self.threads = DaemonExecutor(count, f"daffi-{service_name}")

    def submit(self, call: Any) -> "Exception | None":
        """Start *call*, or queue it.  Returns the reason if it is not
        accepted."""
        if self._closed:
            return stopped(self._name)
        if self._running < self._count:
            self._start(call)
            return None
        if len(self._waiting) >= MAX_PENDING or (
            self._waiting and self._bytes + call.size > MAX_PENDING_BYTES
        ):
            return overloaded(self._name)
        self._bytes += call.size
        self._waiting.append(call)
        return None

    def _start(self, call: Any) -> None:
        self._running += 1
        call.start().add_done_callback(self._finished)

    def _finished(self, _task: asyncio.Task) -> None:
        self._running -= 1
        while self._waiting and self._running < self._count:
            call = self._waiting.popleft()
            self._bytes -= call.size
            if call.live():
                self._start(call)
        if self._closed and not self._running:
            self.threads.close()

    def close(self) -> None:
        """Take no more calls.  Those waiting are refused; those running
        finish, unless their connection stops."""
        if self._closed:
            return
        self._closed = True
        waiting, self._waiting = self._waiting, deque()
        for call in waiting:
            call.refuse_soon(stopped(self._name))
        if not self._running:
            self.threads.close()
