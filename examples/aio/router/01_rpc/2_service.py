"""
aio/router/01_rpc — Service (async).

A service offers its public methods to clients.  Here it connects to the
Router, and clients of the Router can call it.

Start 1_router.py first, then this, then 3_caller.py.  Run this in several
terminals to see the copies take turns.
"""

import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncService


class CalcService(AsyncService):
    service_name = "calc"  # Without this it would be "CalcService".

    async def multiply(self, a: int, b: int) -> int:
        print(f"[service] multiply({a}, {b})")
        await asyncio.sleep(0)
        return a * b


async def main():
    service = CalcService()
    await service.connect_to_router(TCPTransport("127.0.0.1", 6001))
    print("Service connected to router — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
