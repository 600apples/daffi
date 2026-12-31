# Daffi

### High-performance RPC for Python.

[![Performance](https://img.shields.io/badge/Performance-Native%20Core-blue)](#)
[![Transports](https://img.shields.io/badge/Transports-TCP%20%7C%20Unix-green)](#)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Daffi is a lightweight, high-performance inter-process communication framework powered by a compiled native core.
Connect Python applications, distribute workloads, and exchange data with exceptional speed and minimal overhead.

**📖 Full documentation: [https://600apples.github.io/daffi/](https://600apples.github.io/daffi/)**

---

## Why Daffi?

- **Simple remote calls** — Invoke remote functions through familiar Python interfaces.
- **Multiple communication patterns** — Support RPC, broadcast, and streaming.
- **Native runtime** — Choose between threaded and event-driven connection handling.
- **Efficient data transfer** — Exchange large binary payloads with minimal overhead.
- **High-performance execution** — Deliver exceptional throughput and minimal latency, outperforming conventional Python RPC solutions.

---

## Architecture

Daffi supports two primary communication topologies: direct communication between a Client and a Service,
and distributed communication through a Router.

#### Core components

| Component | Description                                                                              |
|-----------|------------------------------------------------------------------------------------------|
| `Service` | Offers methods under a service name, stand-alone or through a Router. It makes no calls. |
| `Router`  | Forwards the calls of clients to services. It runs no methods itself.                    |
| `Client`  | Connects to a Service or a Router and makes calls.                                       |

#### Direct communication

In a direct connection, a Client communicates with a Service.

![Direct communication](https://raw.githubusercontent.com/600apples/daffi/main/docs/images/direct_communication.png)

- The Service offers methods.
- The Client calls those methods remotely.
- Many Clients can connect to the same Service at once.
- Several services of one process can share one address.

#### Distributed communication

A Router connects any number of Clients with any number of Services.

![Distributed communication](https://raw.githubusercontent.com/600apples/daffi/main/docs/images/distributed_service_arch.png)

- Services connect to the Router and offer their methods through it.
- Clients call those methods through the Router.
- Several processes can run a copy of the same service.
- `rpc()` calls one copy; the copies take turns (round-robin).
- `broadcast()` calls every copy.

A process that has to do both runs a `Service` and a `Client`.

See [Architecture](https://600apples.github.io/daffi/architecture/) for the details.

---

## Installation

```bash
pip install daffi
```

Requires Python 3.10 or newer. Linux and macOS are supported.

## Quick start — direct communication

1. Create a `Service`. Every public method of the class can be called remotely.

`service.py`:

```python
from daffi import Service, TCPTransport

class CalcService(Service):
    service_name = "calc"

    def add(self, a: float, b: float) -> float:
        return a + b

    def greet(self, name: str) -> str:
        return f"Hello, {name}!"

service = CalcService()
service.start(TCPTransport("127.0.0.1", 5000))
service.join()  # block until Ctrl+C or service.stop()
```

2. Connect a `Client` and name the service in each call.

`client.py`:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 5000))

result = conn.rpc("calc").add(1, 2)         # → 3
greeting = conn.rpc("calc").greet("Alice")  # → "Hello, Alice!"

client.stop()
```

3. Run the example.

Start the service first:

```bash
python service.py
```

Then, in another terminal:

```bash
python client.py
```

## Distributed architecture — Router and Services

1. Start a `Router`.

`router.py`:

```python
from daffi import Router, TCPTransport

router = Router()
router.start(TCPTransport("127.0.0.1", 6000))
router.join()
```

2. Connect a service to the Router. A service can also be made of plain functions.

`service.py`:

```python
from daffi import Service, TCPTransport

tasks = Service("tasks")

@tasks.callback
def process(task: str) -> str:
    return f"done: {task}"

tasks.connect_to_router(TCPTransport("127.0.0.1", 6000))
tasks.join()  # block until Ctrl+C
```

3. Create a client.

`caller.py`:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 6000))

# One running copy of the service; several copies take turns.
result = conn.rpc("tasks").process("job-42")

# Every running copy of the service: {copy id: result}
all_results = conn.broadcast("tasks").process("job-43")

client.stop()
```

Start `service.py` in several terminals to run several copies.

### Several services in one process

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
group.start(TCPTransport("127.0.0.1", 5000))
group.join()
```

The same group can serve through a Router with `group.connect_to_router(...)`.

From the client process:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 5000))

conn.rpc("users").get_user(1)
conn.rpc("orders").place_order("book")

client.stop()
```

See [Several services in one process](https://600apples.github.io/daffi/usage/service/#several-services-in-one-process).

---

## Communication patterns

`client.connect()` returns the connection that makes calls:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 6000))
```

Every call names the service first. The method is then called on what that returns:

```python
conn.rpc("users", timeout=5).get_user(1)
#                 │          │              └ method and its arguments
#                 │          └ options of the call
#                 └ service
```

All call styles work the same with a stand-alone Service and through a Router.

### Call and wait — `rpc()`

Call one running copy of a service and return the result.

```python
result = conn.rpc("calc", timeout=5).add(1, 2)
```

If several copies run behind a Router, they take turns (round-robin).

If a call fails, it raises an exception from `daffi.exceptions`: `CallTimeout` when there is no result within `timeout`, `RemoteCallError` when the method raised, `TransmissionFailure` when no connected process offers this service or method, and `Disconnected` when the connection was lost.

### Call without waiting — `rpc_nowait()`

Like `rpc()`, but returns nothing and does not wait. Errors in the method are not reported to the caller.

```python
conn.rpc_nowait("audit").log_visit(1)
```

### Call every copy — `broadcast()`

Call every running copy of one service and collect the results.

```python
results = conn.broadcast("users", timeout=5).get_count()
# → {"myhost-0x3f9a01c2": 3, "myhost-0x81c2d4e7": 5}
```

- The keys are the generated ids of the copies.
- If a copy fails, its value is the exception.
- Other services are never called, even if they have a method of the same name.
- With a stand-alone service the dict has one entry.

### Call every copy without waiting — `broadcast_nowait()`

```python
conn.broadcast_nowait("users").clear_cache()
```

### Streaming — `stream()`

Send an iterable chunk by chunk. The method is called once per chunk, and the next chunk is sent when the last one was handled, so a slow service slows the sender down.

```python
def chunk_source(path: str, size: int = 65536):
    with open(path, "rb") as f:
        while chunk := f.read(size):
            yield chunk

conn.stream("files").receive_chunk(chunk_source("large.bin"))
```

All chunks of one stream go to the same copy of the service. By default each chunk is sent as `OPAQUE`.

### Streaming without waiting — `stream_nowait()`

Like `stream()`, but the chunks are sent without waiting for them to be handled.

```python
conn.stream_nowait("files").receive_chunk(chunk_source("large.bin"))
```

### Without repeating the name — `bind()`

`bind()` gives the same calls for one service. Name the service once, then leave it out of every call:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 6000))

users = conn.bind("users")

# Same as conn.rpc("users", timeout=5).get_user(1)
user = users.rpc(timeout=5).get_user(1)
print(user)

# Same as conn.rpc_nowait("users").log_visit(1)
users.rpc_nowait().log_visit(1)

# Same as conn.broadcast("users", timeout=5).get_count()
counts = users.broadcast(timeout=5).get_count()
print(counts)

client.stop()
```

### Waiting for services

A client often starts before all services are online. `wait_for_services()` blocks until each named service is offered by at least one process, so the start order does not matter:

```python
conn.wait_for_services("users", "orders", timeout=30)
```

See [Communication patterns](https://600apples.github.io/daffi/usage/call-styles/) for all options.

---

## Serialization

Daffi supports multiple serialization formats, allowing applications to choose between
interoperability, readability, flexibility, and performance.

Choose the format of one call with `serde=SerdeFormat.X`, or of all calls of a client with `Client(serde=SerdeFormat.X)`. The result comes back in the same format.

| Format    | Description                                            | Typical use case                |
|-----------|--------------------------------------------------------|---------------------------------|
| `MSGPACK` | Compact binary serialization. Default format.          | General-purpose communication   |
| `JSON`    | Human-readable, JSON-compatible data.                  | Interoperability and debugging  |
| `OPAQUE`  | Raw bytes or strings without structured serialization. | High-throughput data transfer   |
| `PICKLE`  | Python object serialization.                           | Python-specific object exchange |

### Examples

```python
from daffi import Client, SerdeFormat, TCPTransport

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 5000))

# MessagePack (default)
result = conn.rpc("calc", timeout=5).add(1, 2)

# JSON
result = conn.rpc("calc", timeout=5, serde=SerdeFormat.JSON).add(1, 2)

# Opaque binary data
result = conn.rpc("files", timeout=5, serde=SerdeFormat.OPAQUE).receive_data(b"...")

# JSON for every call that does not name a format
json_client = Client(serde=SerdeFormat.JSON)
```

Both `stream()` and `stream_nowait()` default to `OPAQUE`.

### Pickle serialization and security

Deserializing untrusted pickle data can execute arbitrary code.
Only use it when the sender and transmitted data are trusted.

By default a service accepts every format, PICKLE included. Pass `serdes=SerdeFormat.SAFE` to refuse it:

```python
from daffi import Service, SerdeFormat, TCPTransport

service = Service("public", callbacks=[add])
service.start(
    TCPTransport("127.0.0.1", 5004),
    serdes=SerdeFormat.SAFE,  # refuses PICKLE
)
```

`connect_to_router()` takes the same option. A request in a format outside `serdes=` is answered with `SerdeNotAllowed` and never decoded.

---

## Callbacks and concurrency

Callbacks are the methods and functions that a `Service` offers to remote callers. Clients call them as `conn.rpc("<service_name>").<method>(...)`.

Only a `Service` offers callbacks. A `Client` only calls them.

### A class

Inherit from `Service`. Every public method is offered:

```python
from daffi import Service, TCPTransport, local

class TextService(Service):
    service_name = "text"

    def __init__(self, language: str) -> None:
        self._language = language

    def upper(self, text: str) -> str:
        return text.upper()

    @local
    def reset(self) -> None:
        """Not offered: only callable in this process."""
        ...

service = TextService("en")
service.start(TCPTransport("127.0.0.1", 5003))
```

**Not offered are:**

- names that start with `_`
- methods marked `@local`
- class methods
- the names `Service` defines itself, such as `start`, `stop` and `join`
- `on_client_connect` and `on_client_disconnect`, see [Event handlers](https://600apples.github.io/daffi/usage/events/)

### Functions

A service can also be made of functions:

```python
from daffi import Service

def get_user(user_id: int) -> str:
    return f"user-{user_id}"

users = Service("users", callbacks=[get_user])

@users.callback
def delete_user(user_id: int) -> bool:
    return True
```

If a callback raises, the caller gets a `RemoteCallError` with the name and message of the original exception. The service keeps running.

### Concurrent calls

By default a service runs its calls one after another. Pass `workers` to run several at a time:

```python
import time

from daffi import Service, TCPTransport

tasks = Service("tasks")

@tasks.callback
def slow_task(n: int) -> int:
    time.sleep(1)
    return n * n

tasks.start(TCPTransport("127.0.0.1", 5000), workers=4)
tasks.join()
```

With `workers=4`, up to four calls of this service run at the same time, each in its own thread. `connect_to_router()` takes the same option.

Every service has workers of its own, also when several share an address or a connection. A busy service never holds up another. In a `ServiceGroup`, `workers=4` gives four to each service.

Calls beyond that wait in a queue. When more than 65,536 calls or 256 MiB are waiting for one service, new ones are refused with `ServiceOverloaded`.

See the [callbacks guide](https://600apples.github.io/daffi/usage/callbacks/) for details.

---

## Native runtime

Daffi's compiled core supports two connection-handling models, selected with the `runtime` option of `start()`, `connect_to_router()` and `connect()`.

The model only changes how the native core waits for network data. Callbacks, call styles, serialization formats, and the Python API are the same in both models.

> [`daffi.aio`](https://600apples.github.io/daffi/usage/aio/) is the Python asyncio API. The native runtime decides how the compiled core waits for sockets. The two are independent — `daffi.aio` works with either model.

### Runtime modes

| Runtime   | Description                                                              |
|-----------|--------------------------------------------------------------------------|
| `threads` | Creates an operating-system thread for each connection. Default runtime. |
| `evented` | Multiplexes connections across a small number of event-loop threads. Uses `epoll` on Linux and `kqueue` on macOS. |

### Selecting a runtime

The first `Router`, `Service` or `Client` that starts selects the runtime of its process. Omitting `runtime` selects `threads`. A process cannot mix the two models; conflicting initialization raises `InitializationError`.

```python
from daffi import Runtime, Router, TCPTransport

router = Router()
router.start(TCPTransport("127.0.0.1", 6000), runtime=Runtime.EVENTED)
```

### Event-loop configuration

Use the `DAFFI_EVENT_LOOPS` environment variable to configure the number of event-loop threads.

The default is one loop per CPU, capped at 64.

```bash
DAFFI_EVENT_LOOPS=4 python router.py
```

### Choosing a runtime

Use `threads` when:

- Connections may be slow to read large messages or streams. In the evented model a stalled peer can briefly hold up other connections on the same loop.
- Your application primarily uses connections that benefit from independent thread handling.
- Most clients are browsers (WebSocket). WebSocket sessions keep a dedicated thread in both models.

Use `evented` when:

- A Router or Service needs to maintain many simultaneous connections.
- Native thread count is a limiting resource (containers with a low `pids` limit, small memory requests).
- Most connections are idle, such as services waiting for calls.
- One process opens many `Client` connections.

See the [runtime guide](https://600apples.github.io/daffi/usage/runtime/) for implementation details.

---

## Transports

Daffi supports multiple transport mechanisms for communication between processes.

The address is given when a node starts: `client.connect(transport)`, `service.start(transport)`, `service.connect_to_router(transport)`, `router.start(transport)`. The two that listen, `service.start()` and `router.start()`, also take a list of transports.

### TCP

Use `TCPTransport` to communicate between processes over a network or localhost.

```python
from daffi import Service, Client, TCPTransport

calc = Service("calc", callbacks=[add])
calc.start(TCPTransport("127.0.0.1", 5000))

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 5000))
```

### Unix domain sockets

Use `UnixTransport` for inter-process communication on the same machine, without binding a TCP port.

```python
from daffi import Service, Client, UnixTransport

calc = Service("calc", callbacks=[add])
calc.start(UnixTransport("/tmp/daffi.sock"))

client = Client()
conn = client.connect(UnixTransport("/tmp/daffi.sock"))
```

The API is identical to TCP — only the transport constructor changes.

### Multiple transports

A listener can take a list of transports, for example TCP for remote peers and a Unix socket for processes on the same host:

```python
from daffi import Router, Service, Client, TCPTransport, UnixTransport

router = Router()
router.start([
    TCPTransport("0.0.0.0", 6000),
    UnixTransport("/tmp/daffi.sock"),
])

# A service on another machine connects over TCP
tasks = Service("tasks", callbacks=[process])
tasks.connect_to_router(TCPTransport("192.168.1.10", 6000))

# A client on the same machine connects over the Unix socket
client = Client()
conn = client.connect(UnixTransport("/tmp/daffi.sock"))
```

With several, all of them come up or none does. Different listeners may use different TLS settings — for example TLS on TCP and plaintext on a Unix socket.

---

## Event handlers

Services and clients can be told when a peer joins or leaves. Each handler receives the name of that peer as a string:

- for a client, its `client_name`
- for a process that runs services, its generated id, such as `myhost-0x3f9a01c2` (the same id that `broadcast()` uses)

A stand-alone service sees the clients that connect to it. Behind a Router, every service and client sees all the others.

Only changes are reported. Peers that were there before are not.

### In a service class

Define `on_client_connect` and `on_client_disconnect`. They are not offered to clients:

```python
from daffi import Service, TCPTransport

class ChatService(Service):
    service_name = "chat"

    def __init__(self) -> None:
        self._online: set[str] = set()

    def on_client_connect(self, name: str) -> None:
        self._online.add(name)
        print(f"connected: {name}")

    def on_client_disconnect(self, name: str) -> None:
        self._online.discard(name)
        print(f"disconnected: {name}")

    def online(self) -> list[str]:
        return sorted(self._online)

service = ChatService()
service.start(TCPTransport("127.0.0.1", 5009))
service.join()
```

### With decorators

`on_member_added` and `on_member_removed` work on any service and on a client:

```python
from daffi import Client, TCPTransport

client = Client(client_name="watcher")

@client.on_member_added
def joined(name: str) -> None:
    print(f"connected: {name}")

conn = client.connect(TCPTransport("127.0.0.1", 6000))
```

Register handlers before `start()`, `connect_to_router()` or `connect()`, so that no event is missed. Several handlers run in the order they were registered.

To wait until a service can be called, use `conn.wait_for_services("users")` instead of events.

---

## Security

Daffi supports TLS encryption for TCP connections.

TLS allows clients to verify the server's identity and protects communication against network interception.

`cert`, `key`, and `ca` accept either a **filesystem path** or the **PEM material** itself.

### TLS configuration

Configure TLS on the server-side transport:

```python
from daffi import Router, TCPTransport

router = Router()
router.start(
    TCPTransport(
        "127.0.0.1",
        6000,
        tls=True,
        cert="/path/to/server.crt",
        key="/path/to/server.key",
    )
)
```

Configure the clients, and the services that connect to a Router, with the trusted CA certificate:

```python
from daffi import Client, TCPTransport

client = Client()
conn = client.connect(
    TCPTransport(
        "127.0.0.1",
        6000,
        tls=True,
        ca="/path/to/ca.crt",
    )
)
```

### Certificate configuration

| Parameter | Role | Description |
|---|---|---|
| `tls=True` | Both | Enable TLS on this transport. |
| `cert` | Server / client | Path or PEM for the local certificate (server identity, or client identity for mTLS). |
| `key` | Server / client | Path or PEM for the local private key. |
| `ca` | Server / client | Path or PEM for the peer trust store. On a **listener**, non-empty `ca` enables **mutual TLS**. On a **client**, the trust store used to verify the server. Empty on the client = the system trust store. |
| `verify` | Client | `True` (default) verifies the server. `False` accepts any certificate: traffic is encrypted, but anyone on the path can impersonate the server. |

These options live on `TCPTransport` / `UnixTransport`, not on `Router` / `Service` / `Client`.

**Security recommendation:** Configure certificate verification in production. Disabling server certificate verification exposes connections to man-in-the-middle attacks.

### Mutual TLS

Set `ca` on the listening transport and give the client matching `cert` / `key` (and usually the same `ca` to verify the server). See [Security](https://600apples.github.io/daffi/usage/tls/) for a full example.

---

## Async interface

`daffi.aio` is the asyncio version of the Daffi API. It has the same classes with the same arguments; the methods that wait are coroutines, and the event loop is never blocked.

The native runtime (`threads` / `evented`) is independent of `daffi.aio`: both work with it.

Service:

```python
import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncService

class CalcService(AsyncService):
    service_name = "calc"

    async def multiply(self, a: int, b: int) -> int:
        return a * b

async def main():
    service = CalcService()
    await service.start(TCPTransport("127.0.0.1", 6001))
    await service.join()

if __name__ == "__main__":
    asyncio.run(main())
```

Client:

```python
import asyncio
from daffi import TCPTransport
from daffi.aio import AsyncClient

async def main():
    client = AsyncClient()
    conn = await client.connect(TCPTransport("127.0.0.1", 6001))

    result = await conn.rpc("calc", timeout=5).multiply(6, 7)
    print(result)  # → 42

    await client.stop()

if __name__ == "__main__":
    asyncio.run(main())
```

- `async def` methods run on the event loop.
- Plain `def` methods run on threads of the service, so they do not block the loop.
- A sync `Service` cannot run `async def` methods. Use `AsyncService` for them.

All call styles of the sync interface exist, with `await` in front.

See the [async guide](https://600apples.github.io/daffi/usage/aio/) for the Router topology and the rest of the API.
