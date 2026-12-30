"""
Async integration test: broadcast() result grows as copies of a service join.

Mirrors tests/integration/test_dynamic_cast.py using daffi.aio.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp
import time

import pytest

from daffi import TCPTransport
from daffi.aio import AsyncClient, AsyncService

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    wait_for_copies,
    wait_for_port,
    silence_subprocess,
    quiet_kill,
    proc_router,
)


def _process_service(runtime: str, port: int, copy_id: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        service = AsyncService(SERVICE)

        @service.callback
        async def process(data):
            return {"result": data, "copy": copy_id}

        await service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
        await service.join()

    asyncio.run(_main())


@pytest.fixture
def router_only(free_port):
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
    time.sleep(0.1)
    yield free_port
    quiet_kill(proc)


@pytest.mark.asyncio
class TestDynamicBroadcastAsync:

    async def test_broadcast_grows_as_copies_join(self, router_only):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_only), runtime=active_runtime()
        )
        service_procs = []

        try:
            for i in range(3):
                proc = mp.Process(
                    target=_process_service,
                    args=(active_runtime(), router_only, i),
                    daemon=True,
                )
                proc.start()
                service_procs.append(proc)

                # Wait until this copy is registered.
                await asyncio.to_thread(wait_for_copies, router_only, SERVICE, i + 1)

                results = await conn.broadcast(SERVICE, timeout=TIMEOUT).process(
                    f"data-{i}"
                )
                assert len(results) == i + 1, (
                    f"After copy {i} joined, expected {i + 1} results, "
                    f"got {len(results)}: {list(results)}"
                )
                for val in results.values():
                    assert isinstance(val, dict)
                    assert val["result"] == f"data-{i}"
        finally:
            await client.stop()
            for p in service_procs:
                quiet_kill(p)

    async def test_each_copy_has_its_own_result_key(self, router_only):
        """The keys tell the copies apart and stay the same between calls."""
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_only), runtime=active_runtime()
        )
        service_procs = []

        try:
            for i in range(2):
                proc = mp.Process(
                    target=_process_service,
                    args=(active_runtime(), router_only, i),
                    daemon=True,
                )
                proc.start()
                service_procs.append(proc)
            await asyncio.to_thread(wait_for_copies, router_only, SERVICE, 2)

            results = await conn.broadcast(SERVICE, timeout=TIMEOUT).process("name")
            assert len(results) == 2
            assert {v["copy"] for v in results.values()} == {0, 1}
            again = await conn.broadcast(SERVICE, timeout=TIMEOUT).process("name")
            assert again == results
        finally:
            await client.stop()
            for p in service_procs:
                quiet_kill(p)
