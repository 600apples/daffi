"""
aio/router/03_bidirectional — Node A (async).

Runs the 'monitor' service, and a client that calls the 'greeter' service of
node-b.  A service only answers calls; making them takes a client.

Start 1_router.py and 2_node_b.py first, then this.
"""

import asyncio

from daffi import TCPTransport
from daffi.aio import AsyncClient, AsyncService

ROUTER = TCPTransport("127.0.0.1", 6003)

service = AsyncService("monitor")


@service.callback
async def status() -> str:
    print("[node-a] status() called")
    await asyncio.sleep(0)
    return "node-a is alive"


async def main():
    await service.connect_to_router(ROUTER)

    client = AsyncClient(client_name="node-a")
    conn = await client.connect(ROUTER)
    print("node-a connected — waiting for 'greeter'…")

    await conn.wait_for_services("greeter", timeout=30)
    print("'greeter' is online — calling greet()")

    result = await conn.rpc("greeter", timeout=5).greet("node-a")
    print(f"[node-a] node-b replied: {result!r}")

    # Give node-b time to make its call too.
    await asyncio.sleep(3)
    await client.stop()
    await service.stop()


if __name__ == "__main__":
    asyncio.run(main())
