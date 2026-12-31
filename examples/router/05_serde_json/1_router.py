"""
router/05_serde_json — Router.

Start first, then 2_service.py, then 3_caller.py.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("0.0.0.0", 6005))
    print("Router running on 0.0.0.0:6005 — press Ctrl+C to stop.")
    router.join()
