# Native runtime

Daffi's compiled core supports two connection-handling models, selected with the `runtime` option of `start()`, `connect_to_router()` and `connect()`.

The model only changes how the native core waits for network data. Callbacks, call styles, serialization formats, and the Python API are the same in both models.

!!! note "Not the same as `daffi.aio`"
    [`daffi.aio`](aio.md) is the Python asyncio API. The native runtime decides how the compiled core waits for sockets. The two are independent — `daffi.aio` works with either model.

---

## Runtime modes

| Runtime | Description |
|---|---|
| `threads` | Creates an operating-system thread for each connection. Default runtime. |
| `evented` | Multiplexes connections across a small number of event-loop threads. Uses `epoll` on Linux and `kqueue` on macOS. |

---

## Selecting a runtime

The first `Router`, `Service` or `Client` that starts selects the runtime of its process. Omitting `runtime` selects `threads`. A process cannot mix the two models; conflicting initialization raises `InitializationError`.

```python
from daffi import Runtime, Router, TCPTransport

router = Router()
router.start(TCPTransport("127.0.0.1", 6000), runtime=Runtime.EVENTED)
```

`"threads"` / `"evented"` are also accepted in place of the enum. Check which runtime is active:

```python
from daffi import dfcore

print(dfcore.getRuntime())  # "evented" or "threads"
```

| Option | Values | Default |
|---|---|---|
| `runtime` | `Runtime.THREADS`, `Runtime.EVENTED` (or `"threads"`, `"evented"`) | `threads` |

A process started with `spawn` does not inherit the parent's lock — pass `runtime` into that process too. A child created with `fork` after Daffi has started keeps the runtime the parent already chose.

---

## Event-loop configuration

Use the `DAFFI_EVENT_LOOPS` environment variable to configure the number of event-loop threads.

The default is one loop per CPU, capped at 64.

```bash
DAFFI_EVENT_LOOPS=4 python router.py
```

---

## Choosing a runtime

Use `threads` when:

- Connections may be slow to read large messages or streams. In the evented model a stalled peer can briefly hold up other connections on the same loop.
- Your application primarily uses connections that benefit from independent thread handling.
- Most clients are browsers (WebSocket). WebSocket sessions keep a dedicated thread in both models.

Use `evented` when:

- A Router or Service needs to maintain many simultaneous connections.
- Native thread count is a limiting resource (containers with a low `pids` limit, small memory requests).
- Most connections are idle, such as services waiting for calls.
- One process opens many `Client` connections.
