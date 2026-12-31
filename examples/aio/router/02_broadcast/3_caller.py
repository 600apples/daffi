"""
aio/router/02_broadcast — Caller (async).

Calls EVERY running copy of the 'tasks' service.  Other services on the
Router are never called, even if they have a method of the same name.

  broadcast()         — wait for all copies → {generated id of the copy: result}
  broadcast_nowait()  — do not wait, no results

Start 1_router.py and 2_service.py (×3) first.
"""

import asyncio
from daffi.aio import AsyncClient
from daffi import TCPTransport


async def main():
    caller = AsyncClient(client_name="broadcast-caller")
    conn = await caller.connect(TCPTransport("127.0.0.1", 6002))

    results = await conn.broadcast("tasks", timeout=5).process("task-A")
    for name, reply in results.items():
        print(f"  {name}: {reply}")

    await conn.broadcast_nowait("tasks").process("task-B")
    print("  Sent (no reply collected)")

    await caller.stop()
    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
