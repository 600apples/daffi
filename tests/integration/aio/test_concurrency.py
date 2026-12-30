"""
Async integration tests for concurrent client access.

Mirrors tests/integration/test_concurrency.py using daffi.aio.
Uses asyncio.gather instead of threading.Thread — all callers share one event loop.

Scenarios
---------
1. Many async tasks share ONE AsyncClient connection, fire rpc() simultaneously.
2. Many independent AsyncClient connections fire rpc() simultaneously.
3. Same two scenarios via AsyncRouter (two-hop path).
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp

import pytest

from daffi import TCPTransport
from daffi.aio import AsyncClient

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    wait_for_port,
    wait_for_services,
    quiet_kill,
    proc_router,
    proc_routed_service,
    proc_service,
)

N_TASKS = 50
CALLS_PER_TASK = 20
N_WORKERS = 16


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def direct_svc(free_port):
    proc = mp.Process(
        target=proc_service,
        args=(active_runtime(), free_port, SERVICE, N_WORKERS),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_service(free_port):
    rproc = mp.Process(
        target=proc_router,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    rproc.start()
    wait_for_port(free_port)

    wproc = mp.Process(
        target=proc_routed_service,
        args=(active_runtime(), free_port, SERVICE, N_WORKERS),
        daemon=True,
    )
    wproc.start()
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(wproc)
    quiet_kill(rproc)


# ── tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestSharedConnectionDirectAsync:
    """Many async tasks sharing ONE AsyncClient connection → AsyncService."""

    async def test_concurrent_echo_shared_conn(self, direct_svc):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, direct_svc), runtime=active_runtime()
        )
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT)

        async def _task(idx: int):
            for i in range(CALLS_PER_TASK):
                result = await proxy.echo(f"{idx}-{i}")
                assert result == f"{idx}-{i}"

        try:
            await asyncio.gather(*[_task(i) for i in range(N_TASKS)])
        finally:
            await client.stop()

    async def test_concurrent_add_shared_conn(self, direct_svc):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, direct_svc), runtime=active_runtime()
        )
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT)

        async def _task(a: int, b: int):
            return await proxy.add(a, b)

        try:
            pairs = [(i, i * 2) for i in range(N_TASKS)]
            results = await asyncio.gather(*[_task(a, b) for a, b in pairs])
            for result, (a, b) in zip(results, pairs):
                assert result == a + b
        finally:
            await client.stop()


@pytest.mark.asyncio
class TestIndependentConnectionsDirectAsync:
    """Many independent AsyncClient connections → AsyncService."""

    async def test_concurrent_independent_echo(self, direct_svc):
        clients = [AsyncClient() for _ in range(N_TASKS)]
        conns = await asyncio.gather(
            *[
                c.connect(TCPTransport(HOST, direct_svc), runtime=active_runtime())
                for c in clients
            ]
        )

        async def _task(conn, idx):
            proxy = conn.rpc(SERVICE, timeout=TIMEOUT)
            for i in range(CALLS_PER_TASK):
                result = await proxy.echo(f"{idx}-{i}")
                assert result == f"{idx}-{i}"

        try:
            await asyncio.gather(*[_task(conn, i) for i, conn in enumerate(conns)])
        finally:
            await asyncio.gather(*[c.stop() for c in clients], return_exceptions=True)


@pytest.mark.asyncio
class TestSharedConnectionRouterAsync:
    """Many async tasks sharing ONE AsyncClient connection → AsyncRouter → Service."""

    async def test_concurrent_echo_shared_conn(self, router_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_service), runtime=active_runtime()
        )
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT)

        async def _task(idx: int):
            for i in range(CALLS_PER_TASK):
                result = await proxy.echo(f"r-{idx}-{i}")
                assert result == f"r-{idx}-{i}"

        try:
            await asyncio.gather(*[_task(i) for i in range(N_TASKS)])
        finally:
            await client.stop()

    async def test_concurrent_add_shared_conn(self, router_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_service), runtime=active_runtime()
        )
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT)

        async def _task(a, b):
            return await proxy.add(a, b)

        try:
            pairs = [(i, i + 1) for i in range(N_TASKS)]
            results = await asyncio.gather(*[_task(a, b) for a, b in pairs])
            for result, (a, b) in zip(results, pairs):
                assert result == a + b
        finally:
            await client.stop()


@pytest.mark.asyncio
class TestIndependentConnectionsRouterAsync:
    """Many independent AsyncClient connections → AsyncRouter → Service."""

    async def test_concurrent_independent_echo(self, router_service):
        clients = [AsyncClient() for _ in range(N_TASKS)]
        conns = await asyncio.gather(
            *[
                c.connect(TCPTransport(HOST, router_service), runtime=active_runtime())
                for c in clients
            ]
        )

        async def _task(conn, idx):
            proxy = conn.rpc(SERVICE, timeout=TIMEOUT)
            for i in range(CALLS_PER_TASK):
                result = await proxy.echo(f"r-{idx}-{i}")
                assert result == f"r-{idx}-{i}"

        try:
            await asyncio.gather(*[_task(conn, i) for i, conn in enumerate(conns)])
        finally:
            await asyncio.gather(*[c.stop() for c in clients], return_exceptions=True)
