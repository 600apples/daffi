"""
Integration tests for RPC calls (conn.rpc()).

Layouts
-------
Direct  — Client → Service         (one hop, no broker)
Router  — Client → Router → Service (two hops)

Each layout is exercised with multiple payload types and all four serde
formats (PICKLE, JSON, OPAQUE, MSGPACK).
"""

from __future__ import annotations
from tests.conftest import active_runtime

import json

import pytest

from .conftest import HOST, SERVICE, TIMEOUT

# ── helpers ───────────────────────────────────────────────────────────────────


def _rpc(port: int, *args, serde=None, **kwargs):
    """Connect a fresh Client, fire one RPC call, stop, return result."""
    from daffi import Client, SerdeFormat, TCPTransport

    serde = serde if serde is not None else SerdeFormat.DEFAULT
    client = Client()
    conn = client.connect(TCPTransport(HOST, port), runtime=active_runtime())
    try:
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT, serde=serde)
        method = getattr(proxy, kwargs.pop("_method", "echo"))
        return method(*args, **kwargs)
    finally:
        client.stop()


# ── Direct layout ─────────────────────────────────────────────────────────────


class TestDirectRpc:
    """Client → Service RPC tests."""

    def test_echo_string(self, direct_service):
        result = _rpc(direct_service, "hello daffi")
        assert result == "hello daffi"

    def test_echo_empty_string(self, direct_service):
        result = _rpc(direct_service, "")
        assert result == ""

    def test_echo_int(self, direct_service):
        result = _rpc(direct_service, 42)
        assert result == 42

    def test_echo_float(self, direct_service):
        result = _rpc(direct_service, 3.14159)
        assert abs(result - 3.14159) < 1e-9

    def test_echo_none(self, direct_service):
        result = _rpc(direct_service, None)
        assert result is None

    def test_echo_list(self, direct_service):
        payload = [1, "two", 3.0, None, True]
        result = _rpc(direct_service, payload)
        assert result == payload

    def test_echo_large_list(self, direct_service):
        payload = list(range(50_000))
        result = _rpc(direct_service, payload)
        assert result == payload

    def test_echo_dict(self, direct_service):
        payload = {"key": "value", "nested": {"a": 1, "b": [1, 2, 3]}}
        result = _rpc(direct_service, payload)
        assert result == payload

    def test_echo_tuple_becomes_list(self, direct_service):
        # Tuples survive round-trip with PICKLE but become lists with JSON.
        payload = (1, 2, 3)
        result = _rpc(direct_service, payload)
        # Accept either tuple or list (serde-dependent).
        assert list(result) == list(payload)

    def test_add_positive(self, direct_service):
        result = _rpc(direct_service, 3, 7, _method="add")
        assert result == 10

    def test_add_negative(self, direct_service):
        result = _rpc(direct_service, -5, 3, _method="add")
        assert result == -2

    def test_add_large(self, direct_service):
        result = _rpc(direct_service, 10**9, 10**9, _method="add")
        assert result == 2 * 10**9

    @pytest.mark.parametrize("serde_name", ["PICKLE", "JSON"])
    def test_echo_serde(self, direct_service, serde_name):
        from daffi import SerdeFormat, TCPTransport

        serde = getattr(SerdeFormat, serde_name)
        payload = {"serde": serde_name, "data": [1, 2, 3], "flag": True}
        result = _rpc(direct_service, payload, serde=serde)
        assert result == payload

    def test_echo_serde_msgpack(self, direct_service):
        from daffi import SerdeFormat, TCPTransport

        payload = {"serde": "MSGPACK", "data": [1, 2, 3], "flag": True}
        result = _rpc(direct_service, payload, serde=SerdeFormat.MSGPACK)
        assert result == payload

    def test_echo_serde_opaque(self, direct_service):
        """OPAQUE passes a pre-serialised string through zero-copy."""
        from daffi import SerdeFormat, TCPTransport

        payload = {"mode": "opaque", "values": [10, 20, 30]}
        wire = json.dumps(payload)
        result = _rpc(direct_service, wire, serde=SerdeFormat.OPAQUE)
        # echo returns whatever it received — the raw JSON string
        assert result == wire

    def test_repeated_calls_same_client(self, direct_service):
        """A single client/connection can fire many sequential calls."""
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, direct_service), runtime=active_runtime()
        )
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT)
        try:
            for i in range(100):
                assert proxy.echo(i) == i
        finally:
            client.stop()


# ── Router layout ──────────────────────────────────────────────────────────────


class TestRouterRpc:
    """Client → Router → Service RPC tests."""

    def test_echo_string(self, router_with_service):
        result = _rpc(router_with_service, "routed hello")
        assert result == "routed hello"

    def test_echo_dict(self, router_with_service):
        payload = {"via": "router", "numbers": list(range(100))}
        result = _rpc(router_with_service, payload)
        assert result == payload

    def test_add(self, router_with_service):
        result = _rpc(router_with_service, 10, 32, _method="add")
        assert result == 42

    @pytest.mark.parametrize("serde_name", ["PICKLE", "JSON"])
    def test_echo_serde(self, router_with_service, serde_name):
        from daffi import SerdeFormat, TCPTransport

        serde = getattr(SerdeFormat, serde_name)
        payload = {"serde": serde_name, "routed": True}
        result = _rpc(router_with_service, payload, serde=serde)
        assert result == payload

    def test_echo_serde_msgpack(self, router_with_service):
        from daffi import SerdeFormat, TCPTransport

        payload = {"serde": "MSGPACK", "routed": True, "data": [1, 2, 3]}
        result = _rpc(router_with_service, payload, serde=SerdeFormat.MSGPACK)
        assert result == payload

    def test_echo_serde_opaque(self, router_with_service):
        from daffi import SerdeFormat, TCPTransport

        payload = {"mode": "opaque", "routed": True}
        wire = json.dumps(payload)
        result = _rpc(router_with_service, wire, serde=SerdeFormat.OPAQUE)
        assert result == wire

    def test_repeated_calls_same_client(self, router_with_service):
        from daffi import Client, TCPTransport

        client = Client()
        conn = client.connect(
            TCPTransport(HOST, router_with_service), runtime=active_runtime()
        )
        proxy = conn.rpc(SERVICE, timeout=TIMEOUT)
        try:
            for i in range(100):
                assert proxy.echo(i) == i
        finally:
            client.stop()
