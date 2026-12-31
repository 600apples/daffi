# Getting Started

## Installation

```bash
pip install daffi
```

Requires Python 3.10 or newer. Linux and macOS are supported.

---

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

---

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

---

## What just happened?

1. A stand-alone service, or the Router, listens on the transport. Behind a Router, a service connects instead of listening.
2. A service has a name and offers methods: the public methods of its class, or the functions given to it.
3. `Client.connect()` completes the handshake and returns a connection.
4. `conn.rpc("calc")` names the service. The method you call on it runs remotely.

Next: [Services](usage/service.md), [Router and services](usage/router.md), [Communication patterns](usage/call-styles.md).
