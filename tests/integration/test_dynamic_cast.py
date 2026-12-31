"""
Integration test: broadcast() result grows as copies of a service join.

Layout
------
Router → 1 copy   →  broadcast() returns dict with 1 key
       → 2 copies →  broadcast() returns dict with 2 keys
       → 3 copies →  broadcast() returns dict with 3 keys

The test verifies that:
  * broadcast() fans out to *all* running copies of the service.
  * When a new copy joins, the next broadcast() sees it immediately.
  * Each copy keeps its result key (a generated node id) when others join.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import multiprocessing as mp

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_copies,
    wait_for_port,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

SERVICE = "dynamic"

# ── service subprocess ─────────────────────────────────────────────────────────


def _proc_copy(runtime: str, port: int, copy_id: int) -> None:
    """Copy of the service that exposes a single 'process' callback."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    service = Service(SERVICE)

    @service.callback
    def process(data):
        return {"result": data, "copy": copy_id}

    service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
    service.join()


# ── fixture ───────────────────────────────────────────────────────────────────


@pytest.fixture
def router_only(free_port):
    """Start only the Router; services are spawned inside the test body."""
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
    yield free_port
    quiet_kill(rproc)


# ── helpers ───────────────────────────────────────────────────────────────────


def _spawn_copy(port: int, copy_id: int) -> mp.Process:
    p = mp.Process(
        target=_proc_copy,
        args=(active_runtime(), port, copy_id),
        daemon=True,
    )
    p.start()
    return p


# ── tests ─────────────────────────────────────────────────────────────────────


class TestDynamicBroadcast:
    """broadcast() fan-out grows as copies join one at a time."""

    def test_broadcast_grows_1_to_3_copies(self, router_only):
        """
        Start with 1 copy, verify 1 key.
        Add a 2nd copy, verify 2 keys.
        Add a 3rd copy, verify 3 keys.
        Each key must belong to exactly one copy, and stay with it.
        """
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(TCPTransport(HOST, router_only), runtime=active_runtime())
        copies: list[mp.Process] = []

        try:
            payload = {"x": 1}
            seen: dict[str, int] = {}  # node id -> copy id

            for count in (1, 2, 3):
                copies.append(_spawn_copy(router_only, count))
                wait_for_copies(router_only, SERVICE, count)

                results = conn.broadcast(SERVICE, timeout=TIMEOUT).process(payload)
                assert isinstance(results, dict), "broadcast must return a dict"
                assert (
                    len(results) == count
                ), f"expected {count} key(s), got: {set(results)}"
                answered = {name: value["copy"] for name, value in results.items()}
                assert sorted(answered.values()) == list(range(1, count + 1))
                assert seen.items() <= answered.items(), "a copy changed its key"
                seen = answered

        finally:
            client.stop()
            for p in copies:
                quiet_kill(p)

    def test_broadcast_result_values_correct(self, router_only):
        """Every copy's response contains its own id and the payload."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(TCPTransport(HOST, router_only), runtime=active_runtime())
        copies: list[mp.Process] = []

        try:
            for copy_id in (1, 2, 3):
                copies.append(_spawn_copy(router_only, copy_id))
            wait_for_copies(router_only, SERVICE, 3)

            results = conn.broadcast(SERVICE, timeout=TIMEOUT).process("hello")
            assert len(results) == 3
            assert sorted(val["copy"] for val in results.values()) == [1, 2, 3]
            assert all(val["result"] == "hello" for val in results.values())

        finally:
            client.stop()
            for p in copies:
                quiet_kill(p)
