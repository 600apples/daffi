"""
aio/router/02_broadcast — Router (async).

Start first, then run 2_service.py (×3 terminals), then 3_caller.py.
"""

import asyncio
from daffi.aio import AsyncRouter
from daffi import TCPTransport


async def main():
    router = AsyncRouter()
    await router.start(TCPTransport("0.0.0.0", 6002))
    print("Router running on 0.0.0.0:6002 — press Ctrl+C to stop.")
    await router.join()


if __name__ == "__main__":
    asyncio.run(main())
