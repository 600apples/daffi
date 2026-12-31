"""
aio/router/09_wait_for_services — Caller (async).

Demonstrates await conn.wait_for_services(): suspends the coroutine until
the required service appears, then fires all RPC calls concurrently via
asyncio.gather() — something the sync version cannot do easily.

Start 1_router.py first.  Then start this and 2_service.py in any order.
"""

import asyncio
from daffi.aio import AsyncClient
from daffi import TCPTransport


async def main():
    caller = AsyncClient(client_name="calc-caller")
    conn = await caller.connect(TCPTransport("127.0.0.1", 6009))

    print("Connected to router.  Waiting for 'calc' to come online…")
    await conn.wait_for_services("calc")
    print("'calc' is online — issuing RPC calls concurrently.")

    rpc = conn.rpc("calc", timeout=10)
    results = await asyncio.gather(*[rpc.process(n) for n in range(1, 6)])
    for n, res in zip(range(1, 6), results):
        print(f"  process({n}) = {res}")

    await caller.stop()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
