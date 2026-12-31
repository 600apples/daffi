"""
aio/router/02_broadcast — Service (async).

Run three copies of the same service, each in its own terminal:

  Terminal 1:  python 2_service.py
  Terminal 2:  python 2_service.py
  Terminal 3:  python 2_service.py

Start 1_router.py first, then the copies, then 3_caller.py.
"""

import asyncio
import random
from daffi import TCPTransport
from daffi.aio import AsyncService

TAG = random.choice(["🔵", "🟢", "🟡", "🔴", "🟣", "🟠"])

service = AsyncService("tasks")


@service.callback
async def process(item: str) -> str:
    await asyncio.sleep(0)
    return TAG


async def main():
    await service.connect_to_router(TCPTransport("127.0.0.1", 6002))
    print(f"{TAG}  service connected — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
