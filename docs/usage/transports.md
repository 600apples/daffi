# Transports

Daffi supports multiple transport mechanisms for communication between processes.

The address is given when a node starts: `client.connect(transport)`, `service.start(transport)`, `service.connect_to_router(transport)`, `router.start(transport)`. The two that listen, `service.start()` and `router.start()`, also take a list of transports.

---

## TCP

Use `TCPTransport` to communicate between processes over a network or localhost.

```python
from daffi import Service, Client, TCPTransport

calc = Service("calc", callbacks=[add])
calc.start(TCPTransport("127.0.0.1", 5000))

client = Client()
conn = client.connect(TCPTransport("127.0.0.1", 5000))
```

---

## Unix domain sockets

Use `UnixTransport` for inter-process communication on the same machine, without binding a TCP port.

```python
from daffi import Service, Client, UnixTransport

calc = Service("calc", callbacks=[add])
calc.start(UnixTransport("/tmp/daffi.sock"))

client = Client()
conn = client.connect(UnixTransport("/tmp/daffi.sock"))
```

The API is identical to TCP — only the transport constructor changes.

### Existing socket files

`start()` removes a socket file left behind by a server that is gone. It refuses to start, and leaves the path alone, when the path is something other than a socket, or a socket another server is still accepting on.
