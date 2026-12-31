"""
What the sync and async dispatchers do with a queued call: give it to the
workers of its service, whatever state the others are in, and never run it on
the poller.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest

from daffi import Service, _workers
from daffi._bindings import MessageFlag
from daffi._serialization import SerdeFormat, Serializer
from daffi._service_base import HostedServices
from daffi._task_dispatcher import TaskDispatcher, _conn_key, _ConnEntry
from daffi._wakeup import WakeupFd
from daffi._workers import WorkerThreads
from daffi.aio import AsyncService
from daffi.aio._task_dispatcher import AsyncTaskDispatcher
from daffi.aio._workers import AsyncWorkers


class _Node:
    """A node on a router, without the network."""

    def __init__(self, hosted) -> None:
        self._conn_num = 1
        self.server_mode = None
        self.hosted = hosted
        self.logger = logging.getLogger("test-dispatcher-workers")
        self.name = "node"

    def _send_executor(self):
        return None  # The default executor of the loop.


def _request(uuid: int, name: str) -> tuple:
    data, _ = Serializer.serialize(SerdeFormat.JSON)
    flag = MessageFlag.REQUEST
    return uuid, data, flag, SerdeFormat.JSON, "caller", "", name, True


class _Queue:
    """Stands in for the native queue.  An exception in it is raised."""

    def __init__(self, *tasks) -> None:
        self.tasks = list(tasks)

    def take(self, _conn_num):
        task = self.tasks.pop(0) if self.tasks else None
        if isinstance(task, Exception):
            raise task
        return task


def _wait_until(condition, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


class _SyncHarness:
    def __init__(self, monkeypatch, *services: Service, workers: int = 1) -> None:
        self.replies: dict = {}
        monkeypatch.setattr(
            "daffi._task_dispatcher._send_reply",
            lambda server, conn_num, uuid, to, name, outcome, logger: (
                self.replies.__setitem__(uuid, outcome)
            ),
        )
        self.hosted = HostedServices(WorkerThreads)
        self.hosted.add(services, workers)
        self.dispatcher = TaskDispatcher()
        self.node = _Node(self.hosted)
        self.dispatcher._poller = threading.current_thread()
        self.dispatcher.connections.add(self.node)
        self.connect()

    def connect(self) -> None:
        self.entry = _ConnEntry(self.node, WakeupFd(), WakeupFd(pipe=True))
        self.dispatcher._conns[_conn_key(self.node)] = self.entry

    def drain(self, *tasks) -> None:
        queue = _Queue(*tasks)
        self.dispatcher.pollers = (queue.take,) * 2
        self.dispatcher._drain_tasks(self.node, threading.current_thread())
        assert not queue.tasks

    def close(self) -> None:
        self.hosted.close()
        # A late reply would be recorded by the next test.
        names = tuple(f"daffi-{name}-" for name in self.hosted.services)
        _wait_until(
            lambda: not any(t.name.startswith(names) for t in threading.enumerate())
        )
        self.dispatcher._control.close()


class _Blocking(Service):
    def __init__(self, name: str) -> None:
        super().__init__(service_name=name)
        self.release = threading.Event()
        self.threads: list = []

    def work(self):
        self.threads.append(threading.current_thread())
        assert self.release.wait(10)
        return "done"

    def ping(self):
        return "pong"


@pytest.fixture
def sync_pair(monkeypatch):
    a, b = _Blocking("a"), _Blocking("b")
    harness = _SyncHarness(monkeypatch, a, b)
    yield harness, a, b
    a.release.set()
    b.release.set()
    harness.close()


class TestSync:
    def test_the_poller_empties_the_queue_and_runs_nothing(self, sync_pair):
        """One busy service used to leave the calls of the others unread."""
        harness, a, b = sync_pair
        harness.drain(
            *(_request(i, "a.work") for i in range(50)), _request(99, "b.ping")
        )
        _wait_until(lambda: 99 in harness.replies)
        assert harness.replies[99][0] == "pong"
        assert len(a.threads) == 1
        assert threading.current_thread() not in a.threads
        a.release.set()
        _wait_until(lambda: len(harness.replies) == 51)

    def test_an_unknown_method_is_refused(self, sync_pair):
        harness, *_ = sync_pair
        harness.drain(_request(1, "a.nope"), _request(2, "nope"))
        for uuid in (1, 2):
            (name, _, message, _), flag, _ = harness.replies[uuid]
            assert flag == MessageFlag.ERROR
            assert name == "LookupError" and "not offered" in message

    def test_an_overloaded_service_is_refused_alone(self, sync_pair, monkeypatch):
        monkeypatch.setattr(_workers, "MAX_PENDING", 1)
        harness, a, _ = sync_pair
        harness.drain(_request(0, "a.work"))
        _wait_until(lambda: a.threads)
        harness.drain(*(_request(i, "a.work") for i in (1, 2)), _request(3, "b.ping"))
        assert harness.replies[2][0][0] == "ServiceOverloaded"
        _wait_until(lambda: 3 in harness.replies)
        assert harness.replies[3][0] == "pong"
        assert 1 not in harness.replies

    def test_no_reply_on_a_connection_that_replaced_the_calls_one(self, sync_pair):
        """The uuid means nothing to the new peer.  Its calls wait for the
        same workers, so never more than N run."""
        harness, a, _ = sync_pair
        harness.drain(_request(1, "a.work"), _request(2, "a.work"))
        _wait_until(lambda: a.threads)
        harness.connect()  # Same conn_num.
        harness.drain(_request(3, "a.work"))
        time.sleep(0.05)
        assert len(a.threads) == 1
        a.release.set()
        _wait_until(lambda: 3 in harness.replies)
        assert set(harness.replies) == {3}
        # The call that had not started was dropped, not run for nobody.
        assert len(a.threads) == 2

    def test_an_unreadable_task_is_skipped(self, sync_pair):
        harness, *_ = sync_pair
        bad = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        harness.drain(bad, _request(1, "b.ping"))
        _wait_until(lambda: 1 in harness.replies)


class _AsyncBlocking(AsyncService):
    def __init__(self, name: str) -> None:
        super().__init__(service_name=name)
        self.release = asyncio.Event()
        self.started = 0

    async def work(self):
        self.started += 1
        await self.release.wait()
        return "done"

    async def ping(self):
        return "pong"


class _AsyncHarness:
    def __init__(self, monkeypatch, *services: AsyncService, workers: int = 1) -> None:
        self.replies: dict = {}
        monkeypatch.setattr(
            "daffi.aio._task_dispatcher._send_reply",
            lambda server, conn_num, uuid, to, name, outcome, logger: (
                self.replies.__setitem__(uuid, outcome)
            ),
        )
        self.hosted = HostedServices(AsyncWorkers)
        self.hosted.add(services, workers)
        self.dispatcher = AsyncTaskDispatcher()
        self.node = _Node(self.hosted)
        self.dispatcher.connections.add(self.node)
        self.connect()

    def connect(self) -> None:
        self.entry = _ConnEntry(self.node, WakeupFd(), WakeupFd(pipe=True))
        self.dispatcher._conns[1] = self.entry

    async def drain(self, *tasks) -> None:
        queue = _Queue(*tasks)
        self.dispatcher.pollers = (queue.take,) * 2
        await self.dispatcher._drain_tasks(self.node, 1)
        assert not queue.tasks

    async def until(self, condition) -> None:
        async def _wait() -> None:
            while not condition():
                await asyncio.sleep(0.005)

        await asyncio.wait_for(_wait(), 10)


class TestAsync:
    pytestmark = pytest.mark.asyncio

    async def test_the_poller_empties_the_queue(self, monkeypatch):
        a, b = _AsyncBlocking("a"), _AsyncBlocking("b")
        harness = _AsyncHarness(monkeypatch, a, b, workers=2)
        await harness.drain(
            *(_request(i, "a.work") for i in range(200)), _request(999, "b.ping")
        )
        await harness.until(lambda: 999 in harness.replies)
        assert a.started == 2
        a.release.set()
        await harness.until(lambda: len(harness.replies) == 201)
        harness.hosted.close()

    async def test_other_tasks_get_a_turn_during_a_long_queue(self, monkeypatch):
        a = _AsyncBlocking("a")
        harness = _AsyncHarness(monkeypatch, a)
        turns = 0

        async def other():
            nonlocal turns
            while True:
                turns += 1
                await asyncio.sleep(0)

        task = asyncio.ensure_future(other())
        await harness.drain(*(_request(i, "a.work") for i in range(1000)))
        assert turns >= 1000 // AsyncTaskDispatcher.BATCH
        task.cancel()
        a.release.set()
        harness.hosted.close()

    async def test_unknown_method_and_overload_are_refused(self, monkeypatch):
        monkeypatch.setattr("daffi.aio._workers.MAX_PENDING", 1)
        a, b = _AsyncBlocking("a"), _AsyncBlocking("b")
        harness = _AsyncHarness(monkeypatch, a, b)
        await harness.drain(
            *(_request(i, "a.work") for i in range(3)),
            _request(3, "b.ping"),
            _request(4, "a.nope"),
        )
        assert harness.replies[2][0][0] == "ServiceOverloaded"
        assert harness.replies[4][0][0] == "LookupError"
        await harness.until(lambda: 3 in harness.replies)
        assert set(harness.replies) == {2, 3, 4}
        a.release.set()
        await harness.until(lambda: len(harness.replies) == 5)
        harness.hosted.close()

    async def test_calls_of_a_replaced_connection_are_dropped(self, monkeypatch):
        a = _AsyncBlocking("a")
        harness = _AsyncHarness(monkeypatch, a)
        await harness.drain(_request(1, "a.work"), _request(2, "a.work"))
        await asyncio.sleep(0)
        harness.connect()
        await harness.drain(_request(3, "a.work"))
        a.release.set()
        await harness.until(lambda: 3 in harness.replies)
        assert set(harness.replies) == {3}
        assert a.started == 2
        harness.hosted.close()

    async def test_an_unreadable_task_is_skipped(self, monkeypatch):
        b = _AsyncBlocking("b")
        harness = _AsyncHarness(monkeypatch, b)
        bad = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        await harness.drain(bad, _request(1, "b.ping"))
        await harness.until(lambda: 1 in harness.replies)
        harness.hosted.close()
