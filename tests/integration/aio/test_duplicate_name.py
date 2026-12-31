"""
Async integration tests for duplicate names.

Mirrors tests/integration/test_duplicate_name.py using daffi.aio.
Clients: last connection wins, a new client with the same client_name evicts
the existing one.  Services: copies of each other on a router, refused on one
stand-alone address.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp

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


@pytest.fixture
def router_fixture(free_port):
    proc = mp.Process(
        target=proc_router, args=(active_runtime(), free_port), daemon=True
    )
    proc.start()
    wait_for_port(free_port, proc=proc)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def service_fixture(free_port):
    proc = mp.Process(
        target=proc_service, args=(active_runtime(), free_port), daemon=True
    )
    proc.start()
    wait_for_port(free_port, proc=proc)
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(proc)


async def _connect(port: int, name: str):
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    client = AsyncClient(client_name=name)
    conn = await client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    return client, conn


@pytest.mark.asyncio
class TestDuplicateNameRouterAsync:

    async def test_second_connect_same_name_succeeds(self, router_fixture):
        """Two AsyncClients with the same client_name both connect (eviction)."""
        client1, _ = await _connect(router_fixture, "dup-aio-client")
        client2, _ = await _connect(router_fixture, "dup-aio-client")

        try:
            assert client2._conn_num is not None, "client2 should be connected"
        finally:
            await client2.stop()
            await client1.stop()

    async def test_reconnect_after_stop_succeeds(self, router_fixture):
        """The name is free again after an explicit stop()."""
        client1, _ = await _connect(router_fixture, "dup-aio-reconnect")
        await client1.stop()
        await asyncio.sleep(0.1)

        client2, _ = await _connect(router_fixture, "dup-aio-reconnect")
        try:
            assert client2._conn_num is not None
        finally:
            await client2.stop()

    async def test_services_of_one_name_are_copies(self, router_fixture):
        """A second service of the same name does not evict the first."""
        copies = [
            mp.Process(
                target=proc_routed_service,
                args=(active_runtime(), router_fixture),
                daemon=True,
            )
            for _ in range(2)
        ]
        for proc in copies:
            proc.start()
        try:
            wait_for_copies(router_fixture, SERVICE, 2)
            client, conn = await _connect(router_fixture, "dup-aio-caller")
            try:
                results = await conn.broadcast(SERVICE, timeout=TIMEOUT).add(1, 2)
                assert list(results.values()) == [3, 3]
            finally:
                await client.stop()
        finally:
            for proc in copies:
                quiet_kill(proc)


@pytest.mark.asyncio
class TestDuplicateNameServiceAsync:

    async def test_second_connect_same_name_succeeds(self, service_fixture):
        client1, _ = await _connect(service_fixture, "dup-aio-svc-c")
        client2, conn2 = await _connect(service_fixture, "dup-aio-svc-c")

        try:
            assert client2._conn_num is not None
            assert await conn2.rpc(SERVICE, timeout=TIMEOUT).add(1, 2) == 3
        finally:
            await client2.stop()
            await client1.stop()

    async def test_second_service_of_one_name_is_refused(self, free_port):
        """On one stand-alone address nothing tells the two apart."""
        from daffi import TCPTransport
        from daffi.aio import AsyncService
        from daffi.exceptions import InitializationError

        async def who():
            return "first"

        first = AsyncService("dup-aio-service", callbacks=[who])
        second = AsyncService("dup-aio-service", callbacks=[who])
        address = TCPTransport(HOST, free_port)
        await first.start(address, runtime=active_runtime())
        try:
            with pytest.raises(InitializationError, match="dup-aio-service"):
                await second.start(address, runtime=active_runtime())
            client, conn = await _connect(free_port, "dup-aio-caller")
            try:
                result = await conn.rpc("dup-aio-service", timeout=TIMEOUT).who()
                assert result == "first"
            finally:
                await client.stop()
        finally:
            await first.stop()
