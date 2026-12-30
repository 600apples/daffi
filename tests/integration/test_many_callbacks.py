"""
Integration tests for services that offer many functions.

A single Service registers 10 named callbacks (cb_0 … cb_9); each one
returns its own index.  Tests exercise:

  • Sequential calls to all callbacks
  • Concurrent calls from multiple threads hitting the same connection
  • Argument passing (echo + arithmetic)
  • Mixed concurrent calls interleaved across all callback names
"""

from __future__ import annotations
from tests.conftest import active_runtime

import multiprocessing as mp
import threading
import time

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
)

N_CALLBACKS = 10  # must match the number defined in _proc_service_many


# ── subprocess: service with many named callbacks ──────────────────────────────


def _proc_service_many(runtime: str, port: int) -> None:
    """Start a Service that exposes cb_0 … cb_9, each returning its index."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    # Define each callback with a unique __name__ so the service offers it
    # under the right name.  Using a factory avoids the late-binding closure trap.
    def _make_cb(idx: int):
        def fn():
            return idx

        fn.__name__ = f"cb_{idx}"
        fn.__qualname__ = f"cb_{idx}"
        return fn

    svc = Service("many", callbacks=[_make_cb(i) for i in range(N_CALLBACKS)])
    svc.start(TCPTransport(HOST, port), runtime=runtime)
    svc.join()


# ── subprocess: service with argument-taking callbacks ─────────────────────────


def _proc_service_args(runtime: str, port: int) -> None:
    """Service with callbacks that take and transform arguments."""
    silence_subprocess(runtime)
    from daffi import Service, TCPTransport

    svc = Service("args")

    @svc.callback
    def echo(payload):
        return payload

    @svc.callback
    def multiply(a: int, b: int) -> int:
        return a * b

    @svc.callback
    def concat(s1: str, s2: str) -> str:
        return s1 + s2

    @svc.callback
    def sum_list(items: list) -> int:
        return sum(items)

    svc.start(TCPTransport(HOST, port), workers=8, runtime=runtime)
    svc.join()


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def many_cb_service(free_port):
    proc = mp.Process(
        target=_proc_service_many,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, "many")
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def args_cb_service(free_port):
    proc = mp.Process(
        target=_proc_service_args,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, "args")
    yield free_port
    quiet_kill(proc)


# ── tests: named callbacks ─────────────────────────────────────────────────────


class TestManyNamedCallbacks:
    """Sequential and concurrent invocations of cb_0 … cb_N-1."""

    def _connect(self, port: int):
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(TCPTransport(HOST, port), runtime=active_runtime())
        return client, conn

    def test_each_callback_sequential(self, many_cb_service):
        """Call every callback once, verify each returns its own index."""
        client, conn = self._connect(many_cb_service)
        proxy = conn.rpc("many", timeout=TIMEOUT)
        try:
            for i in range(N_CALLBACKS):
                result = getattr(proxy, f"cb_{i}")()
                assert result == i, f"cb_{i} returned {result!r}, expected {i}"
        finally:
            client.stop()

    def test_each_callback_repeated(self, many_cb_service):
        """Call each callback multiple times; results must be stable."""
        client, conn = self._connect(many_cb_service)
        proxy = conn.rpc("many", timeout=TIMEOUT)
        try:
            for _ in range(5):
                for i in range(N_CALLBACKS):
                    assert getattr(proxy, f"cb_{i}")() == i
        finally:
            client.stop()

    def test_concurrent_calls_same_connection(self, many_cb_service):
        """N threads share one connection, each fires one callback per thread."""
        client, conn = self._connect(many_cb_service)
        proxy = conn.rpc("many", timeout=TIMEOUT)
        errors: list[Exception] = []
        lock = threading.Lock()

        def _call(idx: int) -> None:
            try:
                result = getattr(proxy, f"cb_{idx % N_CALLBACKS}")()
                assert result == idx % N_CALLBACKS
            except Exception as exc:
                with lock:
                    errors.append(exc)

        n_threads = 30
        threads = [threading.Thread(target=_call, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=TIMEOUT)

        client.stop()
        assert not errors, f"{len(errors)} thread(s) failed: {errors[:3]}"

    def test_concurrent_calls_separate_clients(self, many_cb_service):
        """Multiple independent clients concurrently call different callbacks."""
        results: list = [None] * N_CALLBACKS
        errors: list[Exception] = []
        lock = threading.Lock()

        def _task(runtime: str, idx: int) -> None:
            from daffi import Client, TCPTransport

            client = Client()
            conn = client.connect(TCPTransport(HOST, many_cb_service), runtime=runtime)
            try:
                result = getattr(conn.rpc("many", timeout=TIMEOUT), f"cb_{idx}")()
                with lock:
                    results[idx] = result
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                client.stop()

        threads = [
            threading.Thread(
                target=_task,
                args=(
                    active_runtime(),
                    i,
                ),
            )
            for i in range(N_CALLBACKS)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=TIMEOUT)

        assert not errors, f"Errors: {errors}"
        assert results == list(range(N_CALLBACKS))

    def test_interleaved_concurrent_calls(self, many_cb_service):
        """Each of N threads fires all N callbacks; total N² calls."""
        errors: list[Exception] = []
        lock = threading.Lock()

        def _task(runtime: str, thread_id: int) -> None:
            from daffi import Client, TCPTransport

            client = Client()
            conn = client.connect(TCPTransport(HOST, many_cb_service), runtime=runtime)
            proxy = conn.rpc("many", timeout=TIMEOUT)
            try:
                for i in range(N_CALLBACKS):
                    result = getattr(proxy, f"cb_{i}")()
                    if result != i:
                        with lock:
                            errors.append(AssertionError(f"cb_{i} → {result!r}"))
            finally:
                client.stop()

        n_threads = 8
        threads = [
            threading.Thread(
                target=_task,
                args=(
                    active_runtime(),
                    j,
                ),
            )
            for j in range(n_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=TIMEOUT)

        assert not errors, f"{len(errors)} failures: {errors[:3]}"


# ── tests: argument-taking callbacks ──────────────────────────────────────────


class TestCallbacksWithArguments:
    """Callbacks that take arguments and perform simple transformations."""

    def _proxy(self, port: int):
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(TCPTransport(HOST, port), runtime=active_runtime())
        return client, conn.rpc("args", timeout=TIMEOUT)

    def test_multiply(self, args_cb_service):
        client, proxy = self._proxy(args_cb_service)
        assert proxy.multiply(6, 7) == 42
        assert proxy.multiply(0, 999) == 0
        assert proxy.multiply(-3, 4) == -12
        client.stop()

    def test_concat(self, args_cb_service):
        client, proxy = self._proxy(args_cb_service)
        assert proxy.concat("hello ", "world") == "hello world"
        assert proxy.concat("", "x") == "x"
        client.stop()

    def test_sum_list(self, args_cb_service):
        client, proxy = self._proxy(args_cb_service)
        assert proxy.sum_list([1, 2, 3, 4, 5]) == 15
        assert proxy.sum_list([]) == 0
        assert proxy.sum_list(list(range(100))) == 4950
        client.stop()

    def test_echo_various_types(self, args_cb_service):
        client, proxy = self._proxy(args_cb_service)
        for payload in [42, 3.14, "text", [1, 2], {"k": "v"}, None]:
            assert proxy.echo(payload) == payload
        client.stop()

    def test_concurrent_mixed_callbacks(self, args_cb_service):
        """Threads concurrently call different argument-taking callbacks."""
        errors: list[Exception] = []
        lock = threading.Lock()

        def _task(runtime: str, tid: int) -> None:
            from daffi import Client, TCPTransport

            client = Client()
            conn = client.connect(TCPTransport(HOST, args_cb_service), runtime=runtime)
            proxy = conn.rpc("args", timeout=TIMEOUT)
            try:
                assert proxy.multiply(tid, 2) == tid * 2
                assert proxy.concat(str(tid), "!") == f"{tid}!"
                assert proxy.sum_list(list(range(tid + 1))) == tid * (tid + 1) // 2
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                client.stop()

        threads = [
            threading.Thread(
                target=_task,
                args=(
                    active_runtime(),
                    i,
                ),
            )
            for i in range(20)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=TIMEOUT)

        assert not errors, f"Errors: {errors}"
