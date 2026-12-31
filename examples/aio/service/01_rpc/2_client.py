"""
aio/service/01_rpc — Client side (async).

Connects to the service and calls it: conn.rpc() names the service, then
comes the method. Calls can be gathered to run concurrently.

Run 1_service.py first.
"""

import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncClient


async def main():
    client = AsyncClient(client_name="calc-client")
    conn = await client.connect(TCPTransport("127.0.0.1", 5001))

    calc = conn.rpc("calc", timeout=5)

    result = await calc.add(3, 4)
    print(f"add(3, 4) = {result}")

    result = await calc.add(10, 20)
    print(f"add(10, 20) = {result}")

    # Two calls in flight simultaneously.
    r1, r2 = await asyncio.gather(calc.add(1, 2), calc.add(100, 200))
    print(f"concurrent: add(1, 2) = {r1}  add(100, 200) = {r2}")

    await client.stop()
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
