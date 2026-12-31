"""
Async integration tests for on_member_added / on_member_removed event handlers.

Mirrors tests/integration/test_events.py using daffi.aio.
Layout: AsyncClient (watcher) connected to an AsyncRouter.

A handler gets the ``client_name`` of a client, or the generated id of a node
that runs services: the key of that node in the result of a broadcast.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp

import pytest

from daffi import TCPTransport
from daffi.aio import AsyncClient, AsyncService

from .conftest import (
    HOST,
    SERVICE,
    wait_for_port,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

_EVENT_TIMEOUT = 15


# ── subprocess helpers ─────────────────────────────────────────────────────────


def _routed_service_proc(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        service = AsyncService(SERVICE)

        @service.callback
        async def ping():
            return "pong"

        await service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
        await service.join()

    asyncio.run(_main())


def _client_proc(runtime: str, port: int, name: str) -> None:
    silence_subprocess(runtime)

    async def _main():
        client = AsyncClient(client_name=name)
        await client.connect(TCPTransport(HOST, port), runtime=runtime)
        await client.join()

    asyncio.run(_main())


async def _service_node(conn) -> str:
    """The id of the only node that runs the service."""
    await conn.wait_for_services(SERVICE, timeout=_EVENT_TIMEOUT)
    (node,) = await conn.broadcast(SERVICE, timeout=_EVENT_TIMEOUT).ping()
    return node


# ── fixtures ───────────────────────────────────────────────────────────────────


@pytest.fixture
def router_port(free_port):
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
    yield free_port
    quiet_kill(proc)


# ── tests ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestMemberAddedEventAsync:
    """on_member_added fires when a new peer registers."""

    async def test_decorator_fires_on_join(self, router_port):
        loop = asyncio.get_running_loop()  # sync handlers run on a thread
        received: list[str] = []
        event = asyncio.Event()

        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_port), runtime=active_runtime()
        )

        @conn.on_member_added
        def _on_added(name: str):
            received.append(name)
            loop.call_soon_threadsafe(event.set)

        proc = mp.Process(
            target=_routed_service_proc,
            args=(active_runtime(), router_port),
            daemon=True,
        )
        proc.start()
        try:
            await asyncio.wait_for(event.wait(), timeout=_EVENT_TIMEOUT)
            assert await _service_node(conn) in received
        finally:
            await client.stop()
            quiet_kill(proc)

    async def test_watcher_does_not_see_itself(self, router_port):
        loop = asyncio.get_running_loop()  # sync handlers run on a thread
        received: list[str] = []
        event = asyncio.Event()

        client = AsyncClient(client_name="evt-watcher-self")
        conn = await client.connect(
            TCPTransport(HOST, router_port), runtime=active_runtime()
        )

        @conn.on_member_added
        def _on_added(name: str):
            received.append(name)
            loop.call_soon_threadsafe(event.set)

        proc = mp.Process(
            target=_routed_service_proc,
            args=(active_runtime(), router_port),
            daemon=True,
        )
        proc.start()
        try:
            await asyncio.wait_for(event.wait(), timeout=_EVENT_TIMEOUT)
            assert "evt-watcher-self" not in received
        finally:
            await client.stop()
            quiet_kill(proc)

    async def test_correct_name_passed(self, router_port):
        """A client is announced by its ``client_name``."""
        loop = asyncio.get_running_loop()  # sync handlers run on a thread
        received: list[str] = []
        event = asyncio.Event()

        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_port), runtime=active_runtime()
        )

        @conn.on_member_added
        def _on_added(name: str):
            received.append(name)
            loop.call_soon_threadsafe(event.set)

        expected_name = "evt-named-client"
        proc = mp.Process(
            target=_client_proc,
            args=(active_runtime(), router_port, expected_name),
            daemon=True,
        )
        proc.start()
        try:
            await asyncio.wait_for(event.wait(), timeout=_EVENT_TIMEOUT)
            assert expected_name in received
        finally:
            await client.stop()
            quiet_kill(proc)

    async def test_multiple_handlers_all_called(self, router_port):
        loop = asyncio.get_running_loop()  # sync handlers run on a thread
        received_a: list[str] = []
        received_b: list[str] = []
        event_a = asyncio.Event()
        event_b = asyncio.Event()

        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_port), runtime=active_runtime()
        )

        @conn.on_member_added
        def _handler_a(name: str):
            received_a.append(name)
            loop.call_soon_threadsafe(event_a.set)

        @conn.on_member_added
        def _handler_b(name: str):
            received_b.append(name)
            loop.call_soon_threadsafe(event_b.set)

        proc = mp.Process(
            target=_routed_service_proc,
            args=(active_runtime(), router_port),
            daemon=True,
        )
        proc.start()
        try:
            await asyncio.gather(
                asyncio.wait_for(event_a.wait(), timeout=_EVENT_TIMEOUT),
                asyncio.wait_for(event_b.wait(), timeout=_EVENT_TIMEOUT),
            )
            node = await _service_node(conn)
            assert node in received_a
            assert node in received_b
        finally:
            await client.stop()
            quiet_kill(proc)


@pytest.mark.asyncio
class TestMemberRemovedEventAsync:
    """on_member_removed fires when a peer disconnects."""

    async def test_fires_on_graceful_disconnect(self, router_port):
        loop = asyncio.get_running_loop()  # sync handlers run on a thread
        removed: list[str] = []
        joined = asyncio.Event()
        event = asyncio.Event()

        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_port), runtime=active_runtime()
        )

        @conn.on_member_added
        def _on_added(name: str):
            loop.call_soon_threadsafe(joined.set)

        @conn.on_member_removed
        def _on_removed(name: str):
            removed.append(name)
            loop.call_soon_threadsafe(event.set)

        proc = mp.Process(
            target=_routed_service_proc,
            args=(active_runtime(), router_port),
            daemon=True,
        )
        proc.start()
        try:
            await asyncio.wait_for(joined.wait(), timeout=_EVENT_TIMEOUT)
            node = await _service_node(conn)
            quiet_kill(proc)
            await asyncio.wait_for(event.wait(), timeout=_EVENT_TIMEOUT)
            assert node in removed
        finally:
            await client.stop()
            quiet_kill(proc)

    async def test_added_not_called_on_remove(self, router_port):
        loop = asyncio.get_running_loop()  # sync handlers run on a thread
        added: list[str] = []
        joined = asyncio.Event()
        removed_event = asyncio.Event()

        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_port), runtime=active_runtime()
        )

        @conn.on_member_added
        def _on_added(name: str):
            added.append(name)
            loop.call_soon_threadsafe(joined.set)

        @conn.on_member_removed
        def _on_removed(name: str):
            loop.call_soon_threadsafe(removed_event.set)

        proc = mp.Process(
            target=_routed_service_proc,
            args=(active_runtime(), router_port),
            daemon=True,
        )
        proc.start()
        try:
            await asyncio.wait_for(joined.wait(), timeout=_EVENT_TIMEOUT)
            added.clear()  # discard the join event; only care about post-kill
            quiet_kill(proc)
            await asyncio.wait_for(removed_event.wait(), timeout=_EVENT_TIMEOUT)
            await asyncio.sleep(0.3)
            assert added == [], f"on_member_added fired on a removal event: {added}"
        finally:
            await client.stop()
            quiet_kill(proc)
