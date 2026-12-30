"""
router/04_serde_pickle — Router.

Start first, then 2_service.py, then 3_caller.py.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("0.0.0.0", 6004))
    print("Router running on 0.0.0.0:6004 — press Ctrl+C to stop.")
    router.join()
