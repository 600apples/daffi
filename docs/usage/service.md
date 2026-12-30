# Direct topology (Service)

![Direct communication](../images/direct_communication.png)

!!! note "One role each"
    A `Service` offers methods and makes no calls; a `Client` makes calls and offers nothing. The same service can also serve through a Router: call `connect_to_router()` instead of `start()`, see [Router and services](router.md).

---

## Service

Inherit from `Service`. Every public method can be called by clients:

```python
from daffi import Service, TCPTransport

class CalcService(Service):
    service_name = "calc"  # Without this it would be "CalcService".

    def add(self, a: int, b: int) -> int:
        return a + b

    def greet(self, name: str) -> str:
        return f"Hello, {name}!"

if __name__ == "__main__":
    service = CalcService()
    service.start(TCPTransport("127.0.0.1", 5001))
    print("Service running — press Ctrl+C to stop.")
    service.join()
```

Or make a service of plain functions:

```python
from daffi import Service, TCPTransport

calc = Service("calc")

@calc.callback
def add(a: int, b: int) -> int:
    return a + b

if __name__ == "__main__":
    calc.start(TCPTransport("127.0.0.1", 5001))
    calc.join()
```

What exactly a service offers, and how to give it state: [Callbacks and concurrency](callbacks.md).

### `Service(service_name=None, callbacks=())`

| Parameter | Type | Description |
|---|---|---|
| `service_name` | `str` | The name clients call the service by. Required for a service made of functions. A subclass uses its `service_name` attribute, or else its class name. |
| `callbacks` | iterable of functions | Functions to offer. The same as decorating each with `@service.callback`. |

### `start()` options

```python
service.start(TCPTransport("127.0.0.1", 5001), workers=4)
```

| Parameter | Type | Description |
|---|---|---|
| `transport` | transport or sequence | Where to listen: one `TCPTransport` or `UnixTransport`, or several. With several, all of them come up or none does. See [Transports](transports.md). |
| `workers` | `int` | How many calls of this service run at a time. Default: `1`, one after another. See [Concurrent calls](callbacks.md#concurrent-calls). |
| `serdes` | `SerdeFormat` | Which formats are accepted in requests. Default: all. Pass `SerdeFormat.SAFE` to refuse PICKLE. See [Serialization](serialization.md). |
| `auth_token` | `str` | Shared secret every client must send. Needs TLS on TCP. Omit to accept any client. |
| `runtime` | `Runtime` | `THREADS` or `EVENTED` for this process. Default: `THREADS`. See [Native runtime](runtime.md). |

### `Service` methods

| Method | Description |
|---|---|
| `start(transport, ...)` | Stand alone: listen on `transport`. |
| `connect_to_router(transport, ...)` | Serve through the Router at `transport`. Takes the same options. See [Router and services](router.md). |
| `callback(func)` | Decorator: offer a function from this service. |
| `on_member_added(func)`, `on_member_removed(func)` | Decorators: be told when a peer joins or leaves. See [Event handlers](events.md). |
| `join()` | Block until the service is stopped, for example by Ctrl+C. |
| `stop()` | Stop serving. The service can then be started or connected again. |

---

## Client

```python
from daffi import Client, TCPTransport

if __name__ == "__main__":
    client = Client()
    conn = client.connect(TCPTransport("127.0.0.1", 5001))

    result = conn.rpc("calc", timeout=5).add(3, 4)
    print(f"add(3, 4) = {result}")  # → 7

    conn.rpc_nowait("calc").greet("world")

    client.stop()
```

### `Client(client_name=None, serde=None)`

| Parameter | Type | Description |
|---|---|---|
| `client_name` | `str` | Name of this client among its peers. Generated if omitted. Must be unique: a newer connection with the same name takes the place of the older one, whose calls then raise `Evicted`. |
| `serde` | `SerdeFormat` | Format of every call that does not name its own. By default calls use MSGPACK and streams OPAQUE. |

### `connect()` options

| Parameter | Type | Description |
|---|---|---|
| `transport` | `TCPTransport` or `UnixTransport` | The one address to connect to. |
| `auth_token` | `str` | The token of a server started with `auth_token=`. |
| `runtime` | `Runtime` | `THREADS` or `EVENTED` for this process. Default: `THREADS`. |

`connect()` returns the connection that makes the calls. All call styles and their options: [Communication patterns](call-styles.md).

---

## Several services in one process

Services started on the same address share it. Each keeps its own name and its own workers, so a busy service does not hold up another. A `ServiceGroup` starts, joins and stops them together:

```python
from daffi import Service, ServiceGroup, TCPTransport

class UserService(Service):
    service_name = "users"

    def get_user(self, user_id: int) -> str:
        return f"user-{user_id}"

class OrderService(Service):
    service_name = "orders"

    def place_order(self, item: str) -> str:
        return f"ordered {item}"

group = ServiceGroup(UserService(), OrderService())
group.start(TCPTransport("127.0.0.1", 5000), workers=4)  # four for each service
group.join()
```

From client process:

```python
## .... client initialization
conn.rpc("users").get_user(1)
conn.rpc("orders").place_order("book")
```

| Method | Description |
|---|---|
| `start(transport, ...)` | Start all services, or none if that fails. Same options as `Service.start()`. |
| `connect_to_router(transport, ...)` | Connect all services to a Router, or none if that fails. |
| `join()` | Block until they are stopped. |
| `stop()` | Stop all of them. |

