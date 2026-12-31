"""
Async counterpart of tests/integration/test_service_roles.py and
test_service_workers.py.
"""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import threading
import time
from contextlib import asynccontextmanager

import pytest

from daffi import SerdeFormat, TCPTransport, _workers
from daffi.aio import (
    AsyncClient,
    AsyncRouter,
    AsyncService,
    AsyncServiceGroup,
    _workers as _aio_workers,
)
from daffi.exceptions import (
    Disconnected,
    InitializationError,
    RemoteCallError,
    TransmissionFailure,
)
from tests.conftest import active_runtime

from .conftest import HOST, proc_router, quiet_kill, wait_for_port

pytestmark = pytest.mark.asyncio


def _tcp(port: int) -> TCPTransport:
    return TCPTransport(HOST, port)


class Users(AsyncService):
    service_name = "users"

    async def get(self, key):
        return f"user {key}"

    async def get_count(self):
        return 3


class Orders(AsyncService):
    service_name = "orders"

    # A plain method runs on a thread.
    def get(self, key):
        return f"order {key}"

    def get_count(self):
        return 7


@asynccontextmanager
async def _router(port: int):
    router = AsyncRouter()
    await router.start(_tcp(port), runtime=active_runtime())
    try:
        yield
    finally:
        await router.stop()


@asynccontextmanager
async def _caller(port: int, *services: str, **options):
    client = AsyncClient(**options)
    conn = await client.connect(_tcp(port), runtime=active_runtime())
    try:
        await conn.wait_for_services(*services, timeout=10)
        yield conn
    finally:
        await client.stop()


async def _until(condition, what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


async def test_a_client_is_not_a_service(free_port):
    async with _router(free_port):
        async with _caller(free_port, client_name="other"):
            async with _caller(free_port) as conn:
                with pytest.raises(TransmissionFailure, match="other"):
                    await conn.rpc("other", timeout=5).get(1)


async def test_service_switches_between_the_two_modes(free_port):
    service = Users()
    async with _router(free_port):
        await service.connect_to_router(_tcp(free_port), runtime=active_runtime())
        async with _caller(free_port, "users") as conn:
            assert await conn.rpc("users", timeout=5).get(1) == "user 1"
        await service.stop()
    await service.start(_tcp(free_port), runtime=active_runtime())
    try:
        with pytest.raises(RuntimeError, match="Already running"):
            await service.connect_to_router(_tcp(free_port))
        async with _caller(free_port, "users") as conn:
            assert await conn.rpc("users", timeout=5).get(1) == "user 1"
        with pytest.raises(InitializationError, match="not a router"):
            await Orders().connect_to_router(_tcp(free_port), runtime=active_runtime())
    finally:
        await service.stop()


@pytest.mark.parametrize("on_router", [False, True], ids=["alone", "router"])
async def test_group(free_port, on_router):
    joined: list = []

    class Watching(Users):
        service_name = "users"

        async def on_client_connect(self, name):
            joined.append(("users", name))

    orders = Orders()

    @orders.on_member_added
    def seen(name):
        joined.append(("orders", name))

    group, router = AsyncServiceGroup(Watching(), orders), AsyncRouter()
    if on_router:
        await router.start(_tcp(free_port), runtime=active_runtime())
        await group.connect_to_router(_tcp(free_port), runtime=active_runtime())
    else:
        await group.start(_tcp(free_port), runtime=active_runtime())
    try:
        async with _caller(free_port, "users", "orders", client_name="caller") as conn:
            assert await conn.rpc("users", timeout=5).get_count() == 3
            assert await conn.rpc("orders", timeout=5).get_count() == 7
            counts = await conn.broadcast("users", timeout=5).get_count()
            assert list(counts.values()) == [3]
            users = conn.bind("users")
            assert await users.rpc(timeout=5).get(1) == "user 1"
            assert list((await users.broadcast(timeout=5).get(1)).values()) == [
                "user 1"
            ]
            everybody = {("users", "caller"), ("orders", "caller")}
            await _until(lambda: everybody <= set(joined), "both handlers")
    finally:
        await group.stop()
        await router.stop()


async def test_serde_of_the_client(free_port):
    service = AsyncService("types")

    @service.callback
    async def kind(value):
        return type(value).__name__

    await service.start(_tcp(free_port), runtime=active_runtime())
    try:
        async with _caller(free_port, "types", serde=SerdeFormat.PICKLE) as conn:
            assert await conn.rpc("types", timeout=5).kind((1,)) == "tuple"
            by_call = conn.rpc("types", timeout=5, serde=SerdeFormat.JSON)
            assert await by_call.kind((1,)) == "list"
    finally:
        await service.stop()


async def test_group_join_follows_the_router(free_port):
    """Reconnects after a restart; raises once the router is gone."""

    def start_router():
        proc = mp.Process(
            target=proc_router, args=(active_runtime(), free_port), daemon=True
        )
        proc.start()
        wait_for_port(free_port, proc=proc)
        return proc

    proc = await asyncio.to_thread(start_router)
    group = AsyncServiceGroup(Users(), Orders())
    await group.connect_to_router(_tcp(free_port), runtime=active_runtime())
    try:
        await asyncio.to_thread(quiet_kill, proc)
        node = group.services[0]._daffi_node
        await _until(lambda: node._disconnected, "the disconnect")
        proc = await asyncio.to_thread(start_router)
        join = asyncio.ensure_future(group.join())
        async with _caller(free_port, "users", "orders") as conn:
            assert await conn.rpc("orders", timeout=5).get(1) == "order 1"
        assert not join.done()
        await asyncio.to_thread(quiet_kill, proc)
        with pytest.raises(Disconnected):
            await asyncio.wait_for(join, 15)
    finally:
        await group.stop()
        quiet_kill(proc)


# ── Workers ───────────────────────────────────────────────────────────────────


class Busy(AsyncService):
    def __init__(self, service_name):
        super().__init__(service_name=service_name)
        self.release = asyncio.Event()
        self.release_threads = threading.Event()
        self.started: list = []

    async def work(self, ident=0):
        self.started.append(ident)
        await self.release.wait()
        return ident

    def block(self, ident=0):
        self.started.append(ident)
        assert self.release_threads.wait(20)
        return ident

    async def ping(self):
        return "pong"

    def ping_on_a_thread(self):
        return "pong"


@asynccontextmanager
async def _busy_group(port: int, on_router: bool = False, workers=None):
    services = a, b = Busy("a"), Busy("b")
    group, router = AsyncServiceGroup(a, b), AsyncRouter()
    options = dict(workers=workers, runtime=active_runtime())
    if on_router:
        await router.start(_tcp(port), runtime=active_runtime())
        await group.connect_to_router(_tcp(port), **options)
    else:
        await group.start(_tcp(port), **options)
    try:
        async with _caller(port, "a", "b") as conn:
            yield a, b, conn
    finally:
        for service in services:
            service.release.set()
            service.release_threads.set()
        await group.stop()
        await router.stop()


@pytest.mark.parametrize("method", ["work", "block"])
@pytest.mark.parametrize("on_router", [False, True], ids=["alone", "router"])
@pytest.mark.parametrize("workers", [None, 3])
async def test_every_service_of_a_group_has_n_workers(
    free_port, on_router, workers, method
):
    count = workers or 1
    async with _busy_group(free_port, on_router, workers) as (a, b, conn):
        calls = {
            s: [
                asyncio.ensure_future(
                    getattr(conn.rpc(s.service_name, timeout=20), method)(i)
                )
                for i in range(count + 2)
            ]
            for s in (a, b)
        }
        await _until(
            lambda: len(a.started) == count and len(b.started) == count,
            "all workers of both services",
        )
        await asyncio.sleep(0.1)
        assert len(a.started) == len(b.started) == count
        for service in (a, b):
            service.release.set()
            service.release_threads.set()
            assert await asyncio.gather(*calls[service]) == list(range(count + 2))


@pytest.mark.parametrize("method", ["work", "block"])
async def test_a_busy_service_does_not_hold_up_another(free_port, method):
    async with _busy_group(free_port) as (a, b, conn):
        for i in range(200):
            await getattr(conn.rpc_nowait("a"), method)(i)
        await _until(lambda: a.started, "the first call")
        for _ in range(20):
            assert await conn.rpc("b", timeout=5).ping() == "pong"
            assert await conn.rpc("b", timeout=5).ping_on_a_thread() == "pong"
        assert len(a.started) == 1
        a.release.set()
        a.release_threads.set()
        await _until(lambda: len(a.started) == 200, "the queued calls", 20)
        assert a.started == list(range(200))


async def test_only_the_overloaded_service_refuses_calls(free_port, monkeypatch):
    for module in (_workers, _aio_workers):
        monkeypatch.setattr(module, "MAX_PENDING", 2)
    async with _busy_group(free_port) as (a, b, conn):
        calls = [
            asyncio.ensure_future(conn.rpc("a", timeout=20).work(i)) for i in range(6)
        ]
        await _until(lambda: sum(c.done() for c in calls) == 3, "three refusals")
        errors = [c.exception() for c in calls if c.done()]
        assert {type(e).__name__ for e in errors} == {"ServiceOverloaded"}
        assert await conn.rpc("b", timeout=5).ping() == "pong"
        a.release.set()
        done = await asyncio.gather(*calls, return_exceptions=True)
        assert sum(not isinstance(r, Exception) for r in done) == 3


async def test_stopping_one_service_ends_only_its_calls(free_port):
    async with _busy_group(free_port) as (a, b, conn):
        running = asyncio.ensure_future(conn.rpc("a", timeout=20).work("running"))
        await _until(lambda: a.started, "the running call")
        waiting = [
            asyncio.ensure_future(conn.rpc("a", timeout=20).work(i)) for i in range(3)
        ]
        await asyncio.sleep(0.2)
        await a.stop()
        for error in await asyncio.gather(*waiting, return_exceptions=True):
            assert "was stopped" in str(error)
        assert not running.done()
        a.release.set()
        assert await running == "running"
        assert a.started == ["running"]
        assert await conn.rpc("b", timeout=5).ping() == "pong"


async def test_worker_threads_end_with_their_service(free_port):
    def threads(name):
        return sum(t.name == f"daffi-{name}" for t in threading.enumerate())

    async with _busy_group(free_port, workers=2) as (a, b, conn):
        for name in ("a", "b"):
            assert await conn.rpc(name, timeout=5).ping_on_a_thread() == "pong"
        assert threads("a") and threads("b")
        await a.stop()
        await _until(lambda: not threads("a"), "the threads of a to end")
        assert threads("b")
    await _until(lambda: not threads("b"), "the threads of b to end")


async def test_sys_exit_in_a_method_is_an_error_for_the_caller(free_port):
    """It ended the event loop, and so the process."""
    service = AsyncService("a")

    @service.callback
    async def leave():
        raise SystemExit(3)

    @service.callback
    def leave_on_a_thread():
        raise SystemExit(3)

    await service.start(_tcp(free_port), runtime=active_runtime())
    try:
        async with _caller(free_port, "a") as conn:
            for name in ("leave", "leave_on_a_thread") * 2:
                with pytest.raises(RemoteCallError) as error:
                    await getattr(conn.rpc("a", timeout=5), name)()
                assert type(error.value).__name__ == "SystemExit"
    finally:
        await service.stop()


async def test_join_scheduled_before_a_stop_returns(free_port):
    """It raised "Not running" if ``stop()`` came before its first step."""
    service = AsyncService("a")
    with pytest.raises(RuntimeError, match="Not running: a"):
        await service.join()
    await service.start(_tcp(free_port), runtime=active_runtime())
    join = asyncio.ensure_future(service.join())
    await service.stop()
    assert await asyncio.wait_for(join, 5) is None
