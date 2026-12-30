"""
Integration tests for on_member_added / on_member_removed event handlers.

Layout: Client (watcher) connected to a Router observes peers joining/leaving.

Each test verifies:
  * The correct handler is called (not the wrong one).
  * The peer name passed to the handler is correct: a client's client_name, or
    the generated id of a node that runs services.
  * Decorator usage and direct-call usage both work.
  * Multiple handlers on the same event are all called in registration order.
  * The watcher never sees its own name in on_member_added.

Note: only the Router layout is tested here.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import multiprocessing as mp
import threading
import time

import pytest

from .conftest import (
    HOST,
    wait_for_port,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

_EVENT_TIMEOUT = 15  # seconds to wait for an event before failing


# ── subprocess helpers ─────────────────────────────────────────────────────────


def _service_proc(runtime: str, port: int, name_pipe) -> None:
    """Minimal service: offers one method, reports the id of its node and
    blocks until killed."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    service = Service("ev-service")

    @service.callback
    def ping():
        return "pong"

    service.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
    name_pipe.send(service._daffi_node.name)
    service.join()


def _client_proc(runtime: str, port: int, name_pipe) -> None:
    """Client with a name of its own; blocks until killed."""
    silence_subprocess(runtime)
    from daffi import Client, TCPTransport

    client = Client(client_name="ev-client")
    client.connect(TCPTransport(HOST, port), runtime=runtime)
    name_pipe.send("ev-client")
    client.join()


def _start_peer(port: int, target=_service_proc) -> tuple[mp.Process, str]:
    """Connect a peer to the router; return its process and its name."""
    receiver, sender = mp.Pipe(duplex=False)
    proc = mp.Process(target=target, args=(active_runtime(), port, sender), daemon=True)
    proc.start()
    if not receiver.poll(_EVENT_TIMEOUT):
        quiet_kill(proc)
        raise TimeoutError("the peer did not connect")
    return proc, receiver.recv()


# ── fixtures ───────────────────────────────────────────────────────────────────


@pytest.fixture
def router_port(free_port):
    """Bare Router; no services pre-spawned."""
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


@pytest.fixture
def watcher(router_port):
    """Client that is not connected yet, so that a test can add its handlers
    first; then ``_watch(watcher, router_port)``."""
    from daffi import Client

    client = Client(client_name="ev-watcher")
    yield client
    client.stop()


def _watch(client, port: int) -> None:
    from daffi import TCPTransport

    client.connect(TCPTransport(HOST, port), runtime=active_runtime())


# ── Router layout ──────────────────────────────────────────────────────────────


class TestRouterMemberAdded:
    """on_member_added fires when a peer joins via Router."""

    @pytest.mark.parametrize("peer", [_service_proc, _client_proc])
    def test_fires_with_correct_name(self, router_port, watcher, peer):
        """Handler receives the joining peer's name."""
        added: list[str] = []
        arrived = threading.Event()

        @watcher.on_member_added
        def _handle(member: str):
            added.append(member)
            arrived.set()

        _watch(watcher, router_port)
        proc, name = _start_peer(router_port, peer)
        try:
            assert arrived.wait(timeout=_EVENT_TIMEOUT), "on_member_added did not fire"
            assert name in added
        finally:
            quiet_kill(proc)

    def test_decorator_and_direct_call_equivalent(self, router_port, watcher):
        """Decorator-style and direct-call registration both work."""
        by_decorator: list[str] = []
        by_call: list[str] = []
        both_done = threading.Event()

        @watcher.on_member_added
        def _deco(member: str):
            by_decorator.append(member)
            if by_call:
                both_done.set()

        watcher.on_member_added(
            lambda m: (by_call.append(m), both_done.set() if by_decorator else None)
        )

        _watch(watcher, router_port)
        proc, name = _start_peer(router_port)
        try:
            assert both_done.wait(timeout=_EVENT_TIMEOUT), "not all handlers fired"
            assert name in by_decorator
            assert name in by_call
        finally:
            quiet_kill(proc)

    def test_multiple_handlers_called_in_order(self, router_port, watcher):
        """All on_member_added handlers are called in registration order."""
        order: list[int] = []
        done = threading.Event()

        watcher.on_member_added(lambda m: order.append(1))
        watcher.on_member_added(lambda m: order.append(2))
        watcher.on_member_added(lambda m: (order.append(3), done.set()))

        _watch(watcher, router_port)
        proc, _ = _start_peer(router_port)
        try:
            assert done.wait(
                timeout=_EVENT_TIMEOUT
            ), "last on_member_added handler did not fire"
            assert order == [1, 2, 3], f"wrong call order: {order}"
        finally:
            quiet_kill(proc)

    def test_own_name_never_received(self, router_port, watcher):
        """The watcher's own connect must not appear in on_member_added."""
        added: list[str] = []
        arrived = threading.Event()

        watcher.on_member_added(lambda m: (added.append(m), arrived.set()))
        _watch(watcher, router_port)

        proc, name = _start_peer(router_port)
        try:
            arrived.wait(timeout=_EVENT_TIMEOUT)
            assert (
                watcher.client_name not in added
            ), f"watcher saw its own name in on_member_added: {added}"
            assert name in added
        finally:
            quiet_kill(proc)

    def test_on_member_removed_not_called_on_join(self, router_port, watcher):
        """on_member_removed must NOT fire when a peer joins."""
        removed: list[str] = []
        added_event = threading.Event()

        watcher.on_member_added(lambda m: added_event.set())
        watcher.on_member_removed(lambda m: removed.append(m))
        _watch(watcher, router_port)

        proc, _ = _start_peer(router_port)
        try:
            added_event.wait(timeout=_EVENT_TIMEOUT)
            # Give a short window for any spurious removed event to arrive.
            time.sleep(0.3)
            assert removed == [], f"on_member_removed fired on join: {removed}"
        finally:
            quiet_kill(proc)


class TestRouterMemberRemoved:
    """on_member_removed fires when a peer leaves via Router."""

    @pytest.mark.parametrize("peer", [_service_proc, _client_proc])
    def test_fires_with_correct_name(self, router_port, watcher, peer):
        """Handler receives the departing peer's name."""
        removed: list[str] = []
        departed = threading.Event()
        # Use on_member_added to know exactly when the peer is visible —
        # avoids spawning a probe client that would itself trigger a removed event.
        joined = threading.Event()

        watcher.on_member_added(lambda m: joined.set())
        watcher.on_member_removed(lambda m: (removed.append(m), departed.set()))
        _watch(watcher, router_port)

        proc, name = _start_peer(router_port, peer)
        try:
            assert joined.wait(timeout=_EVENT_TIMEOUT), f"{name} never joined"
        finally:
            quiet_kill(proc)
        assert departed.wait(timeout=_EVENT_TIMEOUT), "on_member_removed did not fire"
        assert name in removed

    def test_on_member_added_not_called_on_leave(self, router_port, watcher):
        """on_member_added must NOT fire when a peer leaves."""
        added: list[str] = []
        joined = threading.Event()
        removed_event = threading.Event()

        watcher.on_member_added(lambda m: (added.append(m), joined.set()))
        watcher.on_member_removed(lambda m: removed_event.set())
        _watch(watcher, router_port)

        proc, name = _start_peer(router_port)
        try:
            assert joined.wait(timeout=_EVENT_TIMEOUT), f"{name} never joined"
            added.clear()  # discard the join event; only care about post-kill
        finally:
            quiet_kill(proc)
        removed_event.wait(timeout=_EVENT_TIMEOUT)
        time.sleep(0.3)
        assert added == [], f"on_member_added fired on leave: {added}"

    def test_full_lifecycle_add_then_remove(self, router_port, watcher):
        """on_member_added fires on join, on_member_removed fires on leave."""
        added: list[str] = []
        removed: list[str] = []
        added_ev = threading.Event()
        removed_ev = threading.Event()

        watcher.on_member_added(lambda m: (added.append(m), added_ev.set()))
        watcher.on_member_removed(lambda m: (removed.append(m), removed_ev.set()))
        _watch(watcher, router_port)

        proc, name = _start_peer(router_port)
        try:
            assert added_ev.wait(timeout=_EVENT_TIMEOUT), "on_member_added never fired"
            assert name in added
        finally:
            quiet_kill(proc)

        assert removed_ev.wait(timeout=_EVENT_TIMEOUT), "on_member_removed never fired"
        assert name in removed
