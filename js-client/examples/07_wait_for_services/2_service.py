"""
js/07_wait_for_services — Python service.

Exposes callbacks reachable from the browser via JSON.  The browser calls
waitForServices('calc') before issuing any RPC so the startup order of
this script and the browser page does not matter.

Start after 1_router.py.
"""

import time
from daffi import Service, TCPTransport

service = Service("calc")


@service.callback
def process(value: int) -> dict:
    time.sleep(0.05)  # simulate work
    result = value**2
    print(f"[calc] process({value}) = {result}")
    return {"input": value, "result": result}


@service.callback
def ping() -> str:
    print("[calc] ping()")
    return "pong from calc"


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6030))
    print("Service connected to router — press Ctrl+C to stop.")
    service.join()
