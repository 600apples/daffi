"""
Sync broadcast() awaits the replies concurrently, not one after another.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

from daffi._rpc_proxy import BroadcastProxy


def test_broadcast_waits_for_replies_in_parallel(monkeypatch):
    client = SimpleNamespace(_conn_num=1, name="caller")
    proxy = BroadcastProxy(
        conn=SimpleNamespace(client=client),
        service_name="users",
        timeout=5,
        serde=0,
        return_result=True,
        logger=logging.getLogger("test.broadcast.parallel"),
    )
    nodes = {"a", "b", "c"}
    monkeypatch.setattr("daffi._rpc_proxy.invalidate_members", lambda conn_num: None)
    monkeypatch.setattr(
        "daffi._rpc_proxy.get_available_members",
        lambda conn_num: [
            *({"name": n, "methods": ["users.echo"]} for n in nodes),
            # Another service with the same method, and the caller itself.
            {"name": "d", "methods": ["members.echo"]},
            {"name": "caller", "methods": ["users.echo"]},
        ],
    )
    monkeypatch.setattr(
        "daffi._rpc_proxy.Serializer.serialize", lambda *a, **k: (b"x", True)
    )
    monkeypatch.setattr(
        "daffi._rpc_proxy.Serializer.unpack_result", lambda serde, data: data
    )
    monkeypatch.setattr(
        "daffi._rpc_proxy.send_message_from_client",
        lambda **kwargs: (1, 0, kwargs["receiver"]),
    )

    class _SlowResult:
        def __init__(self, receivers, **_):
            self.uuid = 0
            (self.name,) = receivers

        def result(self):
            time.sleep(0.2)
            return self.name.encode(), 0, 0

    monkeypatch.setattr("daffi._rpc_proxy.RpcResult", _SlowResult)

    started = time.monotonic()
    results = proxy._process_broadcast("users.echo", 1)
    elapsed = time.monotonic() - started

    assert results == {n: n.encode() for n in nodes}
    # Sequential would be ~0.6s; parallel should track the slowest (~0.2s).
    assert elapsed < 0.45, f"broadcast waited serially ({elapsed:.3f}s)"
