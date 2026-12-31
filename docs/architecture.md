# Architecture

Daffi supports two primary communication topologies: direct communication between a Client and a Service, and distributed communication through a Router.

## Core components

| Component | Description                                                                              |
|-----------|------------------------------------------------------------------------------------------|
| `Service` | Offers methods under a service name, stand-alone or through a Router. It makes no calls. |
| `Router`  | Forwards the calls of clients to services. It runs no methods itself.                    |
| `Client`  | Connects to a Service or a Router and makes calls.                                       |

The roles are the same in both topologies. Only the way a service is reached differs:

| Topology | The service | Clients connect to |
|---|---|---|
| **Client → Service** | listens itself: `service.start(transport)` | the service |
| **Client → Router → Service** | connects to the Router: `service.connect_to_router(transport)` | the Router |

---

## Direct communication

In a direct connection, a Client communicates with a Service.

![Direct communication](images/direct_communication.png)

- The Service offers methods.
- The Client calls those methods remotely.
- Many Clients can connect to the same Service at once.
- Several services of one process can share one address.

**When to use:** Simple request/response scenarios where one process owns the logic.

See [Direct topology (Service)](usage/service.md).

---

## Distributed communication

A Router connects any number of Clients with any number of Services.

![Distributed communication](images/distributed_service_arch.png)

- Services connect to the Router and offer their methods through it.
- Clients call those methods through the Router.
- Several processes can run a copy of the same service.
- `rpc()` calls one copy; the copies take turns (round-robin).
- `broadcast()` calls every copy.

A process that has to do both runs a `Service` and a `Client`.

**When to use:** Pools of equal services, broadcasting, processes that call each other, scalable deployments.

See [Router and services](usage/router.md).
