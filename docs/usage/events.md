# Event handlers

Services and clients can be told when a peer joins or leaves. Each handler receives the name of that peer as a string:

- for a client, its `client_name`
- for a process that runs services, its generated id, such as `myhost-0x3f9a01c2` (the same id that `broadcast()` uses)

A stand-alone service sees the clients that connect to it. Behind a Router, every service and client sees all the others.

Only changes are reported. Peers that were there before are not.

---

## In a service class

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

---

## With decorators

`on_member_added` and `on_member_removed` work on any service and on a client:

```python
from daffi import Service, TCPTransport

health = Service("health")

@health.callback
def ping() -> str:
    return "pong"

@health.on_member_added
def joined(name: str) -> None:
    print(f"connected: {name}")

@health.on_member_removed
def left(name: str) -> None:
    print(f"disconnected: {name}")

health.start(TCPTransport("127.0.0.1", 5000))
health.join()
```

```python
from daffi import Client, TCPTransport

client = Client(client_name="watcher")

@client.on_member_added
def joined(name: str) -> None:
    print(f"connected: {name}")

conn = client.connect(TCPTransport("127.0.0.1", 6000))
```

Register handlers before `start()`, `connect_to_router()` or `connect()`, so that no event is missed. Several handlers run in the order they were registered.

---

## Waiting for a service

To wait until a service can be called, use `conn.wait_for_services("users")` instead of events, see [Router and services](router.md#waiting-for-services).

