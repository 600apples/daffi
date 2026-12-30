"""
router/08_events — Service.

Uses on_member_added / on_member_removed to track which other nodes are
online.  The Router tells every connected node when the membership changes.

Start 1_router.py first, then this, then 3_caller.py.
"""

from daffi import Service, TCPTransport

service = Service("health")


@service.callback
def ping(msg: str) -> str:
    return f"pong: {msg}"


if __name__ == "__main__":
    online_nodes: set[str] = set()

    @service.on_member_added
    def joined(name: str) -> None:
        online_nodes.add(name)
        print(f"[service] ✦ {name!r} joined  — online: {sorted(online_nodes)}")

    @service.on_member_removed
    def left(name: str) -> None:
        online_nodes.discard(name)
        print(f"[service] ✦ {name!r} left    — online: {sorted(online_nodes)}")

    service.connect_to_router(TCPTransport("127.0.0.1", 6008))
    print("Service connected — press Ctrl+C to stop.")
    service.join()
