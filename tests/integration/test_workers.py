"""
Integration tests for the worker threads of a service.

Every service has ``workers`` threads of its own that run its calls.  These
tests verify correctness across two topologies:

  Direct     — Client → Service
  Via Router — Client → Router → Service

Tested aspects
--------------
  1. Basic round-trip correctness  (echo, arithmetic)
  2. Concurrent callers produce correct results
  3. CPU-bound methods return the right answer
  4. Exception propagation — server-side errors reach the caller
  5. Multiple serde formats work correctly

That workers are never shared between services: see ``test_service_workers.py``.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import threading
import multiprocessing as mp

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_copies,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
    proc_router,
)

N_CONCURRENT = 30  # threads firing calls simultaneously
CALLS_PER_THREAD = 10  # sequential calls per thread inside concurrent tests


# ── subprocess entry points ────────────────────────────────────────────────────
# Each target is a module-level function so the ``spawn`` start method can
# pickle it by (module, qualname) and re-import it in the fresh child.


def _calc_service():
    from daffi import Service

    service = Service("calc")

    @service.callback
    def echo(payload):
        return payload

    @service.callback
    def add(a: int, b: int) -> int:
        return a + b

    @service.callback
    def cpu_work(n: int) -> int:
        return sum(i * i for i in range(n))

    @service.callback
    def fail_if_negative(x: int) -> int:
        if x < 0:
            raise ValueError(f"negative: {x}")
        return x

    return service


def _proc_calc(runtime: str, port: int, workers: int = 4) -> None:
    """Stand-alone "calc"."""
    silence_subprocess(runtime)
    from daffi import SerdeFormat, TCPTransport

    service = _calc_service()
    service.start(
        TCPTransport(HOST, port),
        workers=workers,
        serdes=SerdeFormat.ALL,
        runtime=runtime,
    )
    service.join()


def _proc_routed_calc(runtime: str, port: int) -> None:
    """ "calc" on a router."""
    silence_subprocess(runtime)
    from daffi import TCPTransport

    service = _calc_service()
    service.connect_to_router(TCPTransport(HOST, port), workers=4, runtime=runtime)
    service.join()


def _proc_ping(runtime: str, port: int, label: str) -> None:
    """One copy of "pinger" for the broadcast test; answers with *label*."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    service = Service("pinger")

    @service.callback
    def ping():
        return label

    service.connect_to_router(TCPTransport(HOST, port), workers=4, runtime=runtime)
    service.join()


# ── fixtures ───────────────────────────────────────────────────────────────────


@pytest.fixture
def svc_thread(free_port):
    """Service with 4 worker threads."""
    proc = mp.Process(
        target=_proc_calc, args=(active_runtime(), free_port), daemon=True
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, "calc")
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_thread(free_port):
    """Router + one service with 4 worker threads."""
    rproc = mp.Process(
        target=proc_router, args=(active_runtime(), free_port), daemon=True
    )
    rproc.start()
    wait_for_port(free_port)
    sproc = mp.Process(
        target=_proc_routed_calc, args=(active_runtime(), free_port), daemon=True
    )
    sproc.start()
    wait_for_services(free_port, "calc")
    yield free_port
    quiet_kill(sproc)
    quiet_kill(rproc)


# ── shared helper ──────────────────────────────────────────────────────────────


def _connect(port: int):
    """Create a Client, connect, and return (client, conn)."""
    from daffi import Client, TCPTransport

    client = Client()
    return client, client.connect(TCPTransport(HOST, port), runtime=active_runtime())


def _concurrent_calls(proxy, fn_name: str, arg_factory, result_fn):
    """Fire N_CONCURRENT threads all calling *fn_name*; assert *result_fn* per result."""
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(N_CONCURRENT)

    def _task(tid: int) -> None:
        barrier.wait(timeout=30)
        try:
            for k in range(CALLS_PER_THREAD):
                args = arg_factory(tid, k)
                result = getattr(proxy, fn_name)(*args)
                expected = result_fn(tid, k)
                assert (
                    result == expected
                ), f"tid={tid} k={k}: {fn_name}({args}) → {result!r}, expected {expected!r}"
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=_task, args=(i,), daemon=True)
        for i in range(N_CONCURRENT)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=TIMEOUT + 30)
    return errors


# ── Direct: Client → Service ──────────────────────────────────────────────────


class TestDirectThreadWorkers:
    """Client → Service with workers=4."""

    def test_echo(self, svc_thread):
        client, conn = _connect(svc_thread)
        assert conn.rpc("calc", timeout=TIMEOUT).echo({"key": 42}) == {"key": 42}
        client.stop()

    def test_add(self, svc_thread):
        client, conn = _connect(svc_thread)
        assert conn.rpc("calc", timeout=TIMEOUT).add(7, 8) == 15
        client.stop()

    def test_cpu_work(self, svc_thread):
        client, conn = _connect(svc_thread)
        n = 2_000
        assert conn.rpc("calc", timeout=TIMEOUT).cpu_work(n) == sum(
            i * i for i in range(n)
        )
        client.stop()

    def test_exception_propagation(self, svc_thread):
        client, conn = _connect(svc_thread)
        with pytest.raises(Exception, match="negative"):
            conn.rpc("calc", timeout=TIMEOUT).fail_if_negative(-1)
        client.stop()

    def test_concurrent_echo(self, svc_thread):
        client, conn = _connect(svc_thread)
        proxy = conn.rpc("calc", timeout=TIMEOUT)
        errors = _concurrent_calls(
            proxy,
            fn_name="echo",
            arg_factory=lambda tid, k: ([tid, k],),
            result_fn=lambda tid, k: [tid, k],
        )
        client.stop()
        assert not errors, f"{len(errors)} failures: {errors[:3]}"

    def test_concurrent_add(self, svc_thread):
        client, conn = _connect(svc_thread)
        proxy = conn.rpc("calc", timeout=TIMEOUT)
        errors = _concurrent_calls(
            proxy,
            fn_name="add",
            arg_factory=lambda tid, k: (tid, k),
            result_fn=lambda tid, k: tid + k,
        )
        client.stop()
        assert not errors, f"{len(errors)} failures: {errors[:3]}"

    @pytest.mark.parametrize("serde_name", ["PICKLE", "JSON", "OPAQUE"])
    def test_serde_formats(self, svc_thread, serde_name):
        import json
        from daffi._serialization import SerdeFormat

        serde = getattr(SerdeFormat, serde_name, None)
        if serde is None:
            pytest.skip(f"{serde_name} not available")
        payload = {"hello": "world", "n": 42}
        wire = json.dumps(payload) if serde_name == "OPAQUE" else payload
        client, conn = _connect(svc_thread)
        assert conn.rpc("calc", timeout=TIMEOUT, serde=serde).echo(wire) == wire
        client.stop()

    def test_one_worker_baseline(self, free_port):
        """workers=1 still processes requests correctly."""
        proc = mp.Process(
            target=_proc_calc, args=(active_runtime(), free_port, 1), daemon=True
        )
        proc.start()
        wait_for_port(free_port)
        wait_for_services(free_port, "calc")
        try:
            client, conn = _connect(free_port)
            assert conn.rpc("calc", timeout=TIMEOUT).add(1, 2) == 3
            client.stop()
        finally:
            quiet_kill(proc)


# ── Router topology ───────────────────────────────────────────────────────────


class TestRouterThreadWorkers:
    """Client → Router → Service with workers=4."""

    def test_echo(self, router_thread):
        client, conn = _connect(router_thread)
        assert conn.rpc("calc", timeout=TIMEOUT).echo("hello") == "hello"
        client.stop()

    def test_add(self, router_thread):
        client, conn = _connect(router_thread)
        assert conn.rpc("calc", timeout=TIMEOUT).add(100, 200) == 300
        client.stop()

    def test_cpu_work(self, router_thread):
        client, conn = _connect(router_thread)
        n = 1_000
        assert conn.rpc("calc", timeout=TIMEOUT).cpu_work(n) == sum(
            i * i for i in range(n)
        )
        client.stop()

    def test_exception_propagation(self, router_thread):
        client, conn = _connect(router_thread)
        with pytest.raises(Exception, match="negative"):
            conn.rpc("calc", timeout=TIMEOUT).fail_if_negative(-99)
        client.stop()

    def test_concurrent_calls(self, router_thread):
        client, conn = _connect(router_thread)
        proxy = conn.rpc("calc", timeout=TIMEOUT)
        errors = _concurrent_calls(
            proxy,
            fn_name="add",
            arg_factory=lambda tid, k: (tid, k),
            result_fn=lambda tid, k: tid + k,
        )
        client.stop()
        assert not errors, f"{len(errors)} failures: {errors[:3]}"

    def test_broadcast_reaches_every_copy(self, free_port):
        """broadcast() reaches several processes that run the same service."""
        labels = {f"copy-{i}" for i in range(3)}

        rproc = mp.Process(
            target=proc_router, args=(active_runtime(), free_port), daemon=True
        )
        rproc.start()
        wait_for_port(free_port)
        copies = [
            mp.Process(
                target=_proc_ping,
                args=(active_runtime(), free_port, label),
                daemon=True,
            )
            for label in labels
        ]
        for p in copies:
            p.start()
        wait_for_copies(free_port, "pinger", len(labels))

        try:
            client, conn = _connect(free_port)
            results = conn.broadcast("pinger", timeout=TIMEOUT).ping()
            assert len(results) == len(labels)
            assert set(results.values()) == labels
            client.stop()
        finally:
            for p in copies:
                quiet_kill(p)
            quiet_kill(rproc)
