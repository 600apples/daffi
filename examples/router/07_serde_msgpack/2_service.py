"""
router/07_serde_msgpack — Service.

Accepts dict payloads via MSGPACK serialisation.

Start 1_router.py first, then this, then 3_caller.py.
"""

import os
from daffi import Service, TCPTransport

# Tells the running copies of this service apart in the output.
COPY = f"copy-{os.getpid()}"

service = Service("records")


@service.callback
def enrich(record: dict) -> dict:
    record = dict(record)
    record["handled_by"] = COPY
    record["processed"] = True
    print(f"[{COPY}] enrich: {record}")
    return record


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6007))
    print(f"Service {service.service_name!r} connected — press Ctrl+C to stop.")
    service.join()
