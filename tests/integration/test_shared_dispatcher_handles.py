"""
Services and Clients of one process share a poller but not a handle space.

The native layer numbers servers 0, 1, 2, ... and clients 1, 2, 3, ..., so a
Service and a Client can hold the same ``conn_num``.  The shared dispatcher
used to key its state by that number alone: a Client that connected took over
the Service's entry, and when it stopped it removed it.  Requests to that
Service were then accepted and never answered.

Handles depend on everything the process did before, so each scenario runs in
a fresh interpreter.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

from tests.conftest import active_runtime

_PRELUDE = textwrap.dedent("""
    import asyncio, socket, sys
    from daffi import Client, Service, TCPTransport, callback

    runtime, workers = sys.argv[1], int(sys.argv[2])

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def service(name):
        port = free_port()
        svc = Service(
            app_name=name,
            transport=TCPTransport("127.0.0.1", port),
            workers=workers,
            runtime=runtime,
        )
        svc.start()
        return svc, port

    def client(name, port):
        c = Client(
            app_name=name,
            transport=TCPTransport("127.0.0.1", port),
            runtime=runtime,
        )
        return c, c.connect()

    @callback
    def inc(x):
        return x + 1
    """)


def _run_fresh(script: str, workers: int = 1) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _PRELUDE + textwrap.dedent(script),
            active_runtime(),
            str(workers),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1:] == ["OK"], result.stdout


@pytest.mark.parametrize("workers", [1, 2])
def test_client_does_not_take_over_a_service_with_the_same_handle(workers):
    _run_fresh(
        """
        first, _ = service("first")
        second, port = service("second")
        c, conn = client("caller", port)
        # Without this the scenario no longer covers the collision.
        assert c._conn_num == second._conn_num
        assert conn.rpc(timeout=5).inc(1) == 2
        c.stop(); second.stop(); first.stop()
        print("OK")
        """,
        workers,
    )


@pytest.mark.parametrize("workers", [1, 2])
def test_stopping_a_client_does_not_detach_a_service(workers):
    _run_fresh(
        """
        first, first_port = service("first")
        second, second_port = service("second")
        early, _ = client("early", first_port)
        assert early._conn_num == second._conn_num
        early.stop()
        c, conn = client("caller", second_port)
        assert c._conn_num != second._conn_num
        assert conn.rpc(timeout=5).inc(1) == 2
        c.stop(); second.stop(); first.stop()
        print("OK")
        """,
        workers,
    )


def test_stopping_a_service_does_not_detach_a_client():
    """The Client must still learn that its server went away."""
    _run_fresh("""
        import time

        first, first_port = service("first")
        second, _ = service("second")
        c, conn = client("caller", first_port)
        assert c._conn_num == second._conn_num
        second.stop()
        assert conn.rpc(timeout=5).inc(1) == 2
        first.stop()
        deadline = time.monotonic() + 10
        while not c._disconnected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert c._disconnected
        c.stop()
        print("OK")
        """)


@pytest.mark.parametrize("workers", [1, 2])
def test_callback_can_call_another_service_of_the_process(workers):
    """A gateway: the callback opens a client of its own and waits on it."""
    _run_fresh(
        """
        backend, backend_port = service("backend")

        @callback
        def forward(x):
            inner, conn = client("inner", backend_port)
            try:
                return conn.rpc(timeout=5).inc(x)
            finally:
                inner.stop()

        gateway, port = service("gateway")
        c, conn = client("caller", port)
        assert c._conn_num == gateway._conn_num
        for i in range(5):
            assert conn.rpc(timeout=10).forward(i) == i + 1
        c.stop(); gateway.stop(); backend.stop()
        print("OK")
        """,
        workers,
    )


def test_async_nodes_with_the_same_handle_are_independent():
    """Each async node has a dispatcher of its own."""
    _run_fresh("""
        from daffi.aio import AsyncClient, AsyncService

        def node(cls, name, port):
            return cls(
                app_name=name,
                transport=TCPTransport("127.0.0.1", port),
                runtime=runtime,
            )

        async def main():
            ports = free_port(), free_port()
            first = node(AsyncService, "first", ports[0])
            second = node(AsyncService, "second", ports[1])
            await first.start()
            await second.start()
            early = node(AsyncClient, "early", ports[0])
            await early.connect()
            assert early._conn_num == second._conn_num
            c = node(AsyncClient, "caller", ports[1])
            conn = await c.connect()
            assert await conn.rpc(timeout=5).inc(1) == 2
            await early.stop()
            assert await conn.rpc(timeout=5).inc(2) == 3
            await c.stop()
            await second.stop()
            await first.stop()

        asyncio.run(main())
        print("OK")
        """)
