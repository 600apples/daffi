"""
service/09_events — Client side.

Clients can also subscribe to events via on_member_added and
on_member_removed.
The handlers fire when the service (or other nodes) connects or disconnects
from the client's perspective.

Run 1_service.py first.
"""

import time
from daffi import Client, TCPTransport

if __name__ == "__main__":
    client = Client(client_name="event-client")

    @client.on_member_added
    def joined(name: str) -> None:
        print(f"[client] {name!r} connected")

    @client.on_member_removed
    def left(name: str) -> None:
        print(f"[client] {name!r} disconnected")

    conn = client.connect(TCPTransport("127.0.0.1", 5009))
    # The service fires a "connected" event on its side; the client fires one too.

    rpc = conn.rpc("health", timeout=5)
    result = rpc.ping("hello")
    print(f"rpc: ping('hello') = {result!r}")

    # Pause so the service can print the connection event before we disconnect.
    time.sleep(0.2)

    client.stop()
    # Stopping triggers a "disconnected" event on the service side.
    print("Done.")
