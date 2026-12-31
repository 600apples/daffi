"""
aio/service/09_events — Client side (async).

AsyncClient can subscribe to membership events via on_member_added and
on_member_removed.
The async handler fires when the service connects or disconnects.

Run 1_service.py first.
"""

import asyncio
from daffi.aio import AsyncClient
from daffi import TCPTransport


async def main():
    client = AsyncClient(client_name="event-client")

    @client.on_member_added
    async def joined(name: str) -> None:
        print(f"[client] {name!r} connected")

    @client.on_member_removed
    async def left(name: str) -> None:
        print(f"[client] {name!r} disconnected")

    conn = await client.connect(TCPTransport("127.0.0.1", 5009))

    result = await conn.rpc("health", timeout=5).ping("hello")
    print(f"rpc: ping('hello') = {result!r}")

    await asyncio.sleep(0.2)

    await client.stop()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
