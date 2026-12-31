"""
aio/service/03_class_service — Service side (async).

Every public method of a class that inherits from AsyncService can be called by
clients.  Not offered are methods marked @local and names that start with _.
The class has an __init__ of its own, so it can hold state.

Run first, then run 2_client.py.
"""

import asyncio
from daffi import TCPTransport, local
from daffi.aio import AsyncService


class TextService(AsyncService):
    service_name = "text"

    def __init__(self) -> None:
        self._call_count = 0

    async def upper(self, text: str) -> str:
        self._call_count += 1
        print(f"[service] upper({text!r})  [call #{self._call_count}]")
        await asyncio.sleep(0)
        return text.upper()

    async def reverse(self, text: str) -> str:
        self._call_count += 1
        print(f"[service] reverse({text!r})  [call #{self._call_count}]")
        await asyncio.sleep(0)
        return text[::-1]

    async def word_count(self, text: str) -> int:
        self._call_count += 1
        print(f"[service] word_count({text!r})  [call #{self._call_count}]")
        await asyncio.sleep(0)
        return len(text.split())

    @local
    def reset(self):
        """Not offered to clients; only callable in this process."""
        self._call_count = 0


async def main():
    service = TextService()
    await service.start(TCPTransport("0.0.0.0", 5003))
    print("Service running on 0.0.0.0:5003 — press Ctrl+C to stop.")
    await service.join()


if __name__ == "__main__":
    asyncio.run(main())
