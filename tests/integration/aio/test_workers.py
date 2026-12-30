"""
Async integration tests for the workers of a service.

Mirrors tests/integration/test_workers.py using daffi.aio.  Every service has
``workers=N`` of its own, also when several share one node, so a busy, full or
stopped service never affects another one.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp
import threading
import time
from contextlib import asynccontextmanager

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

N_CONCURRENT = 30
CALLS_PER_TASK = 10
CALC = "workers-aio-calc"


# ── subprocess entry points ───────────────────────────────────────────────────


def _proc_calc(runtime: str, port: int, workers: int, routed: bool) -> None:
    silence_subprocess(runtime)

    async def _main():
        from daffi import TCPTransport
        from daffi.aio import AsyncService

        svc = AsyncService(CALC)

        @svc.callback
        async def echo(payload):
            return payload

        @svc.callback
        async def add(a: int, b: int) -> int:
            return a + b

        @svc.callback
        async def cpu_work(n: int) -> int:
            # Pure Python computation — no await needed
            return sum(i * i for i in range(n))

        @svc.callback
        async def raises_value_error(msg: str):
            raise ValueError(msg)

        run = svc.connect_to_router if routed else svc.start
        await run(TCPTransport(HOST, port), workers=workers, runtime=runtime)
        await svc.join()

    asyncio.run(_main())


# ── fixtures and helpers ──────────────────────────────────────────────────────


@pytest.fixture(params=[1, 4, 16])
def direct_calc(request, free_port):
    proc = mp.Process(
        target=_proc_calc,
        args=(active_runtime(), free_port, request.param, False),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port, proc=proc)
    wait_for_services(free_port, CALC)
    yield free_port
    quiet_kill(proc)


@pytest.fixture(params=[1, 4, 16])
def routed_calc(request, free_port):
    router = mp.Process(
        target=proc_router, args=(active_runtime(), free_port), daemon=True
    )
    router.start()
    wait_for_port(free_port, proc=router)

    proc = mp.Process(
        target=_proc_calc,
        args=(active_runtime(), free_port, request.param, True),
        daemon=True,
    )
    proc.start()
    wait_for_services(free_port, CALC)
    yield free_port
    quiet_kill(proc)
    quiet_kill(router)


@asynccontextmanager
async def _connected(port: int):
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    client = AsyncClient()
    conn = await client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    try:
        yield conn
    finally:
        await client.stop()


async def _echo_from_many_clients(port: int) -> None:
    async def _client(idx: int) -> None:
        async with _connected(port) as conn:
            connected.append(idx)
            if len(connected) == N_CONCURRENT:
                everyone.set()
            await everyone.wait()
            proxy = conn.rpc(CALC, timeout=TIMEOUT)
            for i in range(CALLS_PER_TASK):
                assert await proxy.echo(f"{idx}-{i}") == f"{idx}-{i}"

    connected: list = []
    everyone = asyncio.Event()
    await asyncio.wait_for(
        asyncio.gather(*[_client(i) for i in range(N_CONCURRENT)]), 2 * TIMEOUT
    )


# ── Direct layout tests ────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestDirectWorkersAsync:

    async def test_echo_correct(self, direct_calc):
        async with _connected(direct_calc) as conn:
            result = await conn.rpc(CALC, timeout=TIMEOUT).echo("hello workers")
            assert result == "hello workers"

    async def test_add_correct(self, direct_calc):
        async with _connected(direct_calc) as conn:
            assert await conn.rpc(CALC, timeout=TIMEOUT).add(21, 21) == 42

    async def test_cpu_work_correct(self, direct_calc):
        expected = sum(i * i for i in range(100))
        async with _connected(direct_calc) as conn:
            assert await conn.rpc(CALC, timeout=TIMEOUT).cpu_work(100) == expected

    async def test_concurrent_echo(self, direct_calc):
        await _echo_from_many_clients(direct_calc)

    async def test_exception_propagates(self, direct_calc):
        from daffi.exceptions import RemoteCallError

        async with _connected(direct_calc) as conn:
            with pytest.raises((RemoteCallError, ValueError), match="boom"):
                await conn.rpc(CALC, timeout=TIMEOUT).raises_value_error("boom")


# ── Router layout tests ────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestRouterWorkersAsync:

    async def test_echo_correct(self, routed_calc):
        async with _connected(routed_calc) as conn:
            result = await conn.rpc(CALC, timeout=TIMEOUT).echo("routed hello")
            assert result == "routed hello"

    async def test_add_correct(self, routed_calc):
        async with _connected(routed_calc) as conn:
            assert await conn.rpc(CALC, timeout=TIMEOUT).add(6, 7) == 13

    async def test_concurrent_echo(self, routed_calc):
        await _echo_from_many_clients(routed_calc)

    async def test_exception_propagates(self, routed_calc):
        from daffi.exceptions import RemoteCallError

        async with _connected(routed_calc) as conn:
            with pytest.raises((RemoteCallError, ValueError), match="router boom"):
                await conn.rpc(CALC, timeout=TIMEOUT).raises_value_error("router boom")


# ── Workers belong to one service ─────────────────────────────────────────────


def _gated_service(service_name: str):
    """``hold`` runs until ``service.gate`` is set; ``service.peak`` is how
    many ran at a time."""
    from daffi.aio import AsyncService

    class Gated(AsyncService):
        def __init__(self):
            super().__init__(service_name)
            self.gate = asyncio.Event()
            self.running = self.peak = 0

        async def hold(self, value):
            self.running += 1
            self.peak = max(self.peak, self.running)
            try:
                await self.gate.wait()
            finally:
                self.running -= 1
            return value

        async def ping(self):
            return service_name

        def thread_name(self):
            time.sleep(0.05)
            return threading.current_thread().name

    return Gated()


@asynccontextmanager
async def _two_services(port: int, workers: int):
    """Services "busy" and "other" on one node, and a client of both."""
    from daffi import TCPTransport
    from daffi.aio import AsyncServiceGroup

    busy, other = _gated_service("busy"), _gated_service("other")
    group = AsyncServiceGroup(busy, other)
    await group.start(
        TCPTransport(HOST, port), workers=workers, runtime=active_runtime()
    )
    try:
        assert busy._daffi_node is other._daffi_node
        async with _connected(port) as conn:
            yield busy, other, conn
    finally:
        await group.stop()


def _hold(conn, service_name: str, count: int) -> list:
    proxy = conn.rpc(service_name, timeout=TIMEOUT)
    return [asyncio.ensure_future(proxy.hold(i)) for i in range(count)]


async def _until_waiting(service, count: int) -> None:
    """Block until *count* calls wait for the workers of *service*."""
    waiting = service._daffi_node.hosted._workers[service.service_name]._waiting
    deadline = time.monotonic() + 10
    while len(waiting) != count:
        assert time.monotonic() < deadline, f"{len(waiting)} of {count} calls wait"
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
class TestWorkersPerServiceAsync:

    @pytest.mark.parametrize("workers", [1, 3])
    async def test_each_service_of_a_group_has_all_workers(self, free_port, workers):
        async with _two_services(free_port, workers) as (busy, other, conn):
            calls = _hold(conn, "busy", 7) + _hold(conn, "other", 7)
            await _until_waiting(busy, 7 - workers)
            await _until_waiting(other, 7 - workers)
            assert (busy.running, other.running) == (workers, workers)
            busy.gate.set()
            other.gate.set()
            assert await asyncio.gather(*calls) == [*range(7), *range(7)]
            assert (busy.peak, other.peak) == (workers, workers)

    async def test_busy_service_does_not_hold_up_another(self, free_port):
        async with _two_services(free_port, 1) as (busy, _, conn):
            calls = _hold(conn, "busy", 5)
            await _until_waiting(busy, 4)
            assert await conn.rpc("other", timeout=5).ping() == "other"
            assert not any(call.done() for call in calls)
            busy.gate.set()
            assert await asyncio.gather(*calls) == [*range(5)]

    async def test_sync_methods_run_on_threads_of_their_service(self, free_port):
        async with _two_services(free_port, 2) as (_, _, conn):
            for name in ("busy", "other"):
                proxy = conn.rpc(name, timeout=TIMEOUT)
                threads = await asyncio.gather(*(proxy.thread_name() for _ in range(6)))
                assert set(threads) == {f"daffi-{name}"}

    async def test_full_queue_refuses_calls_of_that_service_only(
        self, free_port, monkeypatch
    ):
        from daffi.exceptions import RemoteCallError

        monkeypatch.setattr("daffi.aio._workers.MAX_PENDING", 2)
        async with _two_services(free_port, 1) as (busy, _, conn):
            calls = _hold(conn, "busy", 4)  # one runs, two wait, one is refused
            done, held = await asyncio.wait(
                calls, timeout=10, return_when=asyncio.FIRST_COMPLETED
            )
            assert len(done) == 1
            with pytest.raises(RemoteCallError, match="'busy'") as info:
                done.pop().result()
            assert type(info.value).__name__ == "ServiceOverloaded"
            assert await conn.rpc("other", timeout=5).ping() == "other"

            await _until_waiting(busy, 2)
            busy.gate.set()
            assert len(await asyncio.gather(*held)) == 3
            assert await conn.rpc("busy", timeout=5).ping() == "busy"

    async def test_stopping_one_service_refuses_its_waiting_calls(self, free_port):
        """The running call finishes and the rest of the node keeps serving."""
        from daffi.exceptions import RemoteCallError

        async with _two_services(free_port, 1) as (busy, _, conn):
            running = _hold(conn, "busy", 1)[0]
            deadline = time.monotonic() + 10
            while not busy.running:
                assert time.monotonic() < deadline, "the call never started"
                await asyncio.sleep(0.01)
            waiting = _hold(conn, "busy", 3)
            await _until_waiting(busy, 3)

            await busy.stop()
            for call in waiting:
                with pytest.raises(RemoteCallError, match="'busy' was stopped"):
                    await asyncio.wait_for(call, 5)
            assert not running.done()
            busy.gate.set()
            assert await asyncio.wait_for(running, 5) == 0
            assert await conn.rpc("other", timeout=5).ping() == "other"
