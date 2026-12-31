"""
service/01_rpc — Service side.

The simplest daffi pattern: a class that inherits from Service.  Its public
methods can be called by clients as "<service_name>.<method>".

Run first, then run 2_client.py.
"""

from daffi import Service, TCPTransport


class CalcService(Service):
    service_name = "calc"  # Without this it would be "CalcService".

    def add(self, a: int, b: int) -> int:
        print(f"[service] add({a}, {b})")
        return a + b


if __name__ == "__main__":
    service = CalcService()
    service.start(TCPTransport("0.0.0.0", 5001))
    print("Service running on 0.0.0.0:5001 — press Ctrl+C to stop.")
    service.join()
