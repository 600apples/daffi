"""
aio/router/03_bidirectional — Node B (async).

Runs the 'greeter' service, and a client that calls the 'monitor' service of
node-a.  A service only answers calls; making them takes a client.

Start 1_router.py first, then this, then 3_node_a.py.
"""

import asyncio

from daffi import TCPTransport
from daffi.aio import AsyncClient, AsyncService

ROUTER = TCPTransport("127.0.0.1", 6003)

service = AsyncService("greeter")


@service.callback
async def greet(name: str) -> str:
    print(f"[node-b] greet({name!r}) called")
    await asyncio.sleep(0)
    return f"Hello, {name}! — from node-b"


async def main():
    await service.connect_to_router(ROUTER)

    client = AsyncClient(client_name="node-b")
    conn = await client.connect(ROUTER)
    print("node-b connected — waiting for 'monitor'…")

    await conn.wait_for_services("monitor", timeout=30)
    print("'monitor' is online — calling status()")

    result = await conn.rpc("monitor", timeout=5).status()
    print(f"[node-b] node-a replied: {result!r}")

    # Give node-a time to make its call too.
    await asyncio.sleep(3)
    await client.stop()
    await service.stop()


if __name__ == "__main__":
    asyncio.run(main())
