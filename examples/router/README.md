# Router Examples

Each folder is a self-contained example for **Client → Router → Service**
communication.  The Router forwards calls between callers and services without
either side knowing the other's address.  Run the numbered files in order.

## Table of Contents

| # | Folder | What it shows |
|---|--------|---------------|
| 01 | `01_rpc/` | Basic RPC via Router; several copies of a service take turns |
| 02 | `02_broadcast/` | `broadcast()` and `broadcast_nowait()` — call every copy of a service |
| 03 | `03_bidirectional/` | Two processes calling each other, each with a Service and a Client |
| 04 | `04_serde_pickle/` | PICKLE — dataclasses between caller and service |
| 05 | `05_serde_json/` | JSON — all four call styles |
| 06 | `06_serde_opaque/` | OPAQUE — raw bytes forwarded by the Router |
| 07 | `07_serde_msgpack/` | MSGPACK — compact binary, all four call styles |
| 08 | `08_events/` | `on_member_added` / `on_member_removed` — membership events via Router |
| 09 | `09_wait_for_services/` | `wait_for_services()` before the first call |
| 10 | `10_multitransport/` | One Router on TCP and a Unix socket |
| 11 | `11_service_group/` | `ServiceGroup` — several services of one process on a Router |

## Quick Start

```bash
# Terminal 1 — start the router
python examples/router/01_rpc/1_router.py

# Terminal 2 — start the service
python examples/router/01_rpc/2_service.py

# Terminal 3 — run the caller
python examples/router/01_rpc/3_caller.py
```

## Topology

```
Client ───► Router ─┬─► "calc" (copy 1)
                    ├─► "calc" (copy 2)   rpc: in turn, broadcast: both
                    └─► "users"           a service of its own
```

## API Reference

```python
from daffi import Client, Router, SerdeFormat, Service, TCPTransport

ROUTER = TCPTransport("127.0.0.1", 6000)

# --- Router ---
router = Router()
router.start(ROUTER)

# --- Service: offers methods ---
class CalcService(Service):
    service_name = "calc"        # default: the class name

    def square(self, x: int) -> int:
        return x * x

service = CalcService()
service.connect_to_router(ROUTER)

# --- Client: makes calls ---
caller = Client(client_name="caller", serde=SerdeFormat.JSON)
conn = caller.connect(ROUTER)

conn.rpc("calc", timeout=5).square(4)        # one copy, in turn → 16
conn.rpc_nowait("calc").square(4)            # one copy, do not wait
conn.broadcast("calc", timeout=5).square(4)  # every copy → {copy id: 16, ...}
conn.broadcast_nowait("calc").square(4)      # every copy, do not wait

calc = conn.bind("calc")                     # the same without the name
calc.rpc(timeout=5).square(4)

caller.stop()
```
