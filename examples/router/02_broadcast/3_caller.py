"""
router/02_broadcast — Caller.

Calls EVERY running copy of the 'tasks' service.  Other services on the
Router are never called, even if they have a method of the same name.

  broadcast()         — wait for all copies → {generated id of the copy: result}
  broadcast_nowait()  — do not wait, no results

Start 1_router.py and 2_service.py (×3) first.
"""

from daffi import Client, TCPTransport

if __name__ == "__main__":
    caller = Client(client_name="broadcast-caller")
    conn = caller.connect(TCPTransport("127.0.0.1", 6002))

    results = conn.broadcast("tasks", timeout=5).process("task-A")
    for name, reply in results.items():
        print(f"  {name}: {reply}")

    conn.broadcast_nowait("tasks").process("task-B")
    print("  Sent (no reply collected)")

    caller.stop()
    print("\nDone.")
