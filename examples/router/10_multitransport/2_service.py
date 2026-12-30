"""
router/10_multitransport — Service.

Connects to the Router over TCP and exposes multiply().  Callers on the
Router's Unix socket reach this service too.

Start 1_router.py first, then this, then 3_caller.py.
"""

from daffi import Service, TCPTransport

PORT = 6010

service = Service("calc")


@service.callback
def multiply(a: int, b: int) -> int:
    print(f"[service] multiply({a}, {b})")
    return a * b


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", PORT))
    print(f"Service connected over tcp://127.0.0.1:{PORT} — press Ctrl+C to stop.")
    service.join()
