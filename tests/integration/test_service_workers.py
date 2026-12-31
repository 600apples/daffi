"""
Workers belong to one service: ``workers=N`` gives N to every service of a
group, and a busy or overloaded service never holds up another.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from daffi import Client, Router, Service, ServiceGroup, TCPTransport, _workers
from daffi._bindings import MessageFlag
from daffi._task_dispatcher import TaskDispatcher
from daffi.exceptions import (
    InitializationError,
    RemoteCallError,
    TransmissionFailure,
)
from tests.conftest import active_runtime

from .conftest import HOST


class Busy(Service):
    def __init__(self, service_name):
        super().__init__(service_name=service_name)
        self.release = threading.Event()
        self.started: list = []
        self._lock = threading.Lock()
        self._running = 0
        self.most = 0

    def work(self, ident=0):
        with self._lock:
            self._running += 1
            self.most = max(self.most, self._running)
            self.started.append((ident, threading.current_thread().name))
        try:
            assert self.release.wait(20)
            return ident
        finally:
            with self._lock:
                self._running -= 1

    def ping(self):
        return "pong"


@contextmanager
def _running(port: int, on_router: bool, *services: Service, workers=None):
    transport = TCPTransport(HOST, port)
    router, client = Router(), Client()
    group = ServiceGroup(*services)
    try:
        if on_router:
            router.start(transport, runtime=active_runtime())
            group.connect_to_router(
                transport, workers=workers, runtime=active_runtime()
            )
        else:
            group.start(transport, workers=workers, runtime=active_runtime())
        conn = client.connect(transport, runtime=active_runtime())
        conn.wait_for_services(*(s.service_name for s in services), timeout=10)
        with ThreadPoolExecutor(32) as pool:
            try:
                yield conn, pool
            finally:
                for service in services:
                    service.release.set()
    finally:
        client.stop()
        group.stop()
        router.stop()


def _wait_until(condition, what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


@pytest.mark.parametrize("on_router", [False, True], ids=["alone", "router"])
@pytest.mark.parametrize("workers", [None, 1, 3])
def test_every_service_of_a_group_has_n_workers(free_port, on_router, workers):
    a, b = Busy("a"), Busy("b")
    count = workers or 1
    with _running(free_port, on_router, a, b, workers=workers) as (conn, pool):
        calls = {
            s: [
                pool.submit(conn.rpc(s.service_name, timeout=20).work, i)
                for i in range(count + 2)
            ]
            for s in (a, b)
        }
        # Both at once: neither takes workers from the other.
        _wait_until(
            lambda: len(a.started) == count and len(b.started) == count,
            "all workers of both services",
        )
        time.sleep(0.1)
        assert len(a.started) == len(b.started) == count
        for service in (a, b):
            service.release.set()
            assert [c.result() for c in calls[service]] == list(range(count + 2))
            assert service.most == count
    names = [{thread for _, thread in s.started} for s in (a, b)]
    assert names[0] <= {f"daffi-a-{i}" for i in range(count)}
    assert names[1] <= {f"daffi-b-{i}" for i in range(count)}


@pytest.mark.parametrize("on_router", [False, True], ids=["alone", "router"])
def test_a_busy_service_does_not_hold_up_another(free_port, on_router):
    """Also not with a long queue in front of its one worker."""
    a, b = Busy("a"), Busy("b")
    with _running(free_port, on_router, a, b) as (conn, pool):
        for i in range(500):
            conn.rpc_nowait("a").work(i)
        _wait_until(lambda: a.started, "the first call")
        for _ in range(20):
            assert conn.rpc("b", timeout=5).ping() == "pong"
        assert len(a.started) == 1
        a.release.set()
        _wait_until(lambda: len(a.started) == 500, "the queued calls", 20)
        assert [ident for ident, _ in a.started] == list(range(500))


@pytest.mark.parametrize("on_router", [False, True], ids=["alone", "router"])
def test_calls_reach_the_workers_without_the_poller(free_port, on_router, monkeypatch):
    """Another thread in between costs more than most calls do.  Also for a
    service that joins a running node."""
    seen = []
    dispatch = TaskDispatcher._dispatch_task

    def record(self, conn, conn_num, task, plan):
        if task[2] == MessageFlag.REQUEST:
            seen.append(task[6])
        dispatch(self, conn, conn_num, task, plan)

    monkeypatch.setattr(TaskDispatcher, "_dispatch_task", record)
    a, b, late = Busy("a"), Busy("dotted.b"), Busy("late")
    with _running(free_port, on_router, a, b):
        transport = TCPTransport(HOST, free_port)
        start = late.connect_to_router if on_router else late.start
        start(transport, runtime=active_runtime())
        # Clients of a stand-alone node do not learn about later services.
        client = Client()
        try:
            conn = client.connect(transport, runtime=active_runtime())
            conn.wait_for_services("late", timeout=10)
            for _ in range(20):
                for service in (a, b, late):
                    name = service.service_name
                    assert conn.rpc(name, timeout=5).ping() == "pong"
            assert seen == []
            with pytest.raises((RemoteCallError, TransmissionFailure)):
                conn.rpc("a", timeout=5).nope()
        finally:
            client.stop()
            late.stop()


def test_only_the_overloaded_service_refuses_calls(free_port, monkeypatch):
    monkeypatch.setattr(_workers, "MAX_PENDING", 2)
    a, b = Busy("a"), Busy("b")
    with _running(free_port, False, a, b) as (conn, pool):
        calls = [pool.submit(conn.rpc("a", timeout=20).work, i) for i in range(6)]
        _wait_until(lambda: sum(c.done() for c in calls) == 3, "three refusals")
        errors = [c.exception() for c in calls if c.done()]
        assert {type(e).__name__ for e in errors} == {"ServiceOverloaded"}
        assert all("'a'" in str(e) for e in errors)
        assert conn.rpc("b", timeout=5).ping() == "pong"
        a.release.set()
        assert sum(c.exception() is None for c in calls) == 3
        assert conn.rpc("a", timeout=5).ping() == "pong"


def test_stopping_one_service_ends_only_its_calls(free_port):
    a, b = Busy("a"), Busy("b")
    with _running(free_port, False, a, b) as (conn, pool):
        running = pool.submit(conn.rpc("a", timeout=20).work, "running")
        _wait_until(lambda: a.started, "the running call")
        waiting = [pool.submit(conn.rpc("a", timeout=20).work, i) for i in range(3)]
        other = pool.submit(conn.rpc("b", timeout=20).work, "other")
        _wait_until(lambda: b.started, "the call of the other service")
        time.sleep(0.2)
        a.stop()
        for call in waiting:
            assert "was stopped" in str(call.exception(timeout=5))
        assert not running.done()
        a.release.set()
        b.release.set()
        assert running.result(timeout=5) == "running"
        assert other.result(timeout=5) == "other"
        assert len(a.started) == 1
        assert conn.rpc("b", timeout=5).ping() == "pong"


def test_worker_threads_end_with_their_service(free_port):
    a, b = Busy("a"), Busy("b")

    def threads(name):
        return sum(t.name.startswith(f"daffi-{name}-") for t in threading.enumerate())

    group = ServiceGroup(a, b)
    for _ in range(3):
        group.start(TCPTransport(HOST, free_port), workers=4, runtime=active_runtime())
        assert threads("a") == threads("b") == 4
        a.stop()
        _wait_until(lambda: threads("a") == 0, "the threads of a to end")
        assert threads("b") == 4
        group.stop()
        _wait_until(lambda: threads("b") == 0, "the threads of b to end")


@pytest.mark.parametrize("workers", [0, -1, 1.5, "2", True])
def test_workers_is_checked_before_anything_starts(free_port, workers):
    service = Busy("a")
    with pytest.raises(InitializationError, match="workers"):
        service.start(TCPTransport(HOST, free_port), workers=workers)
    assert service._daffi_node is None


def test_sys_exit_in_a_method_is_an_error_for_the_caller(free_port):
    """It ended the worker: no reply, and with one worker none ever again."""

    class Leaving(Busy):
        def leave(self):
            raise SystemExit(3)

    with _running(free_port, False, Leaving("a")) as (conn, _):
        for _ in range(3):
            with pytest.raises(RemoteCallError) as error:
                conn.rpc("a", timeout=5).leave()
            assert type(error.value).__name__ == "SystemExit"
            assert conn.rpc("a", timeout=5).ping() == "pong"
