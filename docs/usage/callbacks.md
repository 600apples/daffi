# Callbacks and concurrency

Callbacks are the methods and functions that a `Service` offers to remote callers. Clients call them as `conn.rpc("<service_name>").<method>(...)`.

Only a `Service` offers callbacks. A `Client` only calls them.

## A class

Inherit from `Service`. Every public method is offered:

```python
from daffi import Service, TCPTransport, local

class TextService(Service):
    service_name = "text"

    def __init__(self, language: str) -> None:
        self._language = language
        self._call_count = 0

    def upper(self, text: str) -> str:
        self._call_count += 1
        return text.upper()

    def language(self) -> str:
        return self._language

    @local
    def reset(self) -> None:
        """Not offered: only callable in this process."""
        self._call_count = 0

service = TextService("en")
service.start(TCPTransport("127.0.0.1", 5003))
```

`__init__` is all yours: take any arguments, keep any state. You need not call `super().__init__()`.

**Not offered are:**

- names that start with `_`
- methods marked `@local`
- class methods
- the names `Service` defines itself, such as `start`, `stop` and `join`
- `on_client_connect` and `on_client_disconnect`, see [Event handlers](events.md)

## Functions

A service can also be made of functions, with a decorator, a list, or both:

```python
from daffi import Service

def get_user(user_id: int) -> str:
    return f"user-{user_id}"

users = Service("users", callbacks=[get_user])

@users.callback
def delete_user(user_id: int) -> bool:
    return True
```

- A function belongs to the services it is given to. Two services may each have a function of the same name.
- Bound methods work too: `Service("users", callbacks=[db.get_user])`.
- `@service.callback` also works on an instance of a subclass and adds to its methods.

!!! note
    Add functions before the service starts. A Router learns about later ones at once, but clients already connected to a stand-alone service only see them after they reconnect.

---

## Errors

If a callback raises, the caller gets a `RemoteCallError` with the name and message of the original exception. The service keeps running.

---

## Concurrent calls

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
