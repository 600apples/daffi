"""
router/03_bidirectional — Node B.

Runs the 'greeter' service, and a client that calls the 'monitor' service of
node-a.  A service only answers calls; making them takes a client.

Start 1_router.py first, then this, then 3_node_a.py.
"""

import time

from daffi import Client, Service, TCPTransport

ROUTER = TCPTransport("127.0.0.1", 6003)

service = Service("greeter")


@service.callback
def greet(name: str) -> str:
    print(f"[node-b] greet({name!r}) called")
    return f"Hello, {name}! — from node-b"


if __name__ == "__main__":
    service.connect_to_router(ROUTER)

    client = Client(client_name="node-b")
    conn = client.connect(ROUTER)
    print("node-b connected — waiting for 'monitor'…")

    conn.wait_for_services("monitor", timeout=30)
    print("'monitor' is online — calling status()")

    result = conn.rpc("monitor", timeout=5).status()
    print(f"[node-b] node-a replied: {result!r}")

    # Give node-a time to make its call too.
    time.sleep(3)
    client.stop()
    service.stop()
