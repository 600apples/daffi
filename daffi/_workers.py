"""
The workers of a service.

Every running service has workers and a queue of its own, also when several
services share a node.  However busy one is, the others keep answering.
"""

from __future__ import annotations

import os
import threading
from collections import deque
from typing import Any, Optional

from daffi.exceptions import InitializationError, ServiceOverloaded

# How much may wait for the workers of one service.
MAX_PENDING = 65_536
MAX_PENDING_BYTES = 256 * 1024 * 1024


def coerce_workers(workers: Any) -> int:
    if workers is None:
        return 1
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise InitializationError(
            f"workers must be a whole number of at least 1, got {workers!r}"
        )
    return workers


def overloaded(service_name: str) -> ServiceOverloaded:
    return ServiceOverloaded(
        f"the service {service_name!r} has too many pending requests"
    )


def stopped(service_name: str) -> LookupError:
    return LookupError(f"The service {service_name!r} was stopped.")


class WorkerThreads:
    """The threads that run the calls of one service.

    While the service is connected they take its calls straight from the
    native layer (see :meth:`bind`), so that no other thread handles a call on
    its way: a second one costs more than most calls do.
    """

    def __init__(self, count: int, service_name: str) -> None:
        self._name = service_name
        self._count = count
        # Where the calls come from: ``serve()`` runs them until ``wake()`` or
        # ``close()``, and tells whether there can be more.
        self._lane: Any = None
        # Calls that reached the poller, before the lane was open.
        self._waiting: "deque[Any]" = deque()
        self._bytes = 0
        # Guards everything here; workers without a lane wait on it.
        self._changed = threading.Condition(threading.Lock())
        self._closed = False
        self._pid = os.getpid()
        try:
            for i in range(count):
                # Daemon: neither stop() nor interpreter exit waits for a
                # call that is still running.
                threading.Thread(
                    target=self._work, name=f"daffi-{service_name}-{i}", daemon=True
                ).start()
        except BaseException:
            self.close()
            raise

    def bind(self, lane: Any) -> None:
        """Take calls from *lane*, in place of the one before."""
        with self._changed:
            previous, self._lane = self._lane, None if self._closed else lane
            refused = lane if self._closed else None
            self._changed.notify_all()
        for unused in (previous, refused):
            if unused is not None:
                unused.close()

    def unbind(self) -> None:
        """The connection ends.  Calls waiting in its lane are dropped."""
        with self._changed:
            lane, self._lane = self._lane, None
        if lane is not None:
            lane.close()

    def submit(self, call: Any) -> Optional[Exception]:
        """Queue *call*.  Returns the reason if it is not accepted."""
        with self._changed:
            if self._closed:
                return stopped(self._name)
            if len(self._waiting) >= MAX_PENDING or (
                self._waiting and self._bytes + call.size > MAX_PENDING_BYTES
            ):
                return overloaded(self._name)
            self._bytes += call.size
            self._waiting.append(call)
            self._changed.notify()
            if self._lane is not None:
                self._lane.wake()
        return None

    def close(self) -> None:
        """Take no more calls.  Those waiting are refused; those running
        finish, and nobody waits for them."""
        # A forked child has none of the threads.
        if self._pid != os.getpid():
            return
        with self._changed:
            if self._closed:
                return
            self._closed = True
            waiting, self._waiting = self._waiting, deque()
            lane, self._lane = self._lane, None
            self._changed.notify_all()
        for call in waiting:
            call.refuse(stopped(self._name))
        if lane is not None:
            lane.close()
            lane.refuse_rest(stopped(self._name))

    def _next(self) -> "tuple[Any, Any]":
        """A call that was submitted, or else the lane.  Neither once closed."""
        with self._changed:
            while not self._closed:
                if self._waiting:
                    call = self._waiting.popleft()
                    self._bytes -= call.size
                    return call, None
                if self._lane is not None:
                    return None, self._lane
                self._changed.wait()
        return None, None

    def _work(self) -> None:
        while True:
            call, lane = self._next()
            if call is not None:
                call.run()
            elif lane is None:
                return
            elif not lane.serve():
                with self._changed:
                    if self._lane is lane:
                        self._lane = None
            # An idle worker must not keep the last payload alive.
            del call, lane
