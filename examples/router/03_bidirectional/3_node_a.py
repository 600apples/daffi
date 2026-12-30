"""
router/03_bidirectional — Node A.

Runs the 'monitor' service, and a client that calls the 'greeter' service of
node-b.  A service only answers calls; making them takes a client.

Start 1_router.py and 2_node_b.py first, then this.
"""

import time

from daffi import Client, Service, TCPTransport

ROUTER = TCPTransport("127.0.0.1", 6003)

service = Service("monitor")


@service.callback
def status() -> str:
    print("[node-a] status() called")
    return "node-a is alive"


if __name__ == "__main__":
    service.connect_to_router(ROUTER)

    client = Client(client_name="node-a")
    conn = client.connect(ROUTER)
    print("node-a connected — waiting for 'greeter'…")

    conn.wait_for_services("greeter", timeout=30)
    print("'greeter' is online — calling greet()")

    result = conn.rpc("greeter", timeout=5).greet("node-a")
    print(f"[node-a] node-b replied: {result!r}")

    # Give node-b time to make its call too.
    time.sleep(3)
    client.stop()
    service.stop()
