"""
router/06_serde_opaque — Caller.

Sends pre-serialised bytes to the service and reads the raw bytes response.
Also shows broadcast_nowait() for fire-and-forget broadcasts.

Run 1_router.py and 2_service.py first.
"""

import json
from daffi import Client, SerdeFormat, TCPTransport

if __name__ == "__main__":
    caller = Client(client_name="opaque-caller", serde=SerdeFormat.OPAQUE)
    conn = caller.connect(TCPTransport("127.0.0.1", 6006))

    rpc = conn.rpc("messages", timeout=5)

    for event_type in ["login", "logout", "purchase"]:
        raw = json.dumps({"type": event_type, "ts": 1713340800}).encode("utf-8")
        response_bytes = rpc.handle_raw(raw)
        response = json.loads(response_bytes)
        print(f"event={event_type!r}  response={response}")

    # broadcast_nowait — broadcast without waiting for results.
    broadcast_nowait = conn.broadcast_nowait("messages")
    broadcast_nowait.handle_raw(json.dumps({"type": "shutdown"}).encode("utf-8"))
    print("broadcast_nowait sent")

    caller.stop()
    print("Done.")
