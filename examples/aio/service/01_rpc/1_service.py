"""
aio/service/01_rpc — Service side (async).

The simplest daffi pattern: a class that inherits from AsyncService.  Its public
methods can be called by clients as "<service_name>.<method>".

Run first, then run 2_client.py.
"""

import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncService


class CalcService(AsyncService):
    service_name = "calc"  # Without this it would be "CalcService".

    async def add(self, a: int, b: int) -> int:
        print(f"[service] add({a}, {b})")
        await asyncio.sleep(0)
        return a + b


async def main():
    service = CalcService()
    await service.start(TCPTransport("0.0.0.0", 5001))
    print("Service running on 0.0.0.0:5001 — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
