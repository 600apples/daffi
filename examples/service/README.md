# Service Examples

Each folder is a self-contained example demonstrating a specific daffi feature
for direct **Client → Service** communication.  Run the numbered files in order.

## Table of Contents

| # | Folder | What it shows |
|---|--------|---------------|
| 01 | `01_rpc/` | Basic blocking RPC call |
| 03 | `03_class_service/` | A service class with state, and `@local` |
| 04 | `04_serde_pickle/` | PICKLE — Python dataclasses and Enums |
| 05 | `05_serde_json/` | JSON — language-agnostic plain dicts |
| 06 | `06_serde_opaque/` | OPAQUE — raw bytes, zero-copy |
| 07 | `07_serde_msgpack/` | MSGPACK — compact binary encoding |
| 08 | `08_unix_socket/` | Unix domain socket transport |
| 09 | `09_events/` | `on_member_added` / `on_member_removed` — connect/disconnect events |
| 10 | `10_stream/` | Generator streaming with `stream()` / `stream_nowait()` |
| 11 | `11_multitransport/` | One Service on TCP and a Unix socket |
| 12 | `12_service_group/` | `ServiceGroup` — several services on one endpoint |

## Quick Start

```bash
# Terminal 1 — start the service
python examples/service/01_rpc/1_service.py

# Terminal 2 — run the client
python examples/service/01_rpc/2_client.py
```

## Serialisation Format Comparison

| Format | Types supported | Cross-language | Requires extra |
|--------|----------------|----------------|----------------|
| `PICKLE` | Any Python object (refuse with `serdes=SerdeFormat.SAFE`) | No | — |
| `JSON` | dict, list, str, int, float, bool, None | Yes | — |
| `OPAQUE` | `bytes` or `str` (pass-through) | Yes | — |
| `MSGPACK` | Same as JSON (binary) | Yes | included |

## API Reference

```python
from daffi import Client, SerdeFormat, Service, TCPTransport, local

# --- Service side: a class ---
class CalcService(Service):
    service_name = "calc"        # default: the class name

    def square(self, x: int) -> int:
        return x * x

    @local
    def internal(self): ...      # not offered to clients

service = CalcService()
service.start(TCPTransport("127.0.0.1", 5000))
service.join()

# --- or functions ---
health = Service("health")       # or: Service("health", callbacks=[ping])

@health.callback
def ping() -> str:
    return "pong"

# --- Client side ---
client = Client(client_name="my-client", serde=SerdeFormat.JSON)
conn = client.connect(TCPTransport("127.0.0.1", 5000))

conn.rpc("calc", timeout=5).square(4)        # wait for the result → 16
conn.rpc_nowait("calc").square(4)            # do not wait
conn.stream("files").receive_chunk(chunks)   # a generator, chunk by chunk

calc = conn.bind("calc")                     # the same without the name
calc.rpc(timeout=5).square(4)

client.stop()
```
