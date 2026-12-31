"""
router/01_rpc — Router.

The Router forwards calls between callers and services.  Services connect
to the Router (not directly to callers) so the caller never needs to know
each service's address.

Start first, then run 2_service.py, then 3_caller.py.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("0.0.0.0", 6001))
    print("Router running on 0.0.0.0:6001 — press Ctrl+C to stop.")
    router.join()
