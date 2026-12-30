"""
js/05_broadcast — Python service.

Run several copies of it, each in its own terminal:

  Terminal 1:  python 2_service.py
  Terminal 2:  python 2_service.py
  Terminal 3:  python 2_service.py

Each copy answers the broadcast.  Start after 1_router.py.
"""

import os
from daffi import Service, TCPTransport

# Tells the running copies of this service apart in the output.
COPY = f"copy-{os.getpid()}"

service = Service("math")


@service.callback
def ping() -> str:
    print(f"[{COPY}] ping!")
    return f"pong from {COPY}"


@service.callback
def square(n: float) -> dict:
    result = {"handled_by": COPY, "input": n, "result": n * n}
    print(f"[{COPY}] square({n}) → {result}")
    return result


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6020))
    print(f"{COPY} of {service.service_name!r} connected — press Ctrl+C to stop.")
    service.join()
