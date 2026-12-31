"""
router/09_wait_for_services — Service.

Exposes a slow `process` callback that the caller waits to become available
before invoking.

Start after 1_router.py.  The caller (3_caller.py) blocks in
wait_for_services() until this service has registered itself, so the startup
order of 2_service.py and 3_caller.py does not matter.
"""

import time
from daffi import Service, TCPTransport

service = Service("calc")


@service.callback
def process(value: int) -> dict:
    time.sleep(0.1)  # simulate work
    result = value**2
    print(f"[service] process({value}) = {result}")
    return {"input": value, "result": result}


if __name__ == "__main__":
    service.connect_to_router(TCPTransport("127.0.0.1", 6009))
    print("Service connected — press Ctrl+C to stop.")
    service.join()
