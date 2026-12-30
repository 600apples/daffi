"""
End-to-end regression tests for the fourth review round (sync layer).

Each test fails on the behaviour that used to happen:

* a call to two or more peers waited on executor threads, so a callback that
  broadcast to peers of the same process froze the shared poller and nobody
  answered;
* waiting for a peer from a callback slept on the poller, the only thread
  that refreshes the member list, and never returned;
* one peer that left between the member lookup and the send aborted the
  whole ``broadcast()`` instead of being reported for that peer;
* a disconnect while ``Client.join()`` was parked stopped the client, so
  ``join()`` could not reconnect as documented;
* ``connect()`` failing after the native connection was made (out of file
  descriptors) left it open and the client "already connected".
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import active_runtime

from .conftest import HOST

ROOT = Path(__file__).resolve().parents[2]


def _run_script(source: str, timeout: float = 60) -> tuple[int, str]:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    proc = subprocess.Popen(
        [sys.executable, "-c", source],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        pytest.fail(f"script did not exit within {timeout}s\n{out}\n{err}")
    return proc.returncode, out + err


def _mesh_script(port: int, body: str) -> str:
    """A Router, a service ``relay`` that makes calls, two copies of a service
    ``leaf``, and a client ``conn``, all in one process; *body* calls from
    ``conn``."""
    rt = active_runtime()
    return f"""
import threading, time
from daffi import Client, Router, SerdeFormat, Service, TCPTransport, dfcore
dfcore.setRuntime({rt!r})
transport = TCPTransport("127.0.0.1", {port})
nodes = []

def connect_client():
    client = Client()
    nodes.append(client)
    return client.connect(transport, runtime={rt!r})

def connect_service(service, serdes):
    # Services with the same settings would share one connection: different
    # serdes make each of them a peer of its own.
    service.connect_to_router(transport, serdes=serdes, runtime={rt!r})
    nodes.append(service)

def leaf():
    return "leaf"

def fan():
    return sorted(relay_conn.broadcast("leaf", timeout=10).leaf().values())

def await_service(name):
    relay_conn.wait_for_services(name, timeout=10)
    return "seen"

router = Router()
router.start(transport, runtime={rt!r})
relay_conn = connect_client()
connect_service(Service("relay", callbacks=[fan, await_service]), SerdeFormat.ALL)
connect_service(Service("leaf", callbacks=[leaf]), SerdeFormat.SAFE)
connect_service(Service("leaf", callbacks=[leaf]), [SerdeFormat.MSGPACK])
conn = connect_client()
conn.wait_for_services("relay", "leaf", timeout=10)
{body}
for node in nodes:
    node.stop()
router.stop()
"""


class TestCallbacksThatWait:
    def test_broadcast_from_a_callback_to_peers_of_the_same_process(self, free_port):
        code, output = _run_script(
            _mesh_script(
                free_port,
                """
started = time.monotonic()
result = conn.rpc("relay", timeout=30).fan()
print("took", round(time.monotonic() - started, 2), flush=True)
print("result", result, flush=True)
""",
            )
        )
        assert code == 0, output
        assert "result ['leaf', 'leaf']" in output, output
        assert float(output.split("took ")[1].split()[0]) < 5, output

    def test_wait_for_services_from_a_callback(self, free_port):
        code, output = _run_script(
            _mesh_script(
                free_port,
                """
answer = []
caller = threading.Thread(
    target=lambda: answer.append(conn.rpc("relay", timeout=30).await_service("late"))
)
caller.start()
time.sleep(0.5)
connect_service(
    Service("late", callbacks=[leaf]), [SerdeFormat.MSGPACK, SerdeFormat.JSON]
)
caller.join(30)
print("answer", answer, flush=True)
""",
            )
        )
        assert code == 0, output
        assert "answer ['seen']" in output, output


def test_broadcast_reports_a_missing_peer_and_still_calls_the_others(free_port):
    code, output = _run_script(
        _mesh_script(
            free_port,
            """
from daffi import _rpc_proxy
lookup = _rpc_proxy.nodes_offering

def with_one_that_has_left(*args):
    first, second = lookup(*args)
    return [first, "gone", second]

_rpc_proxy.nodes_offering = with_one_that_has_left
result = conn.broadcast("leaf", timeout=10).leaf()
gone = result.pop("gone")
print("others", sorted(result.values()), flush=True)
print("gone", type(gone).__name__, "ReceiverNotFound" in str(gone), flush=True)
""",
        )
    )
    assert code == 0, output
    assert "others ['leaf', 'leaf']" in output, output
    assert "gone TransmissionFailure True" in output, output


def test_join_reconnects_after_a_disconnect(free_port):
    """The router goes away while join() is parked and comes back."""
    from daffi import Client, Router, TCPTransport

    transport = TCPTransport(HOST, free_port)
    router = Router()
    router.start(transport, runtime=active_runtime())
    client = Client()
    client.connect(transport, runtime=active_runtime())
    back = threading.Event()
    real_reconnect = client._try_reconnect

    def reconnect_once_the_router_is_back():
        back.wait(15)
        return real_reconnect()

    client._try_reconnect = reconnect_once_the_router_is_back
    outcome: list = []

    def _join():
        try:
            client.join()
            outcome.append("returned")
        except BaseException as exc:  # noqa: BLE001 — reported below
            outcome.append(exc)

    joiner = threading.Thread(target=_join, daemon=True)
    joiner.start()
    router2 = None
    try:
        deadline = time.monotonic() + 5
        while not client._joining and time.monotonic() < deadline:
            time.sleep(0.01)
        router.stop()
        deadline = time.monotonic() + 10
        while not client._disconnected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client._disconnected, "the client never saw the router go"
        router2 = Router()
        router2.start(transport, runtime=active_runtime())
        back.set()
        joiner.join(20)
        assert outcome == ["returned"], outcome
        assert not client._intentionally_stopped
        assert not client._disconnected and client._conn_num is not None
    finally:
        back.set()
        client.stop()
        if router2 is not None:
            router2.stop()
        router.stop()


def test_connect_failing_part_way_can_be_retried(free_port, monkeypatch):
    from daffi import Client, Router, Service, TCPTransport
    from daffi import _task_dispatcher
    from daffi._task_dispatcher import shared_dispatcher

    transport = TCPTransport(HOST, free_port)
    router = Router()
    router.start(transport, runtime=active_runtime())
    service = Service("steady")

    @service.callback
    def ping():
        return "pong"

    service.connect_to_router(transport, runtime=active_runtime())
    real_wakeup = _task_dispatcher.WakeupFd
    opened: list = []

    class _Tracked(real_wakeup):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def out_of_fds(*, pipe: bool = False):
        if pipe:
            raise OSError(errno.EMFILE, "Too many open files")
        channel = _Tracked(pipe=pipe)
        opened.append(channel)
        return channel

    client = Client()
    try:
        monkeypatch.setattr(_task_dispatcher, "WakeupFd", out_of_fds)
        with pytest.raises(OSError, match="Too many open files"):
            client.connect(transport, runtime=active_runtime())
        monkeypatch.setattr(_task_dispatcher, "WakeupFd", real_wakeup)
        assert client._conn_num is None
        assert opened and all(channel.closed for channel in opened)
        assert client not in shared_dispatcher().connections

        conn = client.connect(transport, runtime=active_runtime())
        assert conn.rpc("steady", timeout=10).ping() == "pong"
    finally:
        client.stop()
        service.stop()
        router.stop()
