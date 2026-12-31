"""
router/02_broadcast — Service.

Run three copies of the same service, each in its own terminal:

  Terminal 1:  python 2_service.py
  Terminal 2:  python 2_service.py
  Terminal 3:  python 2_service.py

Start 1_router.py first, then the copies, then 3_caller.py.
"""

import random

from daffi import Service, TCPTransport

TAG = random.choice(["🔵", "🟢", "🟡", "🔴", "🟣", "🟠"])

service = Service("tasks")


@service.callback
def process(item: str) -> str:
    return TAG


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6002))
    print(f"{TAG}  service connected — press Ctrl+C to stop.")
    service.join()
