"""
The native runtime is fixed per process by the ``runtime`` argument of the
first node that starts or connects, so these tests run their scenario in a fresh
interpreter.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

# A Service started in the parent brings the event loops up; a child forked
# afterwards must start its own instead of using the parent's (which do not
# exist in the child). The child keeps the runtime the parent already locked.
_FORK_AFTER_LOOPS_STARTED = textwrap.dedent("""
    import multiprocessing as mp, socket, sys, time
    from daffi import Client, Service, dfcore, TCPTransport

    dfcore.setRuntime("evented")
    assert dfcore.getRuntime() == "evented", dfcore.getRuntime()

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def where():
        return "served"

    def child(port):
        svc = Service("forked-service", callbacks=[where])
        svc.start(TCPTransport("127.0.0.1", port), runtime="evented")
        svc.join()

    parent_port, child_port = free_port(), free_port()
    parent_svc = Service("parent-service", callbacks=[where])
    parent_svc.start(TCPTransport("127.0.0.1", parent_port), runtime="evented")

    proc = mp.get_context("fork").Process(target=child, args=(child_port,), daemon=True)
    proc.start()
    try:
        for name, port in (("parent-service", parent_port), ("forked-service", child_port)):
            client = Client()
            deadline = time.monotonic() + 15
            while True:
                try:
                    conn = client.connect(
                        TCPTransport("127.0.0.1", port), runtime="evented"
                    )
                    break
                except Exception:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)
            conn.wait_for_services(name, timeout=10)
            assert conn.rpc(name, timeout=10).where() == "served"
            client.stop()
    finally:
        proc.terminate()
        proc.join(5)
        parent_svc.stop()
    print("OK")
    """)


_PRELUDE = textwrap.dedent("""
    import socket
    from daffi import Client, Runtime, Service, TCPTransport, dfcore

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        address = TCPTransport("127.0.0.1", s.getsockname()[1])
    svc, client = Service("svc"), Client()
    """)


def _run_fresh(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _PRELUDE + textwrap.dedent(script)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_first_start_locks_evented():
    result = _run_fresh("""
        svc.start(address, runtime=Runtime.EVENTED)
        client.connect(address, runtime="evented")
        assert svc._daffi_node.runtime is Runtime.EVENTED
        assert client.runtime is Runtime.EVENTED
        assert dfcore.getRuntime() == "evented"
        client.stop(); svc.stop()
        print("OK")
        """)
    assert result.returncode == 0 and "OK" in result.stdout, (
        result.stdout + result.stderr
    )


def test_omitted_runtime_is_threads():
    result = _run_fresh("""
        svc.start(address)
        assert svc._daffi_node.runtime is Runtime.THREADS
        assert dfcore.getRuntime() == "threads"
        svc.stop()
        print("OK")
        """)
    assert result.returncode == 0 and "OK" in result.stdout, (
        result.stdout + result.stderr
    )


def test_runtime_must_match_earlier_node():
    conflict = _run_fresh("""
        svc.start(address, runtime="threads")
        client.connect(address, runtime="evented")
        """)
    assert conflict.returncode != 0 and "already" in (conflict.stderr + conflict.stdout)


@pytest.mark.runtimes_self_managed  # locks evented itself, in a fresh interpreter
@pytest.mark.skipif(sys.platform == "win32", reason="fork is POSIX-only")
def test_evented_child_forked_after_loops_started():
    result = subprocess.run(
        [sys.executable, "-c", _FORK_AFTER_LOOPS_STARTED],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0 and "OK" in result.stdout, (
        result.stdout + result.stderr
    )
