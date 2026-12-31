"""
Async integration tests for timeout behaviour.

Mirrors tests/integration/test_timeouts.py using daffi.aio.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp
import time
from contextlib import contextmanager

import pytest

from daffi import TCPTransport
from daffi.aio import AsyncClient, AsyncService
from daffi.exceptions import TransmissionFailure

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    wait_for_port,
    wait_for_copies,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

SLOW_SECS = 3.0
SHORT_TO = 1
N_COPIES = 3


# ── subprocess entry points ───────────────────────────────────────────────────


def _proc_slow_service(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        service = AsyncService(SERVICE)

        @service.callback
        async def slow(payload):
            await asyncio.sleep(SLOW_SECS)
            return payload

        @service.callback
        async def fast(payload):
            return payload

        await service.start(TCPTransport(HOST, port), workers=4, runtime=runtime)
        await service.join()

    asyncio.run(_main())


def _proc_routed_copy(runtime: str, port: int, delay: float) -> None:
    """One copy of the service; its ``work`` takes *delay* seconds."""
    silence_subprocess(runtime)

    async def _main():
        service = AsyncService(SERVICE)

        @service.callback
        async def work(payload):
            await asyncio.sleep(delay)
            return payload

        await service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
        await service.join()

    asyncio.run(_main())


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def slow_service(free_port):
    proc = mp.Process(
        target=_proc_slow_service,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_no_services(free_port):
    proc = mp.Process(
        target=proc_router,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    time.sleep(0.15)
    yield free_port
    quiet_kill(proc)


@contextmanager
def _router_with_copies(port: int, delays: list[float]):
    """A router and one copy of the service per entry of *delays*."""
    procs = [mp.Process(target=proc_router, args=(active_runtime(), port), daemon=True)]
    procs[0].start()
    wait_for_port(port)
    for delay in delays:
        p = mp.Process(
            target=_proc_routed_copy, args=(active_runtime(), port, delay), daemon=True
        )
        p.start()
        procs.append(p)
    wait_for_copies(port, SERVICE, len(delays))

    yield port

    for p in reversed(procs):
        quiet_kill(p)


@pytest.fixture
def broadcast_mixed(free_port):
    """All copies are fast but one."""
    with _router_with_copies(free_port, [0.0] * (N_COPIES - 1) + [SLOW_SECS]) as port:
        yield port


@pytest.fixture
def broadcast_all_slow(free_port):
    with _router_with_copies(free_port, [SLOW_SECS] * N_COPIES) as port:
        yield port


# ── rpc() timeout tests ───────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestRpcTimeoutAsync:

    async def test_slow_callback_raises_timeout_error(self, slow_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            with pytest.raises(TimeoutError):
                await conn.rpc(SERVICE, timeout=SHORT_TO).slow("hello")
        finally:
            await client.stop()

    async def test_timeout_measures_wall_clock(self, slow_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError):
                await conn.rpc(SERVICE, timeout=SHORT_TO).slow("x")
            elapsed = time.monotonic() - t0
            assert (
                elapsed > 0.1
            ), f"TimeoutError raised suspiciously fast ({elapsed:.3f}s)"
            assert (
                elapsed < SHORT_TO + 2.0
            ), f"TimeoutError raised far too late ({elapsed:.3f}s)"
        finally:
            await client.stop()

    async def test_connection_works_after_timeout(self, slow_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            with pytest.raises(TimeoutError):
                await conn.rpc(SERVICE, timeout=SHORT_TO).slow("discard")
            result = await conn.rpc(SERVICE, timeout=TIMEOUT).fast("ping")
            assert result == "ping"
        finally:
            await client.stop()

    async def test_multiple_timeouts_do_not_corrupt_store(self, slow_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            for _ in range(3):
                with pytest.raises(TimeoutError):
                    await conn.rpc(SERVICE, timeout=SHORT_TO).slow("x")
            result = await conn.rpc(SERVICE, timeout=TIMEOUT).fast("after-timeouts")
            assert result == "after-timeouts"
        finally:
            await client.stop()

    async def test_unknown_service_raises_on_call(self, router_no_services):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_no_services), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            with pytest.raises(TransmissionFailure):
                await conn.rpc(SERVICE, timeout=TIMEOUT).echo("nobody home")
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0, f"Call to empty router hung for {elapsed:.3f}s"
        finally:
            await client.stop()

    async def test_zero_timeout_waits_indefinitely(self, slow_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            result = await conn.rpc(SERVICE, timeout=0).slow("infinite-wait")
            assert result == "infinite-wait"
        finally:
            await client.stop()


# ── broadcast() timeout tests ─────────────────────────────────────────────────


@pytest.mark.asyncio
class TestBroadcastTimeoutAsync:

    async def test_all_copies_slow_result_dict_contains_timeout_errors(
        self, broadcast_all_slow
    ):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, broadcast_all_slow), runtime=active_runtime()
        )
        try:
            results = await conn.broadcast(SERVICE, timeout=SHORT_TO).work("broadcast")
            assert isinstance(results, dict)
            assert len(results) == N_COPIES
            for name, val in results.items():
                assert isinstance(
                    val, TimeoutError
                ), f"{name}: expected TimeoutError, got {val!r}"
        finally:
            await client.stop()

    async def test_one_slow_copy_partial_result(self, broadcast_mixed):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, broadcast_mixed), runtime=active_runtime()
        )
        try:
            results = await conn.broadcast(SERVICE, timeout=SHORT_TO).work("payload")
            assert isinstance(results, dict)
            assert len(results) == N_COPIES
            slow = [v for v in results.values() if isinstance(v, TimeoutError)]
            assert len(slow) == 1, f"expected one TimeoutError: {results!r}"
            fast = [v for v in results.values() if not isinstance(v, TimeoutError)]
            assert fast == ["payload"] * (N_COPIES - 1)
        finally:
            await client.stop()

    async def test_broadcast_nowait_returns_immediately_with_slow_copies(
        self, broadcast_all_slow
    ):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, broadcast_all_slow), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            await conn.broadcast_nowait(SERVICE).work("fire-and-forget")
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0, f"broadcast_nowait() blocked for {elapsed:.3f}s"
        finally:
            await client.stop()

    async def test_broadcast_partial_result_connection_still_works(
        self, broadcast_mixed
    ):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, broadcast_mixed), runtime=active_runtime()
        )
        try:
            results = await conn.broadcast(SERVICE, timeout=SHORT_TO).work("x")
            assert isinstance(results, dict)
            # Connection still usable: the fast copies answer again
            results2 = await conn.broadcast(SERVICE, timeout=TIMEOUT).work(
                "still-alive"
            )
            fast_names = [
                k for k, v in results.items() if not isinstance(v, TimeoutError)
            ]
            assert len(fast_names) == N_COPIES - 1
            for name in fast_names:
                assert results2.get(name) == "still-alive"
        finally:
            await client.stop()

    async def test_rpc_nowait_returns_immediately(self, slow_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            await conn.rpc_nowait(SERVICE).slow("ignored")
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0, f"rpc_nowait() blocked for {elapsed:.3f}s"
        finally:
            await client.stop()
