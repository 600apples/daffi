"""
A caller that waits alone on a connection to a Service reads the socket
itself; with several callers, or none, the client's receiver thread does.
These tests move the socket between the two and check that no call is lost,
stuck until its timeout, or left uninterruptible.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import random
import signal
import threading
import time

import pytest

from daffi import Client, TCPTransport
from daffi.exceptions import Disconnected, TransmissionFailure
from tests.conftest import active_runtime

from .conftest import (
    HOST,
    quiet_kill,
    silence_subprocess,
    wait_for_port,
    wait_for_services,
)

DIRECT = "direct-svc"


def _service(runtime: str, port: int) -> None:
    silence_subprocess(runtime)
    from daffi import Service

    svc = Service(DIRECT)

    @svc.callback
    def echo(payload):
        return payload

    @svc.callback
    def slow(seconds):
        time.sleep(seconds)
        return seconds

    svc.start(TCPTransport(HOST, port), workers=8, runtime=runtime)
    svc.join()


@pytest.fixture
def service(free_port):
    proc = mp.Process(target=_service, args=(active_runtime(), free_port), daemon=True)
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, DIRECT)
    yield free_port, proc
    quiet_kill(proc)


@pytest.fixture
def conn(service):
    client = Client()
    conn = client.connect(TCPTransport(HOST, service[0]), runtime=active_runtime())
    for i in range(20):
        assert conn.rpc(DIRECT, timeout=10).echo(i) == i
    yield conn
    client.stop()


def test_quick_call_overtakes_the_caller_that_reads(conn):
    """The lone reader delivers a response meant for a later caller."""
    got = []
    t = threading.Thread(
        target=lambda: got.append(conn.rpc(DIRECT, timeout=20).slow(2.0))
    )
    t.start()
    time.sleep(0.3)
    started = time.monotonic()
    assert conn.rpc(DIRECT, timeout=20).echo("quick") == "quick"
    assert time.monotonic() - started < 1.0
    t.join(20)
    assert got == [2.0]


def test_no_call_is_stuck_while_the_number_of_callers_changes(conn):
    """A lost handover shows up as a TimeoutError."""
    errors, done = [], []

    def caller(seed: int) -> None:
        rnd = random.Random(seed)
        try:
            for i in range(300):
                assert conn.rpc(DIRECT, timeout=10).echo([seed, i]) == [seed, i]
                if rnd.random() < 0.1:
                    time.sleep(rnd.random() * 0.012)
            done.append(seed)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    for n in (1, 2, 3, 6, 2, 1):
        ts = [threading.Thread(target=caller, args=(k,)) for k in range(n)]
        [t.start() for t in ts]
        [t.join(60) for t in ts]
    assert not errors
    assert len(done) == 15


def test_signal_interrupts_a_lone_call(conn):
    class Interrupted(Exception):
        pass

    def handler(*_):
        raise Interrupted

    old = signal.signal(signal.SIGUSR1, handler)
    timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGUSR1))
    try:
        timer.start()
        started = time.monotonic()
        with pytest.raises(Interrupted):
            conn.rpc(DIRECT, timeout=30).slow(6.0)
        assert time.monotonic() - started < 3.0
    finally:
        timer.cancel()
        signal.signal(signal.SIGUSR1, old)
    # The late response to the interrupted call goes to nobody.
    for i in range(50):
        assert conn.rpc(DIRECT, timeout=10).echo(i) == i


def test_kill_ends_a_lone_call(service, conn):
    timer = threading.Timer(0.3, service[1].kill)
    timer.start()
    started = time.monotonic()
    with pytest.raises((Disconnected, TransmissionFailure)):
        conn.rpc(DIRECT, timeout=60).slow(30.0)
    assert time.monotonic() - started < 10.0
