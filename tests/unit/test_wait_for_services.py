"""
wait_for_services — sync and aio unit coverage.

Scenarios: empty args, already offered, event wake, several services,
irrelevant join, a service added without an event, names matched whole,
timeout (incl. missing names), disconnect mid-wait, not connected, and
handler cleanup.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from daffi.exceptions import Disconnected, Evicted
from daffi._rpc_proxy import ClientConnection
from daffi.aio._rpc_proxy import AsyncClientConnection


class _FakeClient:
    def __init__(self, conn_num: int = 7):
        self._conn_num = conn_num
        self._disconnected = False
        self._connection_error = None
        self._on_member_added_handlers: list = []
        self._on_member_removed_handlers: list = []


@pytest.fixture
def services(monkeypatch) -> "dict[int, list[str]]":
    """conn_num → the services offered there, each by a node of its own.
    Both clients read them through ``daffi._rpc_proxy.missing_services``."""
    offered: "dict[int, list[str]]" = {7: []}

    def fake(conn_num):
        return [
            {"name": f"host-0x{i}", "methods": [f"{service}.echo"]}
            for i, service in enumerate(offered.get(conn_num, []))
        ]

    monkeypatch.setattr("daffi._rpc_proxy.get_available_members", fake)
    return offered


@pytest.fixture
def events_only(monkeypatch) -> None:
    """Look again after a join only, not every ``SERVICES_POLL_S``."""
    monkeypatch.setattr("daffi._rpc_proxy.SERVICES_POLL_S", 60)
    monkeypatch.setattr("daffi.aio._rpc_proxy.SERVICES_POLL_S", 60)


def _fire_join(client: _FakeClient) -> None:
    """A node joined.  Its name is a generated id and says nothing about the
    services it offers."""
    for handler in list(client._on_member_added_handlers):
        handler("host-0x1")


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


class TestSyncWaitForServices:
    def test_no_services_is_noop(self, services):
        client = _FakeClient()
        ClientConnection(client).wait_for_services()
        assert client._on_member_added_handlers == []

    def test_already_offered_returns_immediately(self, services):
        client = _FakeClient()
        services[7] = ["service-1", "service-2"]
        conn = ClientConnection(client)
        started = time.monotonic()
        conn.wait_for_services("service-1", "service-2", timeout=2)
        assert time.monotonic() - started < 0.5
        assert client._on_member_added_handlers == []

    def test_wakes_on_member_added(self, services, events_only):
        client = _FakeClient()
        conn = ClientConnection(client)

        def join_soon():
            time.sleep(0.05)
            services[7] = ["service-1"]
            _fire_join(client)

        t = threading.Thread(target=join_soon)
        t.start()
        started = time.monotonic()
        conn.wait_for_services("service-1", timeout=2)
        elapsed = time.monotonic() - started
        t.join(timeout=2)
        assert elapsed < 1.0
        assert client._on_member_added_handlers == []

    def test_waits_for_all_named_services(self, services, events_only):
        client = _FakeClient()
        conn = ClientConnection(client)

        def join_soon():
            time.sleep(0.05)
            services[7] = ["a"]
            _fire_join(client)
            time.sleep(0.05)
            services[7] = ["a", "b"]
            _fire_join(client)

        t = threading.Thread(target=join_soon)
        t.start()
        started = time.monotonic()
        conn.wait_for_services("a", "b", timeout=2)
        elapsed = time.monotonic() - started
        t.join(timeout=2)
        assert elapsed < 1.0
        assert 0.08 <= elapsed  # both joins happened
        assert client._on_member_added_handlers == []

    def test_irrelevant_join_does_not_complete(self, services, events_only):
        client = _FakeClient()
        conn = ClientConnection(client)
        needed_joined = threading.Event()

        def noise_then_real():
            time.sleep(0.05)
            services[7] = ["other"]
            _fire_join(client)
            time.sleep(0.05)
            needed_joined.set()
            services[7] = ["other", "needed"]
            _fire_join(client)

        t = threading.Thread(target=noise_then_real)
        t.start()
        conn.wait_for_services("needed", timeout=2)
        assert needed_joined.is_set()
        t.join(timeout=2)
        assert client._on_member_added_handlers == []

    def test_finds_a_service_added_without_an_event(self, services):
        """A node that starts one more service causes no join event."""
        client = _FakeClient()
        conn = ClientConnection(client)
        timer = threading.Timer(0.05, lambda: services.update({7: ["late"]}))
        timer.start()
        conn.wait_for_services("late", timeout=2)
        timer.join()
        assert client._on_member_added_handlers == []

    def test_names_are_matched_whole(self, services):
        services[7] = ["users2"]
        conn = ClientConnection(_FakeClient())
        with pytest.raises(TimeoutError, match="'users'"):
            conn.wait_for_services("users", timeout=0.05)

    def test_timeout_lists_missing_services(self, services):
        client = _FakeClient()
        services[7] = ["present"]
        conn = ClientConnection(client)
        with pytest.raises(TimeoutError, match="missing") as exc:
            conn.wait_for_services("present", "missing", timeout=0.15)
        assert "present" not in str(exc.value)
        assert client._on_member_added_handlers == []

    def test_timeout_when_nobody_joins(self, services):
        client = _FakeClient()
        conn = ClientConnection(client)
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="service-missing"):
            conn.wait_for_services("service-missing", timeout=0.15)
        assert time.monotonic() - started < 0.5
        assert client._on_member_added_handlers == []

    def test_not_connected_raises_disconnected(self):
        client = _FakeClient()
        client._disconnected = True
        client._conn_num = None
        conn = ClientConnection(client)
        with pytest.raises(Disconnected):
            conn.wait_for_services("service-1", timeout=1)

    def test_not_connected_reraises_connection_error(self):
        client = _FakeClient()
        client._disconnected = True
        client._conn_num = None
        client._connection_error = Evicted("taken")
        conn = ClientConnection(client)
        with pytest.raises(Evicted, match="taken"):
            conn.wait_for_services("service-1", timeout=1)

    def test_disconnect_while_waiting(self, services):
        client = _FakeClient()
        conn = ClientConnection(client)

        def drop_soon():
            time.sleep(0.05)
            client._disconnected = True
            client._conn_num = None
            # Fire a join so the waiter wakes and re-checks state.
            _fire_join(client)

        t = threading.Thread(target=drop_soon)
        t.start()
        with pytest.raises(Disconnected, match="waiting for services"):
            conn.wait_for_services("service-1", timeout=2)
        t.join(timeout=2)
        assert client._on_member_added_handlers == []


# ---------------------------------------------------------------------------
# Async
# ---------------------------------------------------------------------------


class TestAioWaitForServices:
    @pytest.mark.asyncio
    async def test_no_services_is_noop(self, services):
        client = _FakeClient()
        await AsyncClientConnection(client).wait_for_services()
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_already_offered_returns_immediately(self, services):
        client = _FakeClient()
        services[7] = ["service-1", "service-2"]
        conn = AsyncClientConnection(client)
        started = time.monotonic()
        await conn.wait_for_services("service-1", "service-2", timeout=2)
        assert time.monotonic() - started < 0.5
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_wakes_on_member_added(self, services, events_only):
        client = _FakeClient()
        conn = AsyncClientConnection(client)

        async def join_soon():
            await asyncio.sleep(0.05)
            services[7] = ["service-1"]
            _fire_join(client)

        task = asyncio.create_task(join_soon())
        started = time.monotonic()
        await conn.wait_for_services("service-1", timeout=2)
        elapsed = time.monotonic() - started
        await task
        assert elapsed < 1.0
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_wakes_when_the_handler_runs_on_another_thread(
        self, services, events_only
    ):
        client = _FakeClient()
        conn = AsyncClientConnection(client)

        def join():
            services[7] = ["service-1"]
            _fire_join(client)

        timer = threading.Timer(0.05, join)
        timer.start()
        started = time.monotonic()
        await conn.wait_for_services("service-1", timeout=2)
        assert time.monotonic() - started < 1.0
        timer.join()
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_waits_for_all_named_services(self, services, events_only):
        client = _FakeClient()
        conn = AsyncClientConnection(client)

        async def join_soon():
            await asyncio.sleep(0.05)
            services[7] = ["a"]
            _fire_join(client)
            await asyncio.sleep(0.05)
            services[7] = ["a", "b"]
            _fire_join(client)

        task = asyncio.create_task(join_soon())
        started = time.monotonic()
        await conn.wait_for_services("a", "b", timeout=2)
        elapsed = time.monotonic() - started
        await task
        assert elapsed < 1.0
        assert 0.08 <= elapsed  # both joins happened
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_irrelevant_join_does_not_complete(self, services, events_only):
        client = _FakeClient()
        conn = AsyncClientConnection(client)
        needed_joined = asyncio.Event()

        async def noise_then_real():
            await asyncio.sleep(0.05)
            services[7] = ["other"]
            _fire_join(client)
            await asyncio.sleep(0.05)
            needed_joined.set()
            services[7] = ["other", "needed"]
            _fire_join(client)

        task = asyncio.create_task(noise_then_real())
        await conn.wait_for_services("needed", timeout=2)
        assert needed_joined.is_set()
        await task
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_finds_a_service_added_without_an_event(self, services):
        """A node that starts one more service causes no join event."""
        client = _FakeClient()
        conn = AsyncClientConnection(client)
        asyncio.get_running_loop().call_later(0.05, services.update, {7: ["late"]})
        await conn.wait_for_services("late", timeout=2)
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_names_are_matched_whole(self, services):
        services[7] = ["users2"]
        conn = AsyncClientConnection(_FakeClient())
        with pytest.raises(TimeoutError, match="'users'"):
            await conn.wait_for_services("users", timeout=0.05)

    @pytest.mark.asyncio
    async def test_timeout_lists_missing_services(self, services):
        client = _FakeClient()
        services[7] = ["present"]
        conn = AsyncClientConnection(client)
        with pytest.raises(TimeoutError, match="missing") as exc:
            await conn.wait_for_services("present", "missing", timeout=0.15)
        assert "present" not in str(exc.value)
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_timeout_when_nobody_joins(self, services):
        client = _FakeClient()
        conn = AsyncClientConnection(client)
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="service-missing"):
            await conn.wait_for_services("service-missing", timeout=0.15)
        assert time.monotonic() - started < 0.5
        assert client._on_member_added_handlers == []

    @pytest.mark.asyncio
    async def test_not_connected_raises_disconnected(self):
        client = _FakeClient()
        client._disconnected = True
        client._conn_num = None
        conn = AsyncClientConnection(client)
        with pytest.raises(Disconnected):
            await conn.wait_for_services("service-1", timeout=1)

    @pytest.mark.asyncio
    async def test_not_connected_reraises_connection_error(self):
        client = _FakeClient()
        client._disconnected = True
        client._conn_num = None
        client._connection_error = Evicted("taken")
        conn = AsyncClientConnection(client)
        with pytest.raises(Evicted, match="taken"):
            await conn.wait_for_services("service-1", timeout=1)

    @pytest.mark.asyncio
    async def test_disconnect_while_waiting(self, services):
        client = _FakeClient()
        conn = AsyncClientConnection(client)

        async def drop_soon():
            await asyncio.sleep(0.05)
            client._disconnected = True
            client._conn_num = None
            # Fire a join so the waiter wakes and re-checks state.
            _fire_join(client)

        task = asyncio.create_task(drop_soon())
        with pytest.raises(Disconnected, match="waiting for services"):
            await conn.wait_for_services("service-1", timeout=2)
        await task
        assert client._on_member_added_handlers == []
