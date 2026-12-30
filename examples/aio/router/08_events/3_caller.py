"""
aio/router/08_events — Caller (async).

Registers an async event handler to observe membership changes.
The Router delivers "connected"/"disconnected" events whenever any node
joins or leaves.

Run 1_router.py and 2_service.py first.
"""

import asyncio
from daffi.aio import AsyncClient
from daffi import TCPTransport


async def main():
    caller = AsyncClient(client_name="event-caller")

    @caller.on_member_added
    async def joined(name: str) -> None:
        print(f"[caller] {name!r} connected")

    @caller.on_member_removed
    async def left(name: str) -> None:
        print(f"[caller] {name!r} disconnected")

    conn = await caller.connect(TCPTransport("127.0.0.1", 6008))

    result = await conn.rpc("health", timeout=5).ping("hello from caller")
    print(f"rpc ping result: {result!r}")

    await asyncio.sleep(0.3)

    await caller.stop()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
