"""
router/03_bidirectional — Router.

Two processes call each other through the same Router.  Each one runs a
Service, which exposes its callbacks, and a Client, which makes its calls.

Start first, then 2_node_b.py, then 3_node_a.py.
"""

from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("0.0.0.0", 6003))
    print("Router running on 0.0.0.0:6003 — press Ctrl+C to stop.")
    router.join()
