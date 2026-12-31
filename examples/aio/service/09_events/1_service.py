"""
aio/service/09_events — Service side (async).

on_member_added / on_member_removed accept async coroutines.  Using an async handler means
membership events are dispatched in the event loop — no extra threads.

A handler receives the name of the peer (a client's ``client_name``).

Run first, then run 2_client.py.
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
    connected_clients: set[str] = set()

    @service.on_member_added
    async def joined(name: str) -> None:
        connected_clients.add(name)
        print(f"[service] ✦ {name!r} connected   (total: {len(connected_clients)})")

    @service.on_member_removed
    async def left(name: str) -> None:
        connected_clients.discard(name)
        print(f"[service] ✦ {name!r} disconnected (total: {len(connected_clients)})")

    await service.start(TCPTransport("0.0.0.0", 5009))
    print("Service running on 0.0.0.0:5009 — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
