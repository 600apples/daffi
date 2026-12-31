"""
aio/router/04_serde_pickle — Router (async).

Start first, then 2_service.py, then 3_caller.py.
"""

import asyncio
from daffi.aio import AsyncRouter
from daffi import TCPTransport


async def main():
    router = AsyncRouter()
    await router.start(TCPTransport("0.0.0.0", 6004))
    print("Router running on 0.0.0.0:6004 — press Ctrl+C to stop.")
    await router.join()


if __name__ == "__main__":
    asyncio.run(main())
