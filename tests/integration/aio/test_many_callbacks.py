"""
Async integration tests for services with many functions.

Mirrors tests/integration/test_many_callbacks.py using daffi.aio.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp
from contextlib import asynccontextmanager

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
)

N_CALLBACKS = 10
MANY = "many-cb-aio-svc"
ARGS = "many-args-aio-svc"


def _proc_service_many(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        from daffi import TCPTransport
        from daffi.aio import AsyncService

        def _make_cb(idx: int):
            async def fn():
                return idx

            fn.__name__ = f"cb_{idx}"
            fn.__qualname__ = f"cb_{idx}"
            return fn

        svc = AsyncService(MANY, callbacks=[_make_cb(i) for i in range(N_CALLBACKS)])
        await svc.start(TCPTransport(HOST, port), runtime=runtime)
        await svc.join()

    asyncio.run(_main())


def _proc_service_args(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        from daffi import TCPTransport
        from daffi.aio import AsyncService

        svc = AsyncService(ARGS)

        @svc.callback
        async def echo(payload):
            return payload

        @svc.callback
        async def multiply(a: int, b: int) -> int:
            return a * b

        await svc.start(TCPTransport(HOST, port), runtime=runtime)
        await svc.join()

    asyncio.run(_main())


def _start(target, port: int, service_name: str) -> mp.Process:
    proc = mp.Process(target=target, args=(active_runtime(), port), daemon=True)
    proc.start()
    wait_for_port(port, proc=proc)
    wait_for_services(port, service_name)
    return proc


@pytest.fixture
def many_cb_svc(free_port):
    proc = _start(_proc_service_many, free_port, MANY)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def args_svc(free_port):
    proc = _start(_proc_service_args, free_port, ARGS)
    yield free_port
    quiet_kill(proc)


@asynccontextmanager
async def _proxy(port: int, service_name: str):
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    client = AsyncClient()
    conn = await client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    try:
        yield conn.rpc(service_name, timeout=TIMEOUT)
    finally:
        await client.stop()


@pytest.mark.asyncio
class TestManyCallbacksAsync:

    async def test_all_callbacks_callable(self, many_cb_svc):
        async with _proxy(many_cb_svc, MANY) as proxy:
            for i in range(N_CALLBACKS):
                result = await getattr(proxy, f"cb_{i}")()
                assert result == i, f"cb_{i}() returned {result!r}, expected {i}"

    async def test_concurrent_calls_to_all_callbacks(self, many_cb_svc):
        async with _proxy(many_cb_svc, MANY) as proxy:
            # Sharing one proxy across concurrent coroutines is safe: __getattr__
            # returns an immutable _AsyncBoundRpc per call, never mutating proxy.
            results = await asyncio.gather(
                *[getattr(proxy, f"cb_{i}")() for i in range(N_CALLBACKS)]
            )
            assert list(results) == list(range(N_CALLBACKS))

    async def test_echo_and_multiply(self, args_svc):
        async with _proxy(args_svc, ARGS) as proxy:
            assert await proxy.echo("round-trip") == "round-trip"
            assert await proxy.multiply(6, 7) == 42

    async def test_mixed_concurrent(self, args_svc):
        async with _proxy(args_svc, ARGS) as proxy:
            # One shared proxy, two different function names, gathered concurrently.
            # Safe because __getattr__ returns a new _AsyncBoundRpc each time.
            echo_coros = [proxy.echo(f"msg-{i}") for i in range(10)]
            mul_coros = [proxy.multiply(i, 2) for i in range(10)]
            results = await asyncio.gather(*echo_coros, *mul_coros)
            for i, r in enumerate(results[:10]):
                assert r == f"msg-{i}"
            for i, r in enumerate(results[10:]):
                assert r == i * 2
