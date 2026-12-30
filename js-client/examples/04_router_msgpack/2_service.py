"""
js/04_router_msgpack — Python service.

Accepts and returns data via MSGPACK serialisation.
The browser sends msgpack-encoded args; the service receives them as
native Python objects and responds with msgpack-encoded results.

Start 1_router.py first, then this, then open index.html.
"""

from daffi import Service, TCPTransport

service = Service("records")


@service.callback
def summarise(records: list) -> dict:
    """Compute summary stats over a list of {value, label} dicts."""
    values = [r["value"] for r in records if "value" in r]
    total = sum(values)
    result = {
        "count": len(values),
        "total": round(total, 4),
        "avg": round(total / len(values), 4) if values else 0,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
    }
    print(f"[service] summarise({len(records)} records) → {result}")
    return result


@service.callback
def transform(item: dict) -> dict:
    """Normalise a record: lowercase keys, strip whitespace from string values."""
    result = {
        k.lower(): (v.strip() if isinstance(v, str) else v) for k, v in item.items()
    }
    print(f"[service] transform → {result}")
    return result


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6011))
    print("Service connected to router — press Ctrl+C to stop.")
    service.join()
