# Router and services

![Distributed communication](../images/distributed_service_arch.png)

The Router topology decouples clients from services. The **Router** only forwards messages; **Services** connect to it and offer their methods; **Clients** call those methods through it.

---

## 1. Start the Router

The Router offers no methods of its own.

```python
from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("127.0.0.1", 6001))
    print("Router running on 127.0.0.1:6001 — press Ctrl+C to stop.")
    router.join()
```

### `Router.start()` options

| Parameter | Type | Description |
|---|---|---|
| `transport` | transport or sequence | Where to listen: one `TCPTransport` or `UnixTransport`, or several. With several, all of them come up or none does. |
| `auth_token` | `str` | Shared secret. Every service and client must send the same token; a peer without it is disconnected before it can call anything. Needs TLS on TCP. Omit to accept any peer. |
| `runtime` | `Runtime` | `THREADS` or `EVENTED` for this process. Default: `THREADS`. See [Native runtime](runtime.md). |


To listen on TCP and a Unix socket together, pass a list of transports, see [Transports](transports.md).

---

## 2. Connect services

`connect_to_router()` offers a service through the Router:

```python
from daffi import Service, TCPTransport

class CalcService(Service):
    service_name = "calc"

    def multiply(self, a: int, b: int) -> int:
        return a * b

if __name__ == "__main__":
    service = CalcService()
    service.connect_to_router(TCPTransport("127.0.0.1", 6001))
    print("Service connected — press Ctrl+C to stop.")
    service.join()
```

It takes the same options as [`start()`](service.md#start-options): `workers`, `serdes`, `auth_token` (the token of the Router) and `runtime`.

If the Router goes away, `join()` tries to reconnect once. It keeps blocking if that works and raises `Disconnected` if it does not.

### Several copies of a service

Run the same program several times to get several **copies** of the service. Nothing needs to be configured: copies have the same service name, and Daffi gives each a generated id.

- `rpc()` calls one copy; the copies take turns (round-robin).
- `broadcast()` calls every copy.

### Several services in one process

Services of one process share one connection to the Router. Each keeps its own name and its own workers. A `ServiceGroup` runs them together:

```python
from daffi import Service, ServiceGroup, TCPTransport

class UserService(Service):
    service_name = "users"

    def get_user(self, user_id: int) -> str:
        return f"user-{user_id}"

health = Service("health")

@health.callback
def ping() -> str:
    return "pong"

group = ServiceGroup(UserService(), health)
group.connect_to_router(TCPTransport("127.0.0.1", 6001))
group.join()
```

See [Several services in one process](service.md#several-services-in-one-process) for the details.

---

## 3. Connect a client

```python
from daffi import Client, TCPTransport

if __name__ == "__main__":
    client = Client()
    conn = client.connect(TCPTransport("127.0.0.1", 6001))

    # One copy of "calc" handles the call.
    result = conn.rpc("calc", timeout=5).multiply(6, 7)
    print(f"multiply(6, 7) = {result}")  # → 42

    client.stop()
```

---

## Processes that serve and call

A service makes no calls and a client serves none. A process that has to do both runs one of each:

```python
from daffi import Client, Service, TCPTransport

ROUTER = TCPTransport("127.0.0.1", 6003)

monitor = Service("monitor")

@monitor.callback
def status() -> str:
    return "node-a is alive"

monitor.connect_to_router(ROUTER)

client = Client()
conn = client.connect(ROUTER)
conn.wait_for_services("greeter")

print(conn.rpc("greeter", timeout=5).greet("node-a"))
```

---

## Broadcast

`broadcast()` calls every running copy of one service and collects the results. In this example each copy answers with its process id, so you can see that all of them were called.

1. Start a Router.

`router.py`:

```python
from daffi import Router, TCPTransport

if __name__ == "__main__":
    router = Router()
    router.start(TCPTransport("127.0.0.1", 6001))
    print("Router running on 127.0.0.1:6001 — press Ctrl+C to stop.")
    router.join()
```

2. Create the service.

`service.py`:

```python
import os

from daffi import Service, TCPTransport

class WorkerService(Service):
    service_name = "worker"

    def get_pid(self) -> int:
        return os.getpid()

if __name__ == "__main__":
    service = WorkerService()
    service.connect_to_router(TCPTransport("127.0.0.1", 6001))
    print(f"Copy with pid {os.getpid()} connected — press Ctrl+C to stop.")
    service.join()
```

3. Create a client.

`client.py`:

```python
from daffi import Client, TCPTransport

if __name__ == "__main__":
    client = Client()
    conn = client.connect(TCPTransport("127.0.0.1", 6001))

    results = conn.broadcast("worker", timeout=5).get_pid()
    for copy_id, result in results.items():
        if isinstance(result, Exception):
            print(f"{copy_id} failed: {result}")
        else:
            print(f"{copy_id}: pid {result}")

    client.stop()
```

4. Run each command in its own terminal, `service.py` in two of them:

```bash
python router.py
python service.py
python service.py
python client.py
```

The client prints one line per copy:

```text
myhost-0x3f9a01c2: pid 41205
myhost-0x81c2d4e7: pid 41212
```

The keys of the result are the generated ids of the copies. Other services are never called, even if they have a method of the same name. If a copy fails, its value is the exception.

To call every copy without waiting for results, use `conn.broadcast_nowait("worker")`.

See [Communication patterns](call-styles.md) for all call styles.

---

## Waiting for services

A client often starts before all services are online. `wait_for_services()` blocks until each named service is offered by at least one process, so the start order does not matter:

```python
conn.wait_for_services("users", "orders", timeout=30)
```

| Parameter | Type | Default | Description |
|---|---|---|---|
| `*services` | `str` | — | One or more service names. |
| `timeout` | `float \| None` | `None` | Seconds to wait before `TimeoutError` is raised. `None` waits forever. |

---
