"""
service/09_events — Service side.

on_member_added / on_member_removed let you react to clients that connect and
disconnect.  A handler receives the name of the peer (a client's
``client_name``).

Multiple handlers can be registered; they run in registration order.

Run first, then run 2_client.py.
"""

from daffi import Service, TCPTransport

service = Service("health")


@service.callback
def ping(msg: str) -> str:
    return f"pong: {msg}"


if __name__ == "__main__":
    connected_clients: set[str] = set()

    @service.on_member_added
    def joined(name: str) -> None:
        connected_clients.add(name)
        print(f"[service] ✦ {name!r} connected   (total: {len(connected_clients)})")

    @service.on_member_removed
    def left(name: str) -> None:
        connected_clients.discard(name)
        print(f"[service] ✦ {name!r} disconnected (total: {len(connected_clients)})")

    service.start(TCPTransport("0.0.0.0", 5009))
    print("Service running on 0.0.0.0:5009 — press Ctrl+C to stop.")
    service.join()
