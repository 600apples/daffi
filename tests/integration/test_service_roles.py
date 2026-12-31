"""
Who may do what: a Client only calls, a Service only serves (stand-alone or
through a router), and a ServiceGroup runs several services together.
"""

from __future__ import annotations

import multiprocessing as mp
import threading
import time
from contextlib import contextmanager

import pytest

from daffi import (
    Client,
    Router,
    SerdeFormat,
    Service,
    ServiceGroup,
    TCPTransport,
)
from daffi.aio import AsyncClient, AsyncRouter, AsyncService
from daffi.exceptions import (
    Disconnected,
    InitializationError,
    RemoteCallError,
    TransmissionFailure,
)
from tests.conftest import active_runtime

from .conftest import (
    HOST,
    proc_router,
    quiet_kill,
    silence_subprocess,
    wait_for_copies,
    wait_for_port,
)


def _tcp(port: int) -> TCPTransport:
    return TCPTransport(HOST, port)


class Users(Service):
    service_name = "users"

    def get(self, key):
        return f"user {key}"

    def get_count(self):
        return 3


class Orders(Service):
    def __init__(self, service_name="orders"):
        super().__init__(service_name=service_name)

    def get(self, key):
        return f"order {key}"

    def get_count(self):
        return 7


@pytest.fixture
def router(free_port):
    node = Router()
    node.start(_tcp(free_port), runtime=active_runtime())
    yield free_port
    node.stop()


@pytest.fixture
def second_port(free_port) -> int:
    import socket

    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


@contextmanager
def _caller(port: int, *services: str, **options):
    client = Client(**options)
    conn = client.connect(_tcp(port), runtime=active_runtime())
    try:
        conn.wait_for_services(*services, timeout=10)
        yield conn
    finally:
        client.stop()


def _wait_until(condition, what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


# ── Client and Router ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "option", ["callbacks", "workers", "serdes", "app_name", "transport"]
)
@pytest.mark.parametrize("node", [Client, AsyncClient, Router, AsyncRouter])
def test_only_a_service_has_serving_options(node, option):
    with pytest.raises(TypeError, match=option):
        node(**{option: 1})


def test_a_client_is_not_a_service(router):
    with _caller(router, client_name="other"):
        with _caller(router) as conn:
            with pytest.raises(TransmissionFailure, match="other"):
                conn.rpc("other", timeout=5).get(1)
            with pytest.raises(TimeoutError, match="other"):
                conn.wait_for_services("other", timeout=0.3)


def test_client_name_comes_from_the_constructor_the_class_or_is_generated():
    class Named(Client):
        client_name = "from-class"

    assert Named().client_name == "from-class"
    assert Named(client_name="given").client_name == "given"
    first, second = Client(), Client()
    assert first.client_name and first.client_name != second.client_name


# ── Service ───────────────────────────────────────────────────────────────────


def test_service_switches_between_the_two_modes(free_port):
    service = Users()
    with pytest.raises(RuntimeError, match="Not running: users"):
        service.join()
    router = Router()
    router.start(_tcp(free_port), runtime=active_runtime())
    assert service.connect_to_router(_tcp(free_port), runtime=active_runtime()) is None
    with pytest.raises(RuntimeError, match="Already running: users"):
        service.start(_tcp(free_port))
    with _caller(free_port, "users") as conn:
        assert conn.rpc("users", timeout=5).get(1) == "user 1"
    service.stop()
    router.stop()

    assert service.start(_tcp(free_port), runtime=active_runtime()) is None
    try:
        with _caller(free_port, "users") as conn:
            assert conn.rpc("users", timeout=5).get(1) == "user 1"
        with pytest.raises(InitializationError, match="not a router"):
            Orders().connect_to_router(_tcp(free_port), runtime=active_runtime())
    finally:
        service.stop()
    service.join()  # Like a router: stopped already, so nothing to wait for.


def test_callback_added_to_a_service_on_a_router(router):
    service = Service("functions")

    @service.callback
    def early():
        return "early"

    service.connect_to_router(_tcp(router), runtime=active_runtime())
    try:
        with _caller(router, "functions") as conn:

            @service.callback
            def late():
                return "late"

            assert conn.rpc("functions", timeout=5).early() == "early"
            assert conn.rpc("functions", timeout=5).late() == "late"
    finally:
        service.stop()


def test_services_on_one_address_share_a_node(free_port):
    users, orders = Users(), Orders()
    users.start(_tcp(free_port), workers=1, runtime=active_runtime())
    try:
        # Workers belong to the service, so their number may differ.
        orders.start(_tcp(free_port), workers=2)
        assert users._daffi_node is orders._daffi_node
        with pytest.raises(InitializationError, match="two services named 'users'"):
            Users().start(_tcp(free_port))
        with pytest.raises(InitializationError, match="different serdes"):
            Service("third").start(_tcp(free_port), serdes=SerdeFormat.SAFE)
        with _caller(free_port, "users", "orders") as conn:
            assert conn.rpc("users", timeout=5).get(1) == "user 1"
            assert conn.rpc("orders", timeout=5).get(1) == "order 1"
            users.stop()
            assert conn.rpc("orders", timeout=5).get(1) == "order 1"
        with _caller(free_port, "orders") as conn:
            with pytest.raises(TransmissionFailure):
                conn.rpc("users", timeout=5).get(1)
    finally:
        users.stop()
        orders.stop()


# ── ServiceGroup ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("on_router", [False, True], ids=["alone", "router"])
def test_group(free_port, on_router):
    joined: list = []

    class Watching(Users):
        service_name = "users"

        def on_client_connect(self, name):
            joined.append(("users", name))

    orders = Orders()
    orders.on_member_added(lambda name: joined.append(("orders", name)))
    group = ServiceGroup(Watching(), orders)
    router = Router()
    if on_router:
        router.start(_tcp(free_port), runtime=active_runtime())
        started = group.connect_to_router(_tcp(free_port), runtime=active_runtime())
    else:
        started = group.start(_tcp(free_port), runtime=active_runtime())
    assert started is None
    try:
        with _caller(free_port, "users", "orders", client_name="caller") as conn:
            # The same method name in two services is two methods.
            assert conn.rpc("users", timeout=5).get_count() == 3
            assert conn.rpc("orders", timeout=5).get_count() == 7
            assert list(conn.broadcast("users", timeout=5).get_count().values()) == [3]
            assert list(conn.broadcast("orders", timeout=5).get_count().values()) == [7]
            everybody = {("users", "caller"), ("orders", "caller")}
            _wait_until(lambda: everybody <= set(joined), "both services' handlers")
    finally:
        group.stop()
        router.stop()


def test_group_starts_all_or_nothing(router, second_port):
    users, orders = Users(), Orders()
    group = ServiceGroup(users, orders)
    with pytest.raises(InitializationError):
        group.start(_tcp(router), runtime=active_runtime())  # Taken.
    assert users._daffi_node is None and orders._daffi_node is None

    other = Orders()
    other.start(_tcp(second_port), runtime=active_runtime())
    try:
        with pytest.raises(InitializationError, match="two services named 'orders'"):
            group.start(_tcp(second_port))
        assert users._daffi_node is None and orders._daffi_node is None
        with _caller(second_port, "orders") as conn:
            with pytest.raises(TransmissionFailure):
                conn.rpc("users", timeout=5).get(1)
    finally:
        other.stop()
    group.start(_tcp(second_port), runtime=active_runtime())
    group.stop()


def test_group_is_validated():
    with pytest.raises(InitializationError, match="at least one"):
        ServiceGroup()
    with pytest.raises(InitializationError, match="instance of Service"):
        ServiceGroup(Client())
    with pytest.raises(InitializationError, match="instance of Service"):
        ServiceGroup(Users)
    with pytest.raises(InitializationError, match="duplicate service_name 'users'"):
        ServiceGroup(Users(), Users())
    with pytest.raises(TypeError):
        ServiceGroup(Users(), app_name="shop")
    with pytest.raises(RuntimeError, match="Not running: users"):
        ServiceGroup(Users()).join()


def test_stopped_services_let_go_of_the_signals(free_port):
    from daffi import _signals

    def registered():
        return [h() for h in _signals._handlers if h()]

    before = len(registered())
    group = ServiceGroup(Users(), Orders())
    group.start(_tcp(free_port), runtime=active_runtime())
    assert len(registered()) == before + 1
    group.stop()
    assert len(registered()) == before


def test_group_join_follows_the_router(free_port):
    """Reconnects after a restart; raises once the router is gone."""

    def start_router():
        proc = mp.Process(
            target=proc_router, args=(active_runtime(), free_port), daemon=True
        )
        proc.start()
        wait_for_port(free_port)
        return proc

    proc = start_router()
    group = ServiceGroup(Users(), Orders())
    group.connect_to_router(_tcp(free_port), workers=2, runtime=active_runtime())
    outcome: list = []

    def join():
        try:
            group.join()
            outcome.append(None)
        except Exception as exc:
            outcome.append(exc)

    joiner = threading.Thread(target=join, daemon=True)
    try:
        quiet_kill(proc)
        node = group.services[0]._daffi_node
        _wait_until(lambda: node._disconnected, "the disconnect")
        proc = start_router()
        joiner.start()
        with _caller(free_port, "users", "orders") as conn:
            assert conn.rpc("orders", timeout=5).get(1) == "order 1"
            assert conn.rpc("users", timeout=5).get(1) == "user 1"
        assert not outcome
        quiet_kill(proc)
        joiner.join(15)
        assert isinstance(outcome[0], Disconnected)
    finally:
        group.stop()
        quiet_kill(proc)


# ── Copies of a service ───────────────────────────────────────────────────────


def _copy(runtime: str, port: int, ident: int) -> None:
    """One process with a copy of ``a`` and a copy of ``b``."""
    silence_subprocess(runtime)

    class Copy(Service):
        def whoami(self):
            return ident

        def other(self):
            return ident

        def fail_on_first(self):
            if ident == 0:
                raise KeyError("first")
            return ident

    group = ServiceGroup(*(Copy(service_name=name) for name in ("a", "b")))
    group.connect_to_router(TCPTransport(HOST, port), runtime=runtime)
    group.join()


@pytest.fixture
def copies(router):
    procs = [
        mp.Process(target=_copy, args=(active_runtime(), router, i), daemon=True)
        for i in range(3)
    ]
    for proc in procs:
        proc.start()
    wait_for_copies(router, "a", 3)
    wait_for_copies(router, "b", 3)
    yield router
    for proc in procs:
        quiet_kill(proc)


def test_copies_take_turns(copies):
    with _caller(copies, "a", "b") as conn:
        a, b = conn.rpc("a", timeout=5), conn.rpc("b", timeout=5)
        for call in (a.whoami, b.whoami, a.other):
            seen = [call() for _ in range(9)]
            assert sorted(seen[:3]) == [0, 1, 2]
            assert seen == seen[:3] * 3


def test_calls_to_other_services_do_not_upset_the_turns(copies):
    """With one counter for everything, strict alternation between two
    services would skip copies of both."""
    with _caller(copies, "a", "b") as conn:
        a, b = conn.rpc("a", timeout=5), conn.rpc("b", timeout=5)
        pairs = [(a.whoami(), b.whoami(), a.other()) for _ in range(6)]
        for seen in zip(*pairs):
            assert sorted(seen) == [0, 0, 1, 1, 2, 2]


def test_broadcast_reaches_every_copy_of_one_service(copies):
    with _caller(copies, "a", "b") as conn:
        results = conn.broadcast("a", timeout=5).whoami()
        assert sorted(results.values()) == [0, 1, 2]
        failed = conn.broadcast("a", timeout=5).fail_on_first()
        errors = [v for v in failed.values() if isinstance(v, RemoteCallError)]
        assert len(failed) == 3 and len(errors) == 1
        assert conn.broadcast_nowait("a").whoami() is None
        with pytest.raises(TransmissionFailure, match="No receivers"):
            conn.broadcast("c", timeout=5).whoami()


# ── Calls ─────────────────────────────────────────────────────────────────────


def test_bind(free_port):
    received: list = []
    service = Service("files", callbacks=[])

    @service.callback
    def echo(value):
        return value

    @service.callback
    def chunk(data):
        received.append(bytes(data))

    service.start(_tcp(free_port), runtime=active_runtime())
    try:
        with _caller(free_port, "files") as conn:
            files = conn.bind("files")
            assert files.service_name == "files"
            assert files.rpc(timeout=5).echo(1) == 1
            assert list(files.broadcast(timeout=5).echo(2).values()) == [2]
            files.stream(timeout=5).chunk(iter([b"1", b"2"]))
            assert received == [b"1", b"2"]
            files.rpc_nowait(serde=SerdeFormat.OPAQUE).chunk(b"3")
            files.broadcast_nowait(serde=SerdeFormat.OPAQUE).chunk(b"4")
            files.stream_nowait().chunk(iter([b"5"]))
            _wait_until(lambda: len(received) == 5, "all chunks")
            assert received == [b"1", b"2", b"3", b"4", b"5"]
            with pytest.raises(ValueError):
                conn.bind("")
    finally:
        service.stop()


def test_the_service_name_is_required(router):
    with _caller(router) as conn:
        for call in (conn.rpc, conn.broadcast, conn.stream, conn.rpc_nowait):
            with pytest.raises(TypeError, match="service_name"):
                call()
            with pytest.raises(TypeError, match="receiver"):
                call("users", receiver="x")


def test_serde_of_the_client(free_port):
    """A tuple stays one only in PICKLE."""
    service = Service("types")

    @service.callback
    def kind(value):
        return type(value).__name__

    service.start(_tcp(free_port), runtime=active_runtime())
    try:
        with _caller(free_port, "types") as conn:
            assert conn.rpc("types", timeout=5).kind((1,)) == "list"
        with _caller(free_port, "types", serde=SerdeFormat.PICKLE) as conn:
            assert conn.rpc("types", timeout=5).kind((1,)) == "tuple"
            assert conn.bind("types").rpc(timeout=5).kind((1,)) == "tuple"
            by_call = conn.rpc("types", timeout=5, serde=SerdeFormat.JSON)
            assert by_call.kind((1,)) == "list"
    finally:
        service.stop()


def test_a_dotted_service_name_is_not_a_prefix_match(free_port):
    """``wait_for_services("shop")`` returned once ``shop.users`` was up."""
    service = Users(service_name="shop.users")
    service.start(_tcp(free_port), runtime=active_runtime())
    try:
        with _caller(free_port, "shop.users") as conn:
            assert conn.rpc("shop.users", timeout=5).get(1) == "user 1"
            with pytest.raises(TimeoutError, match="shop"):
                conn.wait_for_services("shop", timeout=0.3)
    finally:
        service.stop()


def test_private_names_belong_to_the_subclass(free_port):
    """``self._running = True`` in a service made ``start()`` fail."""

    class Own(Service):
        service_name = "own"

        def __init__(self):
            self._node = self._running = self._functions = self._handlers = "mine"
            self._methods = self._name = self._started = self._workers = "mine"

        def mine(self):
            return [self._node, self._running, self._functions, self._methods]

    service = Own()
    service.start(_tcp(free_port), runtime=active_runtime())
    try:
        with _caller(free_port, "own") as conn:
            assert conn.rpc("own", timeout=5).mine() == ["mine"] * 4
    finally:
        service.stop()


@pytest.mark.parametrize("base", [Service, AsyncService])
def test_a_service_has_no_plain_private_names(base):
    names = {n for cls in base.__mro__[:-1] for n in vars(cls)}
    private = {n for n in names if n.startswith("_") and not n.startswith("__")}
    assert {n for n in private if not n.startswith("_daffi_")} == set()
