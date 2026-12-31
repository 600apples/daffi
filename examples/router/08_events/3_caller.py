"""
router/08_events — Caller.

Registers an event handler to observe membership changes as seen by the
caller.  The Router delivers a "connected" event when a new node joins
and a "disconnected" event when it leaves.

Run 1_router.py and 2_service.py first.
"""

import time
from daffi import Client, TCPTransport

if __name__ == "__main__":
    caller = Client(client_name="event-caller")

    @caller.on_member_added
    def joined(name: str) -> None:
        print(f"[caller] {name!r} connected")

    @caller.on_member_removed
    def left(name: str) -> None:
        print(f"[caller] {name!r} disconnected")

    conn = caller.connect(TCPTransport("127.0.0.1", 6008))

    rpc = conn.rpc("health", timeout=5)
    result = rpc.ping("hello from caller")
    print(f"rpc ping result: {result!r}")

    time.sleep(0.3)

    caller.stop()
    print("Done.")
