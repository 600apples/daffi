# Serialization

Daffi supports multiple serialization formats, allowing applications to choose between interoperability, readability, flexibility, and performance.

Choose the format of one call with `serde=SerdeFormat.X`, or of all calls of a client with `Client(serde=SerdeFormat.X)`. The result comes back in the same format.

| Format | Description | Typical use case |
|---|---|---|
| `MSGPACK` | Compact binary serialization. Default format. | General-purpose communication |
| `JSON` | Human-readable, JSON-compatible data. | Interoperability and debugging |
| `OPAQUE` | Raw bytes or strings without structured serialization. | High-throughput data transfer |
| `PICKLE` | Python object serialization. | Python-specific object exchange |

---

## Examples

```python
from daffi import Client, SerdeFormat, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 5000))

# MessagePack (default)
result = conn.rpc("calc", timeout=5).add(1, 2)

# JSON
result = conn.rpc("calc", timeout=5, serde=SerdeFormat.JSON).add(1, 2)

# Opaque binary data
result = conn.rpc("files", timeout=5, serde=SerdeFormat.OPAQUE).receive_data(b"...")

# JSON for every call that does not name a format
json_client = Client(serde=SerdeFormat.JSON)
```

---

## Format details

### MSGPACK (default)

Binary MessagePack encoding — more compact than JSON, with the same basic type support (`dict`, `list`, `str`, `int`, `float`, `bool`, `None`). Cross-language. Required dependency of Daffi.

### JSON

Language-agnostic. Works with plain Python types that are JSON-compatible. Prefer JSON when interoperating with non-Python processes or when human-readable payloads help debugging.

### OPAQUE

Passes raw `bytes` or strings through without structured serialization. Use for custom binary protocols, pre-encoded payloads, or streaming large binary chunks. Both `stream()` and `stream_nowait()` default to `OPAQUE`.

### PICKLE

Python-native serialization. Supports arbitrary Python objects — dataclasses, Enums, custom classes — as long as both sides share the same class definitions. Not cross-language.

```python
from dataclasses import dataclass
from daffi import Client, SerdeFormat, TCPTransport

@dataclass
class Order:
    order_id: str
    amount: float

client = Client(serde=SerdeFormat.PICKLE)
conn = client.connect(TCPTransport("127.0.0.1", 5004))

order = Order(order_id="ORD-001", amount=99.95)
result = conn.rpc("orders", timeout=5).process_order(order)
```

---

## Pickle serialization and security

Deserializing untrusted pickle data can execute arbitrary code. Only use it when the sender and transmitted data are trusted.

Daffi provides a receiver-side deserialization policy. By default a service accepts every format, PICKLE included. Pass `serdes=SerdeFormat.SAFE` to refuse it:

```python
from daffi import Service, SerdeFormat, TCPTransport

service = Service("public", callbacks=[add])
service.start(
    TCPTransport("127.0.0.1", 5004),
    serdes=SerdeFormat.SAFE,  # refuses PICKLE
)
```

`connect_to_router()` takes the same option. A request in a format outside `serdes=` is answered with `SerdeNotAllowed` and never decoded.
