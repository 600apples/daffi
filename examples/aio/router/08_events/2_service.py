"""
aio/router/08_events — Service (async).

Uses on_member_added / on_member_removed with coroutines to track which
other nodes are online.  Async handlers are awaited in the event loop — no
thread-pool spawned for membership events.

Start 1_router.py first, then this, then 3_caller.py.
"""

import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncService

service = AsyncService("health")


@service.callback
async def ping(msg: str) -> str:
    await asyncio.sleep(0)
    return f"pong: {msg}"


async def main():
    online_nodes: set[str] = set()

    @service.on_member_added
    async def joined(name: str) -> None:
        online_nodes.add(name)
        print(f"[service] ✦ {name!r} joined  — online: {sorted(online_nodes)}")

    @service.on_member_removed
    async def left(name: str) -> None:
        online_nodes.discard(name)
        print(f"[service] ✦ {name!r} left    — online: {sorted(online_nodes)}")

    await service.connect_to_router(TCPTransport("127.0.0.1", 6008))
    print("Service connected — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
