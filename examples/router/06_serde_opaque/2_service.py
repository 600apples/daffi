"""
router/06_serde_opaque — Service.

Receives raw bytes via OPAQUE serialisation, parses them as JSON,
and returns the processed result as raw bytes.

Start 1_router.py first, then this, then 3_caller.py.
"""

import json
import os
from daffi import Service, TCPTransport

# Tells the running copies of this service apart in the output.
COPY = f"copy-{os.getpid()}"

service = Service("messages")


@service.callback
def handle_raw(payload: bytes) -> bytes:
    data = json.loads(payload)
    print(f"[{COPY}] handle_raw: type={data.get('type')!r}")
    response = {"status": "ok", "handled_by": COPY, "echo": data.get("type")}
    return json.dumps(response).encode("utf-8")


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6006))
    print(f"Service {service.service_name!r} connected — press Ctrl+C to stop.")
    service.join()
