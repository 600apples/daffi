"""
router/01_rpc — Caller.

Connects to the Router and calls the 'multiply' method of the 'calc' service.
If several copies of the service run, they take turns (round-robin).

Run 1_router.py and 2_service.py first.
"""

from daffi import Client, TCPTransport

if __name__ == "__main__":
    caller = Client(client_name="calc-caller")
    conn = caller.connect(TCPTransport("127.0.0.1", 6001))

    result = conn.rpc("calc", timeout=5).multiply(6, 7)
    print(f"multiply(6, 7) = {result}")

    # bind() saves repeating the service name.
    calc = conn.bind("calc")
    for n in range(1, 4):
        result = calc.rpc(timeout=5).multiply(n, n)
        print(f"multiply({n}, {n}) = {result}")

    caller.stop()
    print("Done.")
