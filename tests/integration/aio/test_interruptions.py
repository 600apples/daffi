"""
Async integration tests for connection interruption scenarios.

Mirrors tests/integration/test_interruptions.py using daffi.aio.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp
import os
import signal

import pytest

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    proc_routed_service,
    proc_router,
    proc_service,
    quiet_kill,
    wait_for_copies,
    wait_for_port,
    wait_for_services,
)
from daffi.exceptions import InitializationError, TransmissionFailure

# ── fixtures and helpers ──────────────────────────────────────────────────────


def _start(target, port: int) -> mp.Process:
    proc = mp.Process(target=target, args=(active_runtime(), port), daemon=True)
    proc.start()
    return proc


@pytest.fixture
def live_service(free_port):
    proc = _start(proc_service, free_port)
    wait_for_port(free_port, proc=proc)
    wait_for_services(free_port, SERVICE)
    yield free_port, proc
    quiet_kill(proc)


@pytest.fixture
def router_with_two_copies(free_port):
    """Router and two copies of one service; yields the port and the copies."""
    router = _start(proc_router, free_port)
    wait_for_port(free_port, proc=router)
    copies = [_start(proc_routed_service, free_port) for _ in range(2)]
    wait_for_copies(free_port, SERVICE, 2)
    yield free_port, copies
    for proc in (*copies, router):
        quiet_kill(proc)


async def _connect(port: int):
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    client = AsyncClient()
    conn = await client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    return client, conn


# ── tests ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestServiceKilledAsync:

    async def test_service_killed_raises_transmission_failure(self, live_service):
        """After the service is killed, the next rpc() call raises TransmissionFailure."""
        port, svc_proc = live_service
        client, conn = await _connect(port)

        # Give one good call to confirm the connection is live.
        assert await conn.rpc(SERVICE, timeout=TIMEOUT).echo("alive") == "alive"

        # Kill the service process abruptly.
        svc_proc.kill()
        svc_proc.join(timeout=5)
        await asyncio.sleep(0.3)

        try:
            with pytest.raises(TransmissionFailure):
                await conn.rpc(SERVICE, timeout=5).echo("dead")
        finally:
            await client.stop()

    async def test_connect_to_dead_service_raises(self, free_port):
        """connect() to a port with no listener raises InitializationError."""
        with pytest.raises(InitializationError):
            await _connect(free_port)

    async def test_service_frozen_raises_timeout(self, live_service):
        """SIGSTOP-frozen service: rpc() with short timeout raises TimeoutError."""
        port, svc_proc = live_service
        client, conn = await _connect(port)

        os.kill(svc_proc.pid, signal.SIGSTOP)
        try:
            with pytest.raises(TimeoutError):
                await conn.rpc(SERVICE, timeout=2).echo("frozen")
        finally:
            os.kill(svc_proc.pid, signal.SIGCONT)
            await client.stop()

    async def test_service_resumed_call_succeeds(self, live_service):
        """SIGSTOP then SIGCONT: rpc() eventually succeeds."""
        port, svc_proc = live_service
        client, conn = await _connect(port)

        os.kill(svc_proc.pid, signal.SIGSTOP)
        await asyncio.sleep(0.1)
        os.kill(svc_proc.pid, signal.SIGCONT)

        try:
            result = await conn.rpc(SERVICE, timeout=TIMEOUT).echo("resumed")
            assert result == "resumed"
        finally:
            await client.stop()


@pytest.mark.asyncio
class TestRoutedServiceKilledAsync:

    async def test_one_copy_killed_broadcast_to_the_other_succeeds(
        self, router_with_two_copies
    ):
        """After killing one copy, a fresh broadcast() still reaches the other."""
        port, copies = router_with_two_copies
        client, conn = await _connect(port)
        try:
            # Verify both copies are reachable.
            before = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo("before-kill")
            assert list(before.values()) == ["before-kill"] * 2

            copies[0].kill()
            copies[0].join(timeout=5)
            await asyncio.sleep(0.5)

            after = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo("after-kill")
            assert list(after.values()) == ["after-kill"]
            assert after.keys() < before.keys()
        finally:
            await client.stop()
