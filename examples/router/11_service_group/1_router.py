"""
router/11_service_group — Router.

Start first, then run 2_services.py, then 3_caller.py.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("127.0.0.1", 6011))
    print("Router running on 127.0.0.1:6011 — press Ctrl+C to stop.")
    router.join()
