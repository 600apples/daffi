"""
router/02_broadcast — Router.

Start this first, then run 2_service.py in three terminals, then 3_caller.py.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("0.0.0.0", 6002))
    print("Router running on 0.0.0.0:6002 — press Ctrl+C to stop.")
    router.join()
