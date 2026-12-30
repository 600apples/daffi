"""
router/01_rpc — Service.

A service offers its public methods to clients.  Here it connects to the
Router, and clients of the Router can call it.

Start 1_router.py first, then this, then 3_caller.py.  Run this in several
terminals to see the copies take turns.
"""

from daffi import Service, TCPTransport


class CalcService(Service):
    service_name = "calc"  # Without this it would be "CalcService".

    def multiply(self, a: int, b: int) -> int:
        print(f"[service] multiply({a}, {b})")
        return a * b


if __name__ == "__main__":
    service = CalcService()
    service.connect_to_router(TCPTransport("127.0.0.1", 6001))
    print("Service connected to router — press Ctrl+C to stop.")
    service.join()
