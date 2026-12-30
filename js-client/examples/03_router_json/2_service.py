"""
js/03_router_json — Python service.

Connects to the Router and exposes callbacks reachable from the
browser via JSON serde.

Start 1_router.py first, then this, then open index.html.
"""

from daffi import Service, TCPTransport

service = Service("text")


@service.callback
def reverse(text: str) -> str:
    result = text[::-1]
    print(f"[service] reverse({text!r}) = {result!r}")
    return result


@service.callback
def word_count(text: str) -> int:
    count = len(text.split())
    print(f"[service] word_count({text!r}) = {count}")
    return count


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6010))
    print("Service connected to router — press Ctrl+C to stop.")
    service.join()
