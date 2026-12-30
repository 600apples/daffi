"""
``daffi.aio`` — asyncio interface for daffi.

Import async node classes from here::

    from daffi.aio import AsyncClient, AsyncService, AsyncServiceGroup, AsyncRouter
    from daffi import TCPTransport, UnixTransport


All classes take the same arguments as their sync counterparts in
:mod:`daffi`.  The difference is that lifecycle methods (``start``,
``connect_to_router``, ``connect``, ``join``, ``stop``) and all RPC call
styles are coroutines::

    async def main():
        client = AsyncClient(client_name="caller")
        conn = await client.connect(TCPTransport("127.0.0.1", 6000))

        result = await conn.rpc("calc", timeout=5).multiply(6, 7)
        results = await conn.broadcast("calc").multiply(6, 7)  # {node: result}

        await client.join()

The Zig native layer is **unchanged** — it still communicates via OS
file-descriptors that asyncio monitors with ``loop.add_reader()``.
"""

from daffi.aio.app import (
    AsyncClient,
    AsyncRouter,
)
from daffi.aio._service import AsyncService, AsyncServiceGroup

__all__ = ["AsyncClient", "AsyncService", "AsyncServiceGroup", "AsyncRouter"]
