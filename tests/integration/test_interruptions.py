"""
Integration tests for connection interruption scenarios.

What is tested
--------------
Each test deliberately disrupts the server-side process and verifies that
the client reacts correctly — no infinite hangs and the correct exception type.

Interruption mechanisms used
----------------------------
  SIGSTOP  — freeze the process (simulates a stalled / overloaded node).
              The client's pending call must time out.
  SIGKILL  — instant termination (simulates OOM kill, hardware failure).
              The client receives a write / read error on the next operation.
  SIGCONT  — resume a STOPped process (used in cleanup / resume tests).
  proc.terminate() — SIGTERM; used for clean teardown.

Exception types produced by the native layer (and how daffi surfaces them)
--------------------------------------------------------------------------
  TimeoutError         (builtins)          — rpc() call timed out waiting
                                             for a response from a frozen server.
  TransmissionFailure  (daffi._rpc_proxy)  — wraps native-side failures on
                                             the wire (WriteError, ReadError,
                                             ClientNotInitialized, …).  Any
                                             write/read error on a dead or
                                             severed connection surfaces as
                                             this exception.
  InitializationError  (daffi.exceptions)  — Client.connect() failed because
                                             the server is not listening.

Scenarios
---------
  1  Service killed → existing call raises TransmissionFailure
  2  Connect to dead service → InitializationError
  3  Service frozen (SIGSTOP) → TimeoutError within RPC timeout
  4  Service frozen then resumed (SIGCONT) → call eventually succeeds
  5  One copy of a service killed → broadcast() to the others still succeeds
  6  Big message (8 MiB) + frozen server → fails (ValueError/TimeoutError)
  7  Big message round-trip succeeds after service restart
  8  Disconnected raised immediately despite a huge RPC timeout

All subprocess targets are module-level functions so they pickle correctly
under the "spawn" start method that the integration conftest.py now enforces
(see ``tests/integration/conftest.py`` for the rationale — fork is unsafe on
macOS once the parent pytest process has imported the native ``daffi.dfcore``
extension).
"""

from __future__ import annotations
from tests.conftest import active_runtime

import multiprocessing as mp
import os
import signal
import threading
import time

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_port,
    proc_router,
    wait_for_copies,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
)
from daffi.exceptions import (
    Disconnected,
    InitializationError,
    RemoteCallError,
    TransmissionFailure,
)

# ── constants ──────────────────────────────────────────────────────────────────

BIG_MSG_SIZE = 8 * 1024 * 1024  # 8 MiB — large enough to stress the buffer
N_COPIES = 4  # copies of the service for broadcast / partial-result tests


# ── subprocess targets (module-level so they are picklable) ───────────────────


def _intr_service(runtime: str, port: int) -> None:
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    svc = Service("intr")

    @svc.callback
    def echo(payload):
        return payload

    svc.start(TCPTransport(HOST, port), runtime=runtime)
    svc.join()


def _intr_slow_service(runtime: str, port: int) -> None:
    """Service whose only method sleeps 60 s before replying — lets tests
    reliably kill it while a call is in-flight."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    svc = Service("intr")

    @svc.callback
    def slow_echo(payload):
        time.sleep(60)
        return payload

    svc.start(TCPTransport(HOST, port), runtime=runtime)
    svc.join()


def _intr_routed_service(runtime: str, port: int) -> None:
    """One copy of the service "intr" on a router.  ``pid`` tells the copies
    apart."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    svc = Service("intr")

    @svc.callback
    def echo(payload):
        return payload

    @svc.callback
    def pid():
        return os.getpid()

    svc.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
    svc.join()


# ── helpers ───────────────────────────────────────────────────────────────────


def _start(target, port: int) -> mp.Process:
    p = mp.Process(target=target, args=(active_runtime(), port), daemon=True)
    p.start()
    return p


def _start_service(port: int, target=_intr_service) -> mp.Process:
    p = _start(target, port)
    wait_for_port(port)
    wait_for_services(port, "intr")
    return p


def _start_router(port: int) -> mp.Process:
    p = _start(proc_router, port)
    wait_for_port(port)
    return p


def _start_copies(port: int, count: int) -> list[mp.Process]:
    """*count* copies of the service "intr", all known to the router."""
    procs = [_start(_intr_routed_service, port) for _ in range(count)]
    wait_for_copies(port, "intr", count)
    return procs


def _connect(port: int):
    """Return (client, conn) connected to *port*."""
    from daffi import Client, TCPTransport

    client = Client()
    conn = client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    return client, conn


def _sigkill(proc: mp.Process, *, wait: float = 0.3) -> None:
    """SIGKILL *proc* and wait for it to exit."""
    try:
        os.kill(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.join(timeout=5)
    time.sleep(wait)


def _sigstop(proc: mp.Process) -> None:
    """SIGSTOP *proc* and wait until the kernel reports it stopped.

    Without the wait, a follow-up RPC can still complete under load: the
    request was already in the service's run queue (or the TCP ACK race)
    before the stop took effect, so the client never sees TimeoutError.
    """
    os.kill(proc.pid, signal.SIGSTOP)
    deadline = time.monotonic() + 2.0
    status_path = f"/proc/{proc.pid}/status"
    while time.monotonic() < deadline:
        try:
            with open(status_path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("State:"):
                        # T = stopped (job control); t = tracing stop.
                        if line.split()[1] in ("T", "t"):
                            return
                        break
        except FileNotFoundError:
            return
        time.sleep(0.01)
    raise AssertionError(
        f"process {proc.pid} did not enter stopped state after SIGSTOP"
    )


def _sigcont(proc: mp.Process) -> None:
    try:
        os.kill(proc.pid, signal.SIGCONT)
    except ProcessLookupError:
        pass


# ── Scenario 1: service killed, existing call raises ─────────────────────────


class TestServiceKilled:
    def test_call_on_dead_connection_raises(self, free_port):
        """After SIGKILL, rpc() on the stale connection raises TransmissionFailure.

        The underlying native error surfaces as ``WriteError`` or
        ``ClientNotInitialized`` depending on whether the disconnect watcher
        has already marked the connection dead — both flow through
        ``system_exception_handler`` and are re-raised as
        :class:`~daffi._rpc_proxy.TransmissionFailure`.
        """
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        try:
            assert conn.rpc("intr", timeout=TIMEOUT).echo("ping") == "ping"
            _sigkill(svc)
            with pytest.raises(TransmissionFailure):
                conn.rpc("intr", timeout=5).echo("after kill")
        finally:
            client.stop()
            quiet_kill(svc)

    def test_connect_to_dead_service_raises(self, free_port):
        """Client.connect() to a terminated service raises InitializationError."""
        svc = _start_service(free_port)
        _sigkill(svc)  # server is gone

        from daffi import Client, TCPTransport

        client = Client()
        with pytest.raises(InitializationError):
            client.connect(TCPTransport(HOST, free_port), runtime=active_runtime())
        # client was never connected so no stop() needed


# ── Scenario 2: service frozen (SIGSTOP) ──────────────────────────────────────


class TestServiceFrozen:
    def test_frozen_server_causes_timeout(self, free_port):
        """SIGSTOP freezes the server; the client times out waiting for a response."""
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        try:
            assert conn.rpc("intr", timeout=TIMEOUT).echo("warm") == "warm"
            _sigstop(svc)
            with pytest.raises(TimeoutError):
                conn.rpc("intr", timeout=2).echo("frozen")
        finally:
            client.stop()
            # Use SIGKILL (not SIGCONT+SIGTERM) so the service's daffi-poller
            # never runs after the client has already closed the TCP side —
            # resuming first creates a race that can segfault the native layer.
            _sigkill(svc)

    def test_frozen_then_resumed_call_succeeds(self, free_port):
        """After SIGCONT the server processes queued messages; a call with a
        generous timeout completes successfully."""
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        try:
            assert (
                conn.rpc("intr", timeout=TIMEOUT).echo("before freeze")
                == "before freeze"
            )

            _sigstop(svc)
            result_holder: list = []
            error_holder: list = []

            def _call():
                try:
                    result_holder.append(conn.rpc("intr", timeout=15).echo("resumed"))
                except Exception as exc:
                    error_holder.append(exc)

            t = threading.Thread(target=_call, daemon=True)
            t.start()
            time.sleep(0.5)  # let the call block
            _sigcont(svc)  # unfreeze — the call is in-flight, client stays open
            t.join(timeout=20)

            assert not error_holder, f"unexpected error: {error_holder}"
            assert result_holder == ["resumed"]
        finally:
            client.stop()
            quiet_kill(svc)


# ── Scenario 3: copy of a service killed before a broadcast ─────────────────────


class TestBroadcastWithDeadCopy:
    def test_broadcast_succeeds_after_one_copy_dies(self, free_port):
        """broadcast() returns results from alive copies when one is killed before
        the call and the router has had time to detect the disconnection."""
        rproc = _start_router(free_port)
        service_procs = _start_copies(free_port, N_COPIES)

        client, conn = _connect(free_port)
        # Verify all copies respond first.
        full = conn.broadcast("intr", timeout=TIMEOUT).echo("all alive")
        assert len(full) == N_COPIES

        # The keys are generated node ids: find the one about to die.
        pids = conn.broadcast("intr", timeout=TIMEOUT).pid()
        (dead,) = [node for node, pid in pids.items() if pid == service_procs[0].pid]

        # Kill one copy and wait for the router to detect the disconnection.
        _sigkill(service_procs[0], wait=1.5)

        partial = conn.broadcast("intr", timeout=TIMEOUT).echo("one dead")
        try:
            # At most N-1 copies should respond; at least 1.
            assert 1 <= len(partial) <= N_COPIES
            # The dead copy must NOT appear.
            assert dead not in partial
        finally:
            client.stop()
            for p in service_procs[1:]:
                quiet_kill(p)
            quiet_kill(rproc)

    def test_broadcast_nowait_does_not_hang_with_dead_copy(self, free_port):
        """broadcast_nowait() must return immediately regardless of dead copies."""
        rproc = _start_router(free_port)
        service_procs = _start_copies(free_port, 3)

        client, conn = _connect(free_port)
        _sigkill(service_procs[0], wait=0.5)

        t0 = time.monotonic()
        conn.broadcast_nowait("intr").echo("fire and forget")
        elapsed = time.monotonic() - t0

        try:
            assert (
                elapsed < 2.0
            ), f"broadcast_nowait took {elapsed:.2f}s — should be instant"
        finally:
            client.stop()
            for p in service_procs[1:]:
                quiet_kill(p)
            quiet_kill(rproc)


# ── Scenario 6: big message + interruption ────────────────────────────────────


class TestBigMessageInterruption:
    def test_frozen_server_rejects_big_message(self, free_port):
        """Sending an 8 MiB payload to a frozen (SIGSTOP'd) server fills the
        kernel TCP send buffer and raises TransmissionFailure or TimeoutError.

        The native write may either time out (kernel buffer never drains
        because the server process is SIGSTOP'd) or fail with a write error
        once TCP gives up — both are acceptable outcomes.
        """
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        try:
            assert conn.rpc("intr", timeout=TIMEOUT).echo(b"tiny") == b"tiny"
            _sigstop(svc)
            with pytest.raises((TransmissionFailure, TimeoutError)):
                conn.rpc("intr", timeout=3).echo(bytes(BIG_MSG_SIZE))
        finally:
            client.stop()
            _sigkill(svc)  # SIGKILL on stopped process; avoids poller race

    def test_big_message_succeeds_after_service_restart(self, free_port):
        """After the service is restarted, a fresh client can send an 8 MiB
        echo round-trip successfully."""
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        payload = bytes(BIG_MSG_SIZE)
        assert conn.rpc("intr", timeout=TIMEOUT).echo(payload) == payload
        client.stop()

        _sigkill(svc, wait=0.5)
        svc2 = _start_service(free_port)
        client2, conn2 = _connect(free_port)
        try:
            result = conn2.rpc("intr", timeout=60).echo(payload)
            assert result == payload
        finally:
            client2.stop()
            quiet_kill(svc2)

    def test_big_message_concurrent_interruption(self, free_port):
        """A second thread kills the service while the first is sending 8 MiB.
        The sending thread must receive an error (not block forever)."""
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        payload = bytes(BIG_MSG_SIZE)

        error_holder: list = []
        result_holder: list = []

        def _sender():
            try:
                result_holder.append(conn.rpc("intr", timeout=10).echo(payload))
            except Exception as exc:
                error_holder.append(exc)

        sender = threading.Thread(target=_sender, daemon=True)
        sender.start()
        time.sleep(0.1)  # let the send start
        _sigkill(svc, wait=0.0)  # kill server immediately

        sender.join(timeout=15)

        try:
            # Either an error was raised (expected) or the transfer completed before
            # the kill — both are acceptable; the important invariant is no hang.
            assert (
                not sender.is_alive()
            ), "sender thread is still blocked — likely a hang"
            # If we got a result it means the message was fully transferred before kill.
            # If we got an error it must be a disconnect/timeout variant.
            if error_holder:
                assert isinstance(
                    error_holder[0],
                    (TransmissionFailure, ValueError, TimeoutError, OSError),
                )
        finally:
            client.stop()


# ── Scenario 6: Disconnected raised immediately despite huge timeout ──────────

# Maximum wall-clock seconds the client should take to raise after a disconnect.
# Must be much smaller than the BIG_TIMEOUT used in the calls below.
_MAX_DISCONNECT_LATENCY = 5.0
BIG_TIMEOUT = 300


class TestDisconnectedWithBigTimeout:
    """Verify that a lost connection surfaces as Disconnected immediately —
    not after the (intentionally huge) RPC timeout expires."""

    def test_disconnect_before_call_raises_immediately(self, free_port):
        """Kill the service, then call rpc(timeout=300).
        Disconnected (or TransmissionFailure on a dead socket) must be raised
        within a few seconds, not after the 300 s timeout."""
        svc = _start_service(free_port)
        client, conn = _connect(free_port)
        try:
            assert conn.rpc("intr", timeout=TIMEOUT).echo("warm") == "warm"
            _sigkill(svc, wait=0.5)  # disconnect propagates before next call

            t0 = time.monotonic()
            with pytest.raises((Disconnected, TransmissionFailure)):
                conn.rpc("intr", timeout=BIG_TIMEOUT).echo("after disconnect")
            elapsed = time.monotonic() - t0

            assert elapsed < _MAX_DISCONNECT_LATENCY, (
                f"raised after {elapsed:.1f}s — expected <{_MAX_DISCONNECT_LATENCY}s, "
                f"not after the full {BIG_TIMEOUT}s timeout"
            )
        finally:
            client.stop()
            quiet_kill(svc)

    def test_disconnect_during_call_raises_immediately(self, free_port):
        """Kill the service while rpc(timeout=300) is blocked waiting for a
        slow method.  Disconnected must propagate within a few seconds."""
        svc = _start_service(free_port, _intr_slow_service)
        client, conn = _connect(free_port)

        error_holder: list = []
        elapsed_holder: list = []

        def _call():
            t0 = time.monotonic()
            try:
                conn.rpc("intr", timeout=BIG_TIMEOUT).slow_echo("payload")
            except Exception as exc:
                error_holder.append(exc)
            elapsed_holder.append(time.monotonic() - t0)

        t = threading.Thread(target=_call, daemon=True)
        t.start()
        time.sleep(0.3)  # let the request reach the service
        _sigkill(svc, wait=0.0)  # disconnect while call is in-flight

        t.join(timeout=10)

        try:
            assert not t.is_alive(), "caller thread is still blocked — likely a hang"
            assert error_holder, "no exception raised — expected Disconnected"
            assert isinstance(
                error_holder[0], (Disconnected, TransmissionFailure, RemoteCallError)
            ), f"unexpected exception type: {type(error_holder[0])}"
            assert (
                elapsed_holder[0] < _MAX_DISCONNECT_LATENCY
            ), f"raised after {elapsed_holder[0]:.1f}s — expected <{_MAX_DISCONNECT_LATENCY}s"
        finally:
            client.stop()
            quiet_kill(svc)
