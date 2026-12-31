"""
Integration tests for broadcast() — blocking fan-out.

broadcast("x") sends a call to *every* running copy of the service "x" and
returns a ``{node: result}`` dict; the keys are generated node ids.
broadcast_nowait() does the same without waiting for responses.

Layout
------
Client → Router → N copies of one service (+ another service that must not be
reached)
"""

from __future__ import annotations
from tests.conftest import active_runtime

import multiprocessing as mp
import time

import pytest

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    wait_for_copies,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
    proc_routed_service,
    proc_router,
)

N_COPIES = 5  # number of service processes for broadcast tests
COPIED = "broadcast-target"  # the service that runs N_COPIES times


# ── subprocess entry points ───────────────────────────────────────────────────


def _routed_copy(runtime: str, port: int, copy_id: int) -> None:
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    service = Service(COPIED)

    @service.callback
    def echo(payload):
        return payload

    @service.callback
    def identity(value: int) -> int:
        return value

    @service.callback
    def which_copy() -> int:
        return copy_id

    service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
    service.join()


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def broadcast_setup(free_port):
    """Start Router + N_COPIES service subprocesses; yield the router port."""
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
    for i in range(N_COPIES):
        p = mp.Process(
            target=_routed_copy, args=(active_runtime(), free_port, i), daemon=True
        )
        p.start()
        service_procs.append(p)

    wait_for_copies(free_port, COPIED, N_COPIES)

    yield free_port

    for p in service_procs:
        quiet_kill(p)
    quiet_kill(rproc)


@pytest.fixture
def other_service(broadcast_setup):
    """One more service on the same router, which offers ``echo`` too."""
    proc = mp.Process(
        target=proc_routed_service,
        args=(active_runtime(), broadcast_setup),
        daemon=True,
    )
    proc.start()
    wait_for_services(broadcast_setup, SERVICE)
    yield SERVICE
    quiet_kill(proc)


# ── tests ─────────────────────────────────────────────────────────────────────


class TestBroadcast:
    """broadcast() fan-out tests via Router → N copies of a service."""

    def _connect(self, port: int):
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(TCPTransport(HOST, port), runtime=active_runtime())
        return client, conn

    def test_broadcast_reaches_all_copies(self, broadcast_setup):
        """broadcast() returns one entry per copy."""
        client, conn = self._connect(broadcast_setup)
        try:
            results = conn.broadcast(COPIED, timeout=TIMEOUT).echo("ping")
            assert isinstance(results, dict)
            assert len(results) == N_COPIES
        finally:
            client.stop()

    def test_broadcast_all_values_correct(self, broadcast_setup):
        """Every copy echoes the payload unchanged."""
        client, conn = self._connect(broadcast_setup)
        payload = {"test": "broadcast", "numbers": [1, 2, 3]}
        try:
            results = conn.broadcast(COPIED, timeout=TIMEOUT).echo(payload)
            assert len(results) == N_COPIES
            assert all(v == payload for v in results.values())
        finally:
            client.stop()

    def test_broadcast_result_has_each_copy_once(self, broadcast_setup):
        """Every copy answers for itself, under a key that stays the same."""
        client, conn = self._connect(broadcast_setup)
        try:
            results = conn.broadcast(COPIED, timeout=TIMEOUT).which_copy()
            assert sorted(results.values()) == list(range(N_COPIES))
            assert conn.broadcast(COPIED, timeout=TIMEOUT).which_copy() == results
        finally:
            client.stop()

    def test_broadcast_identity_int(self, broadcast_setup):
        """broadcast() with an integer argument."""
        client, conn = self._connect(broadcast_setup)
        try:
            results = conn.broadcast(COPIED, timeout=TIMEOUT).identity(99)
            assert len(results) == N_COPIES
            assert all(v == 99 for v in results.values())
        finally:
            client.stop()

    def test_broadcast_string_payload(self, broadcast_setup):
        client, conn = self._connect(broadcast_setup)
        try:
            results = conn.broadcast(COPIED, timeout=TIMEOUT).echo("hello broadcast")
            assert len(results) == N_COPIES
            assert all(v == "hello broadcast" for v in results.values())
        finally:
            client.stop()

    def test_broadcast_large_payload(self, broadcast_setup):
        """broadcast() works with a payload that is several KB."""
        client, conn = self._connect(broadcast_setup)
        payload = list(range(5_000))
        try:
            results = conn.broadcast(COPIED, timeout=TIMEOUT).echo(payload)
            assert len(results) == N_COPIES
            assert all(v == payload for v in results.values())
        finally:
            client.stop()

    def test_broadcast_multiple_sequential_calls(self, broadcast_setup):
        """Same connection can broadcast() several times in a row."""
        client, conn = self._connect(broadcast_setup)
        try:
            for i in range(5):
                results = conn.broadcast(COPIED, timeout=TIMEOUT).echo(i)
                assert len(results) == N_COPIES
                assert all(v == i for v in results.values())
        finally:
            client.stop()

    def test_broadcast_nowait_does_not_raise(self, broadcast_setup):
        """broadcast_nowait() must not block or raise; it's fire-and-forget."""
        client, conn = self._connect(broadcast_setup)
        try:
            # broadcast_nowait returns immediately with no result to check.
            conn.broadcast_nowait(COPIED).echo("fire-and-forget")
            # Give services a moment to process before teardown.
            time.sleep(0.1)
        finally:
            client.stop()

    def test_broadcast_reaches_only_the_named_service(
        self, broadcast_setup, other_service
    ):
        """A service with a method of the same name is left alone."""
        client, conn = self._connect(broadcast_setup)
        try:
            only = conn.broadcast(other_service, timeout=TIMEOUT).echo("targeted")
            assert list(only.values()) == ["targeted"]

            copies = conn.broadcast(COPIED, timeout=TIMEOUT).echo("targeted")
            assert len(copies) == N_COPIES
            assert not only.keys() & copies.keys()
        finally:
            client.stop()
