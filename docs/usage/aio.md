# Async interface (`daffi.aio`)

`daffi.aio` is the asyncio version of the Daffi API. It has the same classes with the same arguments; the methods that wait are coroutines, and the event loop is never blocked.

The native runtime (`threads` / `evented`) is independent of `daffi.aio`: both work with it. See [Native runtime](runtime.md).

---

## Quick start

=== "Service (direct)"

    ```python
    # 1_service.py
    import asyncio
    from daffi import TCPTransport
    from daffi.aio import AsyncService

    class CalcService(AsyncService):
        service_name = "calc"

        async def multiply(self, a: int, b: int) -> int:
            return a * b

    async def main():
        service = CalcService()
        await service.start(TCPTransport("127.0.0.1", 6001))
        await service.join()

    if __name__ == "__main__":
        asyncio.run(main())
    ```

    ```python
    # 2_client.py
    import asyncio
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    async def main():
        client = AsyncClient()
        conn = await client.connect(TCPTransport("127.0.0.1", 6001))

        result = await conn.rpc("calc", timeout=5).multiply(6, 7)
        print(result)  # → 42

        await client.stop()

    if __name__ == "__main__":
        asyncio.run(main())
    ```

=== "Router + Service"

    ```python
    # 1_router.py
    import asyncio
    from daffi import TCPTransport
    from daffi.aio import AsyncRouter

    async def main():
        router = AsyncRouter()
        await router.start(TCPTransport("127.0.0.1", 6001))
        await router.join()

    if __name__ == "__main__":
        asyncio.run(main())
    ```

    ```python
    # 2_service.py
    import asyncio
    from daffi import TCPTransport
    from daffi.aio import AsyncService

    calc = AsyncService("calc")

    @calc.callback
    async def multiply(a: int, b: int) -> int:
        return a * b

    async def main():
        await calc.connect_to_router(TCPTransport("127.0.0.1", 6001))
        await calc.join()

    if __name__ == "__main__":
        asyncio.run(main())
    ```

    ```python
    # 3_client.py
    import asyncio
    from daffi import TCPTransport
    from daffi.aio import AsyncClient

    async def main():
        client = AsyncClient()
        conn = await client.connect(TCPTransport("127.0.0.1", 6001))

        result = await conn.rpc("calc", timeout=5).multiply(6, 7)
        print(result)  # → 42

        await client.stop()

    if __name__ == "__main__":
        asyncio.run(main())
    ```

---

## Classes

| Async class | Sync equivalent | Role |
|---|---|---|
| `AsyncService` | `Service` | Offer methods, stand-alone or through a Router. |
| `AsyncServiceGroup` | `ServiceGroup` | Run several services together. |
| `AsyncRouter` | `Router` | Forward the calls of clients to services. |
| `AsyncClient` | `Client` | Connect to a Router or Service and call its methods. |

These methods are coroutines: `start()`, `connect_to_router()`, `connect()`, `join()` and `stop()`. Their options are the same as in the sync interface, see [Direct topology](service.md) and [Router and services](router.md).

---

## Callbacks

A service may offer coroutines and plain functions:

```python
import asyncio
from daffi.aio import AsyncService

class ReportService(AsyncService):
    service_name = "reports"

    async def fetch(self, delay: float) -> str:
        await asyncio.sleep(delay)  # other calls and tasks go on meanwhile
        return "done"

    def compute(self, n: int) -> int:
        return sum(range(n))
```

- `async def` methods run on the event loop.
- Plain `def` methods run on threads of the service, so they do not block the loop.

!!! warning
    A sync `Service` cannot run `async def` methods. Use `AsyncService` for them.

### `workers`

```python
await service.start(TCPTransport("127.0.0.1", 6001), workers=50)
```

| Value | Behaviour |
|---|---|
| `1` (default) | One call at a time. |
| `N` | Up to `N` calls of this service run at the same time. |

With coroutines that mostly wait, a high number costs little. Calls beyond it are queued; once the queue is full, callers get `ServiceOverloaded`.

---

## Calls

All call styles of the [sync interface](call-styles.md) exist, with `await` in front:

| Style | Usage | Returns |
|---|---|---|
| `rpc()` | `await conn.rpc("calc", timeout=5).add(1, 2)` | The result |
| `rpc_nowait()` | `await conn.rpc_nowait("calc").add(1, 2)` | `None` once sent |
| `broadcast()` | `await conn.broadcast("calc", timeout=5).add(1, 2)` | `{copy id: result}` |
| `broadcast_nowait()` | `await conn.broadcast_nowait("calc").add(1, 2)` | `None` once sent |
| `stream()` | `await conn.stream("files").receive_chunk(chunks)` | `None` |
| `stream_nowait()` | `await conn.stream_nowait("files").receive_chunk(chunks)` | `None` once sent |

```python
await conn.wait_for_services("calc", "files", timeout=30)

calc = conn.bind("calc")
await calc.rpc(timeout=5).add(1, 2)
```

Calls still waiting when the client stops raise `Disconnected`, as in the sync interface.

### Many calls at once

```python
results = await asyncio.gather(
    *(conn.rpc("calc", timeout=10).multiply(i, i) for i in range(100))
)
```

One client is enough: its connection carries any number of calls at the same time.

---

## Event handlers

`on_member_added` and `on_member_removed` take plain functions and coroutines. Coroutines run on the event loop. Plain functions run on another thread, so they must not touch asyncio objects directly; use a coroutine for that:

```python
joined = asyncio.Event()
client = AsyncClient()

@client.on_member_added
async def added(name: str) -> None:
    joined.set()
```

See [Event handlers](events.md).
