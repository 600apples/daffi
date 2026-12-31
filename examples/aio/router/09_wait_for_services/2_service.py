"""
aio/router/09_wait_for_services — Service (async).

Exposes an async `process` callback.  The caller blocks in
wait_for_services() until this service registers, so startup order
between 2_service.py and 3_caller.py does not matter.

Start after 1_router.py.
"""

import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncService

service = AsyncService("calc")


@service.callback
async def process(value: int) -> dict:
    await asyncio.sleep(0.1)  # simulate async I/O
    result = value**2
    print(f"[service] process({value}) = {result}")
    return {"input": value, "result": result}


async def main():
    await service.connect_to_router(TCPTransport("127.0.0.1", 6009))
    print("Service connected — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
