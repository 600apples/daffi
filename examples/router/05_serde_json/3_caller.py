"""
router/05_serde_json — Caller.

Shows all four call styles with JSON serialisation:
  rpc()               — one copy of the service, wait for the result
  rpc_nowait()        — one copy, do not wait
  broadcast()         — every copy, wait for all results
  broadcast_nowait()  — every copy, do not wait

Run 1_router.py and 2_service.py first.
"""

import time
from daffi import Client, SerdeFormat, TCPTransport

BATCH = {"values": [10, 20, 30, 40, 50]}

if __name__ == "__main__":
    caller = Client(client_name="json-caller", serde=SerdeFormat.JSON)
    conn = caller.connect(TCPTransport("127.0.0.1", 6005))

    # rpc — one copy, wait for the result.
    rpc = conn.rpc("stats", timeout=5)
    stats = rpc.compute_stats(BATCH)
    print(f"rpc result: {stats}")

    # rpc_nowait — one copy, do not wait.
    rpc_nowait = conn.rpc_nowait("stats")
    rpc_nowait.compute_stats(BATCH)
    print("rpc_nowait sent")

    time.sleep(0.1)

    # broadcast — every copy, collect the results.
    broadcast = conn.broadcast("stats", timeout=5)
    all_stats = broadcast.compute_stats(BATCH)
    print(f"broadcast results: {all_stats}")

    # broadcast_nowait — every copy, no results.
    broadcast_nowait = conn.broadcast_nowait("stats")
    broadcast_nowait.compute_stats(BATCH)
    print("broadcast_nowait sent")

    caller.stop()
    print("Done.")
