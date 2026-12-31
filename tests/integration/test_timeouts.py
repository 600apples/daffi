"""
Integration tests for timeout behaviour across all call styles.

Scenarios
---------
rpc()
  1. Slow callback — service takes longer than the timeout → TimeoutError.
  2. No service running — connect succeeds (router exists) but no service →
     TransmissionFailure (no receivers), not a hang.
  3. timeout=0 (infinite) — slow callback eventually completes; no error.
  4. Multiple sequential rpc() calls after a timeout — connection still works.

broadcast()
  5. All copies of the service slow — broadcast(timeout=N) returns a dict of
     TimeoutError instances.
  6. One copy slow, rest fast — partial result dict:
       fast copies → correct value
       slow copy   → TimeoutError instance (stored in the dict, not re-raised)
  7. broadcast_nowait() with slow copies — returns immediately, no timeout raised.

rpc_nowait()
  8. Fire-and-forget to a slow service — returns immediately regardless of how
     long the callback takes.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import multiprocessing as mp
import time

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_port,
    wait_for_copies,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

SLOW_SECS = 3.0  # how long the "slow" callback sleeps
SHORT_TO = 1  # timeout that will expire before SLOW_SECS
N_COPIES = 3  # copies of the service for broadcast tests (1 slow, rest fast)
SERVICE = "timeouts"  # what every service in this file is called


# ── subprocess entry points ───────────────────────────────────────────────────


def _proc_slow_service(runtime: str, port: int) -> None:
    """Service whose ``slow`` callback sleeps for SLOW_SECS before returning."""
    silence_subprocess(runtime)
    import time as _t
    from daffi import Service, TCPTransport

    svc = Service(SERVICE)

    @svc.callback
    def slow(payload):
        _t.sleep(SLOW_SECS)
        return payload

    @svc.callback
    def fast(payload):
        return payload

    svc.start(TCPTransport(HOST, port), workers=4, runtime=runtime)
    svc.join()


def _proc_routed_copy(runtime: str, port: int, delay: float) -> None:
    """One copy of the service on a router; its ``work`` takes *delay* seconds."""
    silence_subprocess(runtime)
    import time as _t
    from daffi import Service, TCPTransport

    svc = Service(SERVICE)

    @svc.callback
    def work(payload):
        _t.sleep(delay)
        return payload

    @svc.callback
    def is_slow() -> bool:
        return delay > 0

    svc.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
    svc.join()


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def slow_service(free_port):
    """Direct Service with a slow callback."""
    proc = mp.Process(
        target=_proc_slow_service,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    time.sleep(0.2)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_no_services(free_port):
    """Router with no services — all rpc() calls fail with TransmissionFailure."""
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
    time.sleep(0.15)
    yield free_port
    quiet_kill(proc)


def _router_with_copies(port: int, delays: list):
    """Router + one copy of the service per entry of *delays*."""
    rproc = mp.Process(target=proc_router, args=(active_runtime(), port), daemon=True)
    rproc.start()
    wait_for_port(port)

    copies = []
    for delay in delays:
        p = mp.Process(
            target=_proc_routed_copy, args=(active_runtime(), port, delay), daemon=True
        )
        p.start()
        copies.append(p)

    # Deterministic wait: poll the router until every copy has registered its
    # callbacks.  Under spawn a fixed sleep is flaky because subprocess startup
    # times depend on system load from the rest of the suite.
    wait_for_copies(port, SERVICE, len(delays))

    yield port

    for p in copies:
        quiet_kill(p)
    quiet_kill(rproc)


@pytest.fixture
def broadcast_mixed(free_port):
    """Router + (N_COPIES-1) fast copies + 1 slow copy of the service."""
    yield from _router_with_copies(free_port, [0] * (N_COPIES - 1) + [SLOW_SECS])


@pytest.fixture
def broadcast_all_slow(free_port):
    """Router + N_COPIES slow copies of the service."""
    yield from _router_with_copies(free_port, [SLOW_SECS] * N_COPIES)


# ── rpc() timeout tests ───────────────────────────────────────────────────────


class TestRpcTimeout:

    def test_slow_callback_raises_timeout_error(self, slow_service):
        """rpc(timeout=SHORT_TO) on a callback that sleeps SLOW_SECS > SHORT_TO."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            with pytest.raises(TimeoutError):
                conn.rpc(SERVICE, timeout=SHORT_TO).slow("hello")
        finally:
            client.stop()

    def test_timeout_measures_wall_clock(self, slow_service):
        """TimeoutError is raised near the requested timeout, not instantly or forever.

        Note: ``misc.timestamp()`` in the native layer truncates to integer seconds,
        so the effective wait can be anywhere in ``(0, SHORT_TO + 1]`` seconds
        depending on when within the second the call is made.  We only assert
        that the call didn't fail instantly (> 0.1 s) and didn't hang forever
        (< SHORT_TO + 2 s).
        """
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError):
                conn.rpc(SERVICE, timeout=SHORT_TO).slow("x")
            elapsed = time.monotonic() - t0
            assert (
                elapsed > 0.1
            ), f"TimeoutError raised suspiciously fast ({elapsed:.3f}s)"
            assert (
                elapsed < SHORT_TO + 2.0
            ), f"TimeoutError raised far too late ({elapsed:.3f}s > {SHORT_TO + 2.0}s)"
        finally:
            client.stop()

    def test_connection_works_after_timeout(self, slow_service):
        """After a TimeoutError the connection is still usable for fast calls."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            with pytest.raises(TimeoutError):
                conn.rpc(SERVICE, timeout=SHORT_TO).slow("discard")

            # fast callback must work immediately after
            result = conn.rpc(SERVICE, timeout=TIMEOUT).fast("ping")
            assert result == "ping"
        finally:
            client.stop()

    def test_multiple_timeouts_do_not_corrupt_store(self, slow_service):
        """Repeated TimeoutErrors from the same connection leave the store clean."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            for _ in range(3):
                with pytest.raises(TimeoutError):
                    conn.rpc(SERVICE, timeout=SHORT_TO).slow("x")

            # store must be clean: fast call still returns correct result
            result = conn.rpc(SERVICE, timeout=TIMEOUT).fast("after-timeouts")
            assert result == "after-timeouts"
        finally:
            client.stop()

    def test_no_receiver_raises_on_call(self, router_no_services):
        """rpc() to a router with no services raises immediately (no hang).

        The native layer raises ``ValueError("ReceiverNotFound")`` before
        ``system_exception_handler`` can rewrap it, so callers see either
        ``ValueError`` or ``TransmissionFailure`` depending on the code path.
        Either way the call must not hang.
        """
        from daffi import Client, TCPTransport
        from daffi.exceptions import TransmissionFailure

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, router_no_services), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            with pytest.raises((ValueError, TransmissionFailure)):
                conn.rpc(SERVICE, timeout=TIMEOUT).echo("nobody home")
            elapsed = time.monotonic() - t0
            assert elapsed < 2.0, f"Call to empty router hung for {elapsed:.3f}s"
        finally:
            client.stop()

    def test_zero_timeout_waits_indefinitely(self, slow_service):
        """timeout=0 means no deadline; a slow callback eventually completes."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            # timeout=0 → infinite; SLOW_SECS=3 so this must succeed
            result = conn.rpc(SERVICE, timeout=0).slow("infinite-wait")
            assert result == "infinite-wait"
        finally:
            client.stop()


# ── broadcast() timeout tests ──────────────────────────────────────────────────────


class TestBroadcastTimeout:

    def test_all_copies_slow_result_dict_contains_timeout_errors(
        self, broadcast_all_slow
    ):
        """broadcast(timeout=N) when every copy is slow:
        - the call itself does NOT raise (exceptions are stored in the dict)
        - every value in the result dict is a TimeoutError instance
        """
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, broadcast_all_slow), runtime=active_runtime()
        )
        try:
            results = conn.broadcast(SERVICE, timeout=SHORT_TO).work("broadcast")

            assert isinstance(
                results, dict
            ), f"broadcast() must return a dict, got {type(results)}"
            assert (
                len(results) == N_COPIES
            ), f"Expected {N_COPIES} entries in result dict, got {len(results)}"
            for name, val in results.items():
                assert isinstance(
                    val, TimeoutError
                ), f"Copy {name!r}: expected TimeoutError, got {val!r}"
        finally:
            client.stop()

    def test_one_slow_copy_partial_result(self, broadcast_mixed):
        """broadcast(timeout=N) when one copy is slow:
        - fast copies' entries in the result dict contain the correct value
        - slow copy's entry contains a TimeoutError instance (not re-raised)
        - the call itself does NOT raise
        """
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, broadcast_mixed), runtime=active_runtime()
        )
        try:
            # The keys are generated node ids: ask which one is the slow copy.
            slow_flags = conn.broadcast(SERVICE, timeout=TIMEOUT).is_slow()
            (slow_name,) = [name for name, slow in slow_flags.items() if slow is True]

            results = conn.broadcast(SERVICE, timeout=SHORT_TO).work("payload")

            assert isinstance(
                results, dict
            ), f"broadcast() must return a dict, got {type(results)}"
            assert slow_name in results, (
                f"Slow copy '{slow_name}' must appear in result dict.\n"
                f"Got keys: {list(results)}"
            )

            # slow copy's slot must hold a TimeoutError, not the value
            slow_val = results[slow_name]
            assert isinstance(
                slow_val, TimeoutError
            ), f"Expected TimeoutError for slow copy, got {slow_val!r}"

            # all other copies must have returned the correct value
            fast_names = [k for k in results if k != slow_name]
            assert (
                len(fast_names) == N_COPIES - 1
            ), f"Expected {N_COPIES - 1} fast copies, got {fast_names}"
            for name in fast_names:
                assert (
                    results[name] == "payload"
                ), f"Fast copy {name!r} returned {results[name]!r}"
        finally:
            client.stop()

    def test_broadcast_nowait_returns_immediately_with_slow_copies(
        self, broadcast_all_slow
    ):
        """broadcast_nowait() must return without waiting regardless of their speed."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, broadcast_all_slow), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            conn.broadcast_nowait(SERVICE).work("fire-and-forget")
            elapsed = time.monotonic() - t0
            assert (
                elapsed < 1.0
            ), f"broadcast_nowait() blocked for {elapsed:.3f}s on slow copies"
        finally:
            client.stop()

    def test_broadcast_partial_result_connection_still_works(self, broadcast_mixed):
        """After a partial-timeout broadcast the connection is still usable."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, broadcast_mixed), runtime=active_runtime()
        )
        try:
            # first call: partial timeout (slow copy times out)
            results = conn.broadcast(SERVICE, timeout=SHORT_TO).work("first")
            assert isinstance(results, dict)
            assert sum(isinstance(v, TimeoutError) for v in results.values()) == 1

            # follow-up calls must succeed; they take turns, so each copy,
            # the slow one included, gets one
            for _ in range(N_COPIES):
                assert conn.rpc(SERVICE, timeout=TIMEOUT).work("second") == "second"
        finally:
            client.stop()


# ── rpc_nowait() timeout tests ────────────────────────────────────────────────


class TestRpcNowaitTimeout:

    def test_rpc_nowait_does_not_block_on_slow_service(self, slow_service):
        """rpc_nowait() to a slow callback returns immediately."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            t0 = time.monotonic()
            conn.rpc_nowait(SERVICE).slow("fire-and-forget")
            elapsed = time.monotonic() - t0
            assert (
                elapsed < 1.0
            ), f"rpc_nowait() blocked for {elapsed:.3f}s on slow service"
        finally:
            client.stop()

    def test_rpc_after_rpc_nowait_to_slow_service(self, slow_service):
        """A blocking rpc(fast) after rpc_nowait(slow) must not be affected."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, slow_service), runtime=active_runtime()
        )
        try:
            conn.rpc_nowait(SERVICE).slow("background")
            result = conn.rpc(SERVICE, timeout=TIMEOUT).fast("foreground")
            assert result == "foreground"
        finally:
            client.stop()
