"""
router/10_multitransport — Caller.

Connects to the same Router over the Unix socket and calls the service that
joined over TCP.

Start 1_router.py and 2_service.py first.
"""

from daffi import Client, UnixTransport

SOCK = "/tmp/daffi_router.sock"


if __name__ == "__main__":
    caller = Client(client_name="calc-caller")
    conn = caller.connect(UnixTransport(SOCK))
    conn.wait_for_services("calc", timeout=20)

    result = conn.rpc("calc", timeout=5).multiply(6, 7)
    print(f"multiply(6, 7) via unix socket = {result}")

    caller.stop()
    print("Done.")
