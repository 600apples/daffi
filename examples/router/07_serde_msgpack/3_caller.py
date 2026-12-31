"""
router/07_serde_msgpack — Caller.

Demonstrates all four call styles with MSGPACK serialisation:
  rpc()               — one copy of the service, wait for the result
  rpc_nowait()        — one copy, do not wait
  broadcast()         — every copy, wait for all results
  broadcast_nowait()  — every copy, do not wait

Run 1_router.py and 2_service.py first.
"""

import time
from daffi import Client, SerdeFormat, TCPTransport

if __name__ == "__main__":
    caller = Client(client_name="mp-caller", serde=SerdeFormat.MSGPACK)
    conn = caller.connect(TCPTransport("127.0.0.1", 6007))

    record = {"id": 1, "name": "widget", "value": 42}

    # rpc — one copy, wait for the result.
    rpc = conn.rpc("records", timeout=5)
    result = rpc.enrich(record)
    print(f"rpc result: {result}")

    # rpc_nowait — one copy, do not wait.
    rpc_nowait = conn.rpc_nowait("records")
    rpc_nowait.enrich(record)
    print("rpc_nowait sent")

    time.sleep(0.1)

    # broadcast — every copy, collect the results.
    broadcast = conn.broadcast("records", timeout=5)
    all_results = broadcast.enrich(record)
    print(f"broadcast results: {all_results}")

    # broadcast_nowait — every copy, no results.
    broadcast_nowait = conn.broadcast_nowait("records")
    broadcast_nowait.enrich(record)
    print("broadcast_nowait sent")

    caller.stop()
    print("Done.")
