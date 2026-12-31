"""
js/05_broadcast — Router.

Start first, then 2_service.py in several terminals, then open index.html.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    transport = TCPTransport("127.0.0.1", 6020)
    transport.websocket_allowed_origins = ["*"]
    router = Router()
    router.start(transport)
    print("Router on ws://127.0.0.1:6020 — press Ctrl+C to stop.")
    router.join()
