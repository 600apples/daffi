# Communication patterns

`client.connect()` returns the connection that makes calls:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 6000))
```

Every call names the service first. The method is then called on what that returns:

```python
conn.rpc("users", timeout=5).get_user(1)
#                 │          │              └ method and its arguments
#                 │          └ options of the call
#                 └ service
```

All call styles work the same with a stand-alone Service and through a Router.

---

## Call and wait — `rpc()`

Call one running copy of a service and return the result.

```python
result = conn.rpc("calc", timeout=5).add(1, 2)
```

If several copies run behind a Router, they take turns (round-robin).

| Option | Type | Default | Description |
|---|---|---|---|
| `timeout` | `float \| None` | `None` | Seconds to wait for the result. `None` waits forever. |
| `serde` | `SerdeFormat` | `MSGPACK` | Serialization format. |

Errors:

| Exception | When |
|---|---|
| `CallTimeout` | No result within `timeout`. Also a `TimeoutError`. |
| `RemoteCallError` | The method raised. The name and message of the original error are kept. |
| `TransmissionFailure` | No connected process offers this service or method. |
| `Disconnected` | The connection was lost. |

They are in `daffi.exceptions`.

---

## Call without waiting — `rpc_nowait()`

Like `rpc()`, but returns nothing and does not wait. Errors in the method are not reported to the caller.

```python
conn.rpc_nowait("audit").log_visit(1)
```

| Option | Type | Default | Description |
|---|---|---|---|
| `serde` | `SerdeFormat` | `MSGPACK` | Serialization format. |

---

## Call every copy — `broadcast()`

Call every running copy of one service and collect the results.

```python
results = conn.broadcast("users", timeout=5).get_count()
# → {"myhost-0x3f9a01c2": 3, "myhost-0x81c2d4e7": 5}
```

- The keys are the generated ids of the copies.
- If a copy fails, its value is the exception.
- Other services are never called, even if they have a method of the same name.
- With a stand-alone service the dict has one entry.

| Option | Type | Default | Description |
|---|---|---|---|
| `timeout` | `float \| None` | `None` | Seconds to wait for each copy. |
| `serde` | `SerdeFormat` | `MSGPACK` | Serialization format. |

---

## Call every copy without waiting — `broadcast_nowait()`

```python
conn.broadcast_nowait("users").clear_cache()
```

| Option | Type | Default | Description |
|---|---|---|---|
| `serde` | `SerdeFormat` | `MSGPACK` | Serialization format. |

---

## Streaming — `stream()`

Send an iterable chunk by chunk. The method is called once per chunk, and the next chunk is sent when the last one was handled, so a slow service slows the sender down.

```python
from daffi import Service

files = Service("files")

@files.callback
def receive_chunk(data: bytes) -> None:
    ...
```

```python
def chunk_source(path: str, size: int = 65536):
    with open(path, "rb") as f:
        while chunk := f.read(size):
            yield chunk

conn.stream("files").receive_chunk(chunk_source("large.bin"))
```

All chunks of one stream go to the same copy of the service. The return values of the method are discarded.

| Option | Type | Default | Description |
|---|---|---|---|
| `timeout` | `float \| None` | `None` | Seconds to wait for each chunk to be handled. |
| `serde` | `SerdeFormat` | `OPAQUE` | Serialization format of each chunk. |

---

## Streaming without waiting — `stream_nowait()`

Like `stream()`, but the chunks are sent without waiting for them to be handled.

```python
conn.stream_nowait("files").receive_chunk(chunk_source("large.bin"))
```

| Option | Type | Default | Description |
|---|---|---|---|
| `serde` | `SerdeFormat` | `OPAQUE` | Serialization format of each chunk. |

---

## Without repeating the name — `bind()`

`bind()` gives the same calls for one service. Name the service once, then leave it out of every call:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 6000))

users = conn.bind("users")

# Same as conn.rpc("users", timeout=5).get_user(1)
user = users.rpc(timeout=5).get_user(1)
print(user)

# Same as conn.rpc_nowait("users").log_visit(1)
users.rpc_nowait().log_visit(1)

# Same as conn.broadcast("users", timeout=5).get_count()
counts = users.broadcast(timeout=5).get_count()
print(counts)

client.stop()
```
