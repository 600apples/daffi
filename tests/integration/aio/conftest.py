"""
Shared helpers and fixtures for daffi.aio integration tests.

Mirrors ``tests/integration/conftest.py`` but uses the async interface:
  AsyncRouter / AsyncService / AsyncClient

Key differences from the sync conftest
---------------------------------------
* Subprocess targets call ``asyncio.run(_main())`` so each child has its own
  event loop.
* ``wait_for_services`` and ``wait_for_copies`` use a sync client: they run
  during fixture setup.  ``async_wait_for_services`` is for ``async def`` test
  bodies.
* pytest-asyncio is used for async tests.  ``asyncio_mode = "auto"`` is
  configured in ``pytest.ini`` / ``pyproject.toml``; individual test files
  can also mark classes with ``@pytest.mark.asyncio``.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import logging
import multiprocessing as mp
import os
import socket
import time

import pytest
import pytest_asyncio

mp.set_start_method("spawn", force=True)

HOST = "127.0.0.1"
TIMEOUT = 30

# What the service of the fixtures below is called: ``conn.rpc(SERVICE).echo(1)``.
SERVICE = "integ"


# ── low-level helpers ─────────────────────────────────────────────────────────


def wait_for_port(
    port: int, timeout: float = 15.0, proc: mp.Process | None = None
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.exitcode is not None:
            raise RuntimeError(
                f"Subprocess exited with code {proc.exitcode} before "
                f"{HOST}:{port} opened (check for ImportError / crash in child)"
            )
        try:
            with socket.create_connection((HOST, port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Port {HOST}:{port} did not open within {timeout}s")


def wait_for_services(port: int, *services: str, timeout: float = 15.0) -> None:
    """Block until every named service is offered on *port*, seen by a
    throw-away client."""
    from daffi import Client, TCPTransport

    client = Client()
    conn = client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    try:
        conn.wait_for_services(*services, timeout=timeout)
    finally:
        client.stop()


def wait_for_copies(
    port: int, service_name: str, count: int, *, timeout: float = 15.0
) -> None:
    """Block until *count* nodes on *port* offer *service_name*."""
    from daffi import Client, TCPTransport
    from daffi._bindings import get_available_members, invalidate_members

    client = Client()
    client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    deadline = time.monotonic() + timeout
    try:
        while True:
            invalidate_members(client._conn_num)
            found = sum(
                any(m.rpartition(".")[0] == service_name for m in node["methods"] or ())
                for node in get_available_members(client._conn_num)
            )
            if found >= count:
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"{found} of {count} copies of {service_name!r}")
            time.sleep(0.05)
    finally:
        client.stop()


async def async_wait_for_services(
    port: int, *services: str, timeout: float = 15.0
) -> None:
    """:func:`wait_for_services` inside an async test body."""
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    client = AsyncClient()
    conn = await client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    try:
        await conn.wait_for_services(*services, timeout=timeout)
    finally:
        await client.stop()


def silence_subprocess(runtime: str) -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)
    logging.disable(logging.CRITICAL)

    import tests.conftest as _runtime_state

    _runtime_state.SELECTED_RUNTIME = runtime
    from daffi import dfcore

    dfcore.setRuntime(runtime)


def quiet_kill(proc: mp.Process, timeout: float = 5.0) -> None:
    devnull = os.open(os.devnull, os.O_WRONLY)
    saved = (os.dup(1), os.dup(2))
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)
    try:
        proc.terminate()
    finally:
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        os.close(saved[0])
        os.close(saved[1])
    proc.join(timeout=timeout)


# ── common subprocess entry points ────────────────────────────────────────────


def _echo_service(service_name: str):
    from daffi.aio import AsyncService

    service = AsyncService(service_name)

    @service.callback
    async def echo(payload):
        return payload

    @service.callback
    async def add(a: int, b: int) -> int:
        return a + b

    return service


def proc_service(
    runtime: str, port: int, service_name: str = SERVICE, workers: int = 4
) -> None:
    """Stand-alone async service with ``echo`` and ``add``."""
    silence_subprocess(runtime)

    async def _main():
        from daffi import TCPTransport

        service = _echo_service(service_name)
        await service.start(TCPTransport(HOST, port), workers=workers, runtime=runtime)
        await service.join()

    asyncio.run(_main())


def proc_router(runtime: str, port: int) -> None:
    """Async router: passes calls on, offers nothing."""
    silence_subprocess(runtime)

    async def _main():
        from daffi import TCPTransport
        from daffi.aio import AsyncRouter

        router = AsyncRouter()
        await router.start(TCPTransport(HOST, port), runtime=runtime)
        await router.join()

    asyncio.run(_main())


def proc_routed_service(
    runtime: str, port: int, service_name: str = SERVICE, workers: int = 4
) -> None:
    """Async service with ``echo`` and ``add``, connected to the router on *port*."""
    silence_subprocess(runtime)

    async def _main():
        from daffi import TCPTransport

        service = _echo_service(service_name)
        await service.connect_to_router(
            TCPTransport(HOST, port), workers=workers, runtime=runtime
        )
        await service.join()

    asyncio.run(_main())


# ── pytest fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, 0))
        return s.getsockname()[1]


@pytest.fixture
def direct_service(free_port):
    """Start an AsyncService subprocess; yield its port; terminate on teardown."""
    proc = mp.Process(
        target=proc_service,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port, proc=proc)
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_with_service(free_port):
    """Start AsyncRouter + one AsyncService subprocess; yield the router port."""
    rproc = mp.Process(
        target=proc_router,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    rproc.start()
    wait_for_port(free_port, proc=rproc)

    wproc = mp.Process(
        target=proc_routed_service,
        args=(active_runtime(), free_port),
        daemon=True,
    )
    wproc.start()
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(wproc)
    quiet_kill(rproc)
