"""
aio/router/09_wait_for_services — Router (async).

Start first.  Then start 2_service.py and 3_caller.py in any order.
"""

import asyncio
from daffi.aio import AsyncRouter
from daffi import TCPTransport


async def main():
    router = AsyncRouter()
    await router.start(TCPTransport("0.0.0.0", 6009))
    print("Router running on 0.0.0.0:6009 — press Ctrl+C to stop.")
    await router.join()


if __name__ == "__main__":
    asyncio.run(main())
