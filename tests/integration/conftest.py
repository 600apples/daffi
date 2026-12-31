"""
Shared helpers and fixtures for daffi integration tests.

The fixtures start a service named ``SERVICE`` that offers ``echo`` and ``add``,
stand alone or on a router.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import logging
import multiprocessing as mp
import os
import socket
import time

import pytest

# Use "spawn" so each subprocess starts from a clean, freshly-loaded Python
# interpreter.  This avoids two classes of macOS-specific bugs:
#
#   * The native ``daffi.dfcore`` extension (and its Zig-allocated mutexes,
#     libcrypto contexts, background threads, etc.) gets imported in the
#     pytest parent as soon as any test creates a Client / Service / Router.
#     A forked child inherits that half-initialised native state and
#     segfaults on first use.  With ``spawn`` the child loads dfcore fresh.
#
#   * Objective-C runtime fork-safety.  Anything that pulls in CoreFoundation
#     in the parent (most stdlib HTTP, DNS, logging on macOS) aborts the
#     child on first ObjC call unless OBJC_DISABLE_INITIALIZE_FORK_SAFETY is
#     set.  ``spawn`` sidesteps this entirely.
#
# All mp.Process targets in the integration suite are module-level functions
# (picklable) so spawn works on every platform we target — macOS, Linux, and
# Python 3.14+ which is moving away from fork as the default.
mp.set_start_method("spawn", force=True)

# ── constants available to all test modules ────────────────────────────────────

HOST = "127.0.0.1"
TIMEOUT = 30  # per-call RPC timeout in seconds

# What the service of the fixtures below is called: ``conn.rpc(SERVICE).echo(1)``.
SERVICE = "integ"


# ── low-level helpers (importable by test modules) ─────────────────────────────


def wait_for_port(port: int, timeout: float = 15.0) -> None:
    """Block until the TCP port on HOST is accepting connections."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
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


def silence_subprocess(runtime: str) -> None:
    """Redirect stdout/stderr to /dev/null and disable Python logging.

    Called at the very start of every subprocess target so that Zig native
    prints and daffi logs don't pollute pytest output.
    """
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
    """Terminate *proc* while suppressing any fd-level output it produces."""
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


# ── common subprocess entry points ─────────────────────────────────────────────


def _echo_service(service_name: str):
    from daffi import Service

    service = Service(service_name)

    @service.callback
    def echo(payload):
        return payload

    @service.callback
    def add(a: int, b: int) -> int:
        return a + b

    return service


def proc_service(
    runtime: str, port: int, service_name: str = SERVICE, workers: int = 4
) -> None:
    """Stand-alone service with ``echo`` and ``add``."""
    silence_subprocess(runtime)
    from daffi import TCPTransport

    transport = TCPTransport(HOST, port)
    transport.websocket_allowed_origins = ["http://localhost"]
    service = _echo_service(service_name)
    service.start(transport, workers=workers, runtime=runtime)
    service.join()


def proc_router(runtime: str, port: int) -> None:
    """Router: passes calls on, offers nothing."""
    silence_subprocess(runtime)
    from daffi import Router, TCPTransport

    transport = TCPTransport(HOST, port)
    transport.websocket_allowed_origins = ["http://localhost"]
    router = Router()
    router.start(transport, runtime=runtime)
    router.join()


def proc_routed_service(
    runtime: str, port: int, service_name: str = SERVICE, workers: int = 4
) -> None:
    """Service with ``echo`` and ``add``, connected to the router on *port*."""
    silence_subprocess(runtime)
    from daffi import TCPTransport

    service = _echo_service(service_name)
    service.connect_to_router(
        TCPTransport(HOST, port), workers=workers, runtime=runtime
    )
    service.join()


# ── pytest fixtures ────────────────────────────────────────────────────────────


@pytest.fixture
def free_port() -> int:
    """Return an unused TCP port on HOST."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, 0))
        return s.getsockname()[1]


@pytest.fixture
def direct_service(free_port):
    """Start a Service subprocess; yield its port; terminate on teardown."""
    proc = mp.Process(
        target=proc_service,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_with_service(free_port):
    """Start Router + one Service subprocess; yield the router port."""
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
