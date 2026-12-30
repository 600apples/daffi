"""
js/07_wait_for_services — Router.

Start this first, then 2_service.py, then open index.html.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    transport = TCPTransport("127.0.0.1", 6030)
    transport.websocket_allowed_origins = ["*"]
    router = Router()
    router.start(transport)
    print("Router on ws://127.0.0.1:6030 — press Ctrl+C to stop.")
    router.join()
