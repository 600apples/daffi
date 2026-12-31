"""
Integration tests for server-side handling of duplicate names.

**Last-connection-wins semantics** for the ``client_name`` of a client:

When a new client connects with a name already registered on the router/service,
the *existing* (stale) connection is forcibly evicted and the new client takes
over the slot.  This handles the common real-world case where a client crashes
or loses network connectivity without sending a TCP FIN — the server never
runs ``diconnectionHandler`` for the dead socket, so without eviction the
slot would be permanently blocked.

Services are not named that way: their nodes have generated names, so nodes that
offer a service of the same name are copies of it and stay side by side.

What this file pins down:

1. **Reconnect takes over** while the original client is still nominally alive
   but the new one attempts a fresh connect with the same name — the original
   gets evicted (its socket closed by the server), the newcomer succeeds.

2. **Reconnect with the same name succeeds** after a clean ``stop()`` — the
   server's ``diconnectionHandler`` removes the slot when the original client's
   TCP FIN arrives.

3. **Second client connects immediately** when the slot is in use — eviction
   means the first attempt succeeds rather than retrying.

4. **Copies of a service** on one router do not evict each other.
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
    proc_routed_service,
    proc_router,
    quiet_kill,
    silence_subprocess,
    wait_for_copies,
    wait_for_port,
)

# ── subprocess targets (module-level so spawn can pickle them) ────────────────


def _service_only(runtime: str, port: int) -> None:
    """Bare service with no methods — keeps the test focused on the
    handshake / channel-registration path rather than RPC dispatch."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    s = Service("dup")
    s.start(TCPTransport(HOST, port), workers=2, runtime=runtime)
    s.join()


def _holding_client(runtime: str, port: int, name: str, ready, release) -> None:
    """Connect as *name* to a Service or Router, signal readiness, hold the
    connection until *release* is set, then ``stop()`` cleanly."""
    silence_subprocess(runtime)
    from daffi import Client, TCPTransport

    client = Client(client_name=name)
    client.connect(TCPTransport(HOST, port), runtime=runtime)
    ready.set()
    release.wait(timeout=30)
    client.stop()


# ── helpers ───────────────────────────────────────────────────────────────────


def _connect(client, port: int):
    from daffi import TCPTransport

    return client.connect(TCPTransport(HOST, port), runtime=active_runtime())


def _wait_for_client(port: int, name: str, *, present: bool = True) -> None:
    """Block until the router on *port* lists the client *name*, or no longer
    does.  A client offers nothing, so ``wait_for_services`` cannot see it."""
    from daffi import Client
    from daffi._bindings import get_available_members, invalidate_members

    probe = Client()
    _connect(probe, port)
    deadline = time.monotonic() + 5.0
    try:
        while True:
            invalidate_members(probe._conn_num)
            names = {m["name"] for m in get_available_members(probe._conn_num)}
            if (name in names) == present:
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"{name!r} present={not present}: {names}")
            time.sleep(0.05)
    finally:
        probe.stop()


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def router_proc(free_port):
    p = mp.Process(
        target=proc_router,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    p.start()
    wait_for_port(free_port)
    yield free_port, p
    quiet_kill(p)


@pytest.fixture
def service_proc(free_port):
    p = mp.Process(
        target=_service_only,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    p.start()
    wait_for_port(free_port)
    yield free_port, p
    quiet_kill(p)


# ── last-connection-wins (eviction) tests ─────────────────────────────────────


class TestLastConnectionWins:
    """A new client connecting with a name that is already registered evicts the
    existing (stale/zombie) client and takes over the slot."""

    def test_router_evicts_stale_slot_on_reconnect(self, router_proc):
        """Second client with the same ``client_name`` takes over from the first.

        The first holder's socket is closed by the router when evicted; the
        second's ``connect()`` must succeed.
        """
        from daffi import Client

        port, _ = router_proc
        ready = mp.Event()
        release = mp.Event()

        holder = mp.Process(
            target=_holding_client,
            args=(active_runtime(), port, "twin", ready, release),
            daemon=True,
        )
        holder.start()
        newcomer = Client(client_name="twin")
        try:
            assert ready.wait(timeout=10), "holder failed to connect"

            # Newcomer claims the same name — must succeed by evicting the holder.
            _connect(newcomer, port)
            assert newcomer._conn_num is not None, "newcomer should have connected"

            # Newcomer is now the active client with that name.
            _wait_for_client(port, "twin")
        finally:
            newcomer.stop()
            release.set()
            holder.join(timeout=5.0)
            if holder.is_alive():
                quiet_kill(holder)

    def test_service_evicts_stale_slot_on_reconnect(self, service_proc):
        """Same eviction guarantee for Service (separate ``onHandshake`` path)."""
        from daffi import Client

        port, _ = service_proc
        ready = mp.Event()
        release = mp.Event()

        holder = mp.Process(
            target=_holding_client,
            args=(active_runtime(), port, "twin-svc", ready, release),
            daemon=True,
        )
        holder.start()
        newcomer = Client(client_name="twin-svc")
        try:
            assert ready.wait(timeout=10), "holder failed to connect"

            _connect(newcomer, port)
            assert newcomer._conn_num is not None
        finally:
            newcomer.stop()
            release.set()
            holder.join(timeout=5.0)
            if holder.is_alive():
                quiet_kill(holder)


# ── positive tests (reconnect / takeover after clean stop) ────────────────────


class TestReconnectAfterStop:
    """A name freed by ``stop()`` must be claimable again — by the same
    ``Client`` object or by a fresh process."""

    def test_same_client_can_reconnect_with_same_name(self, router_proc):
        """The literal user-reported scenario: connect, stop, connect again
        with the same ``client_name``."""
        from daffi import Client
        from daffi.exceptions import InitializationError

        port, _ = router_proc
        client = Client(client_name="recyclable")
        _connect(client, port)
        assert client._conn_num is not None
        client.stop()
        assert client._conn_num is None

        deadline = time.monotonic() + 5.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                _connect(client, port)
                break
            except InitializationError as exc:
                last_err = exc
                time.sleep(0.05)
        else:
            raise AssertionError(
                f"reconnect with same name never succeeded: {last_err}"
            )

        try:
            assert client._conn_num is not None
        finally:
            client.stop()

    def test_other_process_can_take_over_after_stop(self, router_proc):
        """Process A claims the name then disconnects cleanly; process B
        then connects with the same name and succeeds."""
        from daffi import Client

        port, _ = router_proc

        first_ready = mp.Event()
        first_release = mp.Event()
        first = mp.Process(
            target=_holding_client,
            args=(active_runtime(), port, "shared-id", first_ready, first_release),
            daemon=True,
        )
        first.start()
        try:
            assert first_ready.wait(timeout=10)
            first_release.set()
            first.join(timeout=10)
            assert not first.is_alive()
        finally:
            if first.is_alive():
                quiet_kill(first)

        _wait_for_client(port, "shared-id", present=False)

        b = Client(client_name="shared-id")
        _connect(b, port)
        try:
            assert b._conn_num is not None
        finally:
            b.stop()

    def test_second_client_connects_via_eviction(self, router_proc):
        """A second client whose target name is in use must connect on the
        first attempt by evicting the stale holder — no retry needed."""
        from daffi import Client

        port, _ = router_proc

        ready = mp.Event()
        release = mp.Event()
        holder = mp.Process(
            target=_holding_client,
            args=(active_runtime(), port, "auto-id", ready, release),
            daemon=True,
        )
        holder.start()
        try:
            assert ready.wait(timeout=10)

            client = Client(client_name="auto-id")
            _connect(client, port)
            assert client._conn_num is not None

            try:
                _wait_for_client(port, "auto-id")
            finally:
                client.stop()
        finally:
            release.set()
            if holder.is_alive():
                quiet_kill(holder)
            holder.join(timeout=5.0)


# ── same service_name on one router ───────────────────────────────────────────


def test_copies_of_a_service_do_not_evict_each_other(router_proc):
    from daffi import Client

    port, _ = router_proc
    copies = [
        mp.Process(
            target=proc_routed_service, args=(active_runtime(), port), daemon=True
        )
        for _ in range(2)
    ]
    for p in copies:
        p.start()
    client = Client()
    try:
        wait_for_copies(port, SERVICE, 2)
        conn = _connect(client, port)
        replies = conn.broadcast(SERVICE, timeout=TIMEOUT).add(1, 2)
        assert list(replies.values()) == [3, 3]
    finally:
        client.stop()
        for p in copies:
            quiet_kill(p)
