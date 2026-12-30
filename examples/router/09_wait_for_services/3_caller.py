"""
router/09_wait_for_services — Caller.

Demonstrates conn.wait_for_services(): the caller connects to the Router and
blocks until the required service(s) are offered by a connected node before issuing
any RPC call.  This lets you start the caller and the service in any order
without sprinkling manual sleep() calls or error-retry loops throughout your
code.

Start 1_router.py first.  Then start this script and 2_service.py in any
order — the caller will wait automatically.
"""

from daffi import Client, TCPTransport

if __name__ == "__main__":
    caller = Client(client_name="calc-caller")
    conn = caller.connect(TCPTransport("127.0.0.1", 6009))

    print("Connected to router.  Waiting for 'calc' to come online…")

    # Block here until the service has connected.
    # Pass timeout=<seconds> to raise TimeoutError if it never arrives.
    conn.wait_for_services("calc")

    print("'calc' is online — issuing RPC calls.")

    for n in range(1, 6):
        result = conn.rpc("calc", timeout=10).process(n)
        print(f"  process({n}) = {result}")

    caller.stop()
    print("Done.")
