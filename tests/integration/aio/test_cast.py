"""
Async integration tests for broadcast() — async fan-out to all copies of a service.

Mirrors tests/integration/test_cast.py using daffi.aio.

Layout: AsyncClient → AsyncRouter → N copies of one AsyncService + another service
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp

import pytest

from daffi import TCPTransport
from daffi._bindings import get_available_members, invalidate_members
from daffi.aio import AsyncClient, AsyncService

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    wait_for_copies,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

N_COPIES = 5
# Offers the same methods; a broadcast to SERVICE must not reach it.
OTHER_SERVICE = "other"


# ── subprocess entry points ───────────────────────────────────────────────────


def _routed_service(runtime: str, port: int, service_name: str) -> None:
    silence_subprocess(runtime)

    async def _main():
        service = AsyncService(service_name)

        @service.callback
        async def echo(payload):
            return payload

        @service.callback
        async def identity(value: int) -> int:
            return value

        await service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
        await service.join()

    asyncio.run(_main())


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def broadcast_setup(free_port):
    """Start AsyncRouter + N_COPIES copies of SERVICE + OTHER_SERVICE, each in a
    subprocess; yield the router port."""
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

    service_procs = []
    for name in [SERVICE] * N_COPIES + [OTHER_SERVICE]:
        p = mp.Process(
            target=_routed_service,
            args=(active_runtime(), free_port, name),
            daemon=True,
        )
        p.start()
        service_procs.append(p)

    wait_for_copies(free_port, SERVICE, N_COPIES)
    wait_for_services(free_port, OTHER_SERVICE)

    yield free_port

    for p in service_procs:
        quiet_kill(p)
    quiet_kill(rproc)


# ── tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestBroadcastAsync:
    """await conn.broadcast() fan-out tests via AsyncRouter → N copies."""

    async def _connect(self, port: int):
        client = AsyncClient()
        conn = await client.connect(TCPTransport(HOST, port), runtime=active_runtime())
        return client, conn

    async def test_broadcast_reaches_all_copies(self, broadcast_setup):
        client, conn = await self._connect(broadcast_setup)
        try:
            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo("ping")
            assert isinstance(results, dict)
            assert len(results) == N_COPIES
        finally:
            await client.stop()

    async def test_broadcast_all_values_correct(self, broadcast_setup):
        client, conn = await self._connect(broadcast_setup)
        payload = {"test": "async-broadcast", "numbers": [1, 2, 3]}
        try:
            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo(payload)
            assert len(results) == N_COPIES
            assert all(v == payload for v in results.values())
        finally:
            await client.stop()

    async def test_broadcast_node_ids_in_result(self, broadcast_setup):
        """The keys are the ids of the nodes that run a copy."""
        client, conn = await self._connect(broadcast_setup)
        try:
            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo("name-check")
            invalidate_members(client._conn_num)
            expected = {
                node["name"]
                for node in get_available_members(client._conn_num)
                if f"{SERVICE}.echo" in (node["methods"] or ())
            }
            assert len(expected) == N_COPIES
            assert set(results.keys()) == expected
        finally:
            await client.stop()

    async def test_broadcast_identity_int(self, broadcast_setup):
        client, conn = await self._connect(broadcast_setup)
        try:
            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).identity(99)
            assert len(results) == N_COPIES
            assert all(v == 99 for v in results.values())
        finally:
            await client.stop()

    async def test_broadcast_string_payload(self, broadcast_setup):
        client, conn = await self._connect(broadcast_setup)
        try:
            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo(
                "hello async broadcast"
            )
            assert len(results) == N_COPIES
            assert all(v == "hello async broadcast" for v in results.values())
        finally:
            await client.stop()

    async def test_broadcast_large_payload(self, broadcast_setup):
        client, conn = await self._connect(broadcast_setup)
        payload = list(range(5_000))
        try:
            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo(payload)
            assert len(results) == N_COPIES
            assert all(v == payload for v in results.values())
        finally:
            await client.stop()

    async def test_broadcast_multiple_sequential_calls(self, broadcast_setup):
        client, conn = await self._connect(broadcast_setup)
        try:
            for i in range(5):
                results = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo(i)
                assert len(results) == N_COPIES
                assert all(v == i for v in results.values())
        finally:
            await client.stop()

    async def test_broadcast_nowait_does_not_raise(self, broadcast_setup):
        """broadcast_nowait() is fire-and-forget; no response is awaited."""
        client, conn = await self._connect(broadcast_setup)
        try:
            await conn.broadcast_nowait(SERVICE).echo("fire-and-forget")
            await asyncio.sleep(0.1)
        finally:
            await client.stop()

    async def test_broadcast_reaches_only_the_named_service(self, broadcast_setup):
        """Other services with the same methods are left out."""
        client, conn = await self._connect(broadcast_setup)
        try:
            others = await conn.broadcast(OTHER_SERVICE, timeout=TIMEOUT).echo(
                "targeted"
            )
            assert list(others.values()) == ["targeted"]
            copies = await conn.broadcast(SERVICE, timeout=TIMEOUT).echo("copies")
            assert len(copies) == N_COPIES
            assert others.keys().isdisjoint(copies)
        finally:
            await client.stop()

    async def test_concurrent_broadcasts_via_gather(self, broadcast_setup):
        """Broadcasts fired simultaneously with asyncio.gather all succeed."""
        clients = []
        try:
            conns = []
            for _ in range(5):
                client, conn = await self._connect(broadcast_setup)
                clients.append(client)
                conns.append(conn)

            results_list = await asyncio.gather(
                *[
                    conn.broadcast(SERVICE, timeout=TIMEOUT).echo(i)
                    for i, conn in enumerate(conns)
                ]
            )
            for i, results in enumerate(results_list):
                assert len(results) == N_COPIES
                assert all(v == i for v in results.values())
        finally:
            await asyncio.gather(*[c.stop() for c in clients], return_exceptions=True)
