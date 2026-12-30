"""
router/05_serde_json — Service.

Accepts plain dict payloads via JSON serialisation and returns a dict.

Start 1_router.py first, then this, then 3_caller.py.
"""

import os
from daffi import Service, TCPTransport

# Tells the running copies of this service apart in the output.
COPY = f"copy-{os.getpid()}"

service = Service("stats")


@service.callback
def compute_stats(data: dict) -> dict:
    values = data.get("values", [])
    if not values:
        return {"count": 0, "sum": 0, "avg": 0}
    total = sum(values)
    result = {"count": len(values), "sum": total, "avg": round(total / len(values), 4)}
    print(f"[{COPY}] compute_stats → {result}")
    return result


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6005))
    print(f"Service {service.service_name!r} connected — press Ctrl+C to stop.")
    service.join()
