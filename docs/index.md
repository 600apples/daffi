# Daffi

High-performance RPC for Python.

[![Performance](https://img.shields.io/badge/Performance-Native%20Core-blue)](#)
[![Transports](https://img.shields.io/badge/Transports-TCP%20%7C%20Unix-green)](#)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Daffi is a lightweight, high-performance inter-process communication framework powered by a compiled native core.
Connect Python applications, distribute workloads, and exchange data with exceptional speed and minimal overhead.

---

## Why Daffi?

- **Simple remote calls** — Invoke remote functions through familiar Python interfaces.
- **Multiple communication patterns** — Support RPC, broadcast, and streaming.
- **Native runtime** — Choose between threaded and event-driven connection handling.
- **Efficient data transfer** — Exchange large binary payloads with minimal overhead.
- **High-performance execution** — Deliver exceptional throughput and minimal latency, outperforming conventional Python RPC solutions.

---

## Installation

```bash
pip install daffi
```

Requires Python 3.10 or newer.

---

## Two topologies

Daffi supports two primary communication topologies:

| Topology                      | Description                                              |
|-------------------------------|----------------------------------------------------------|
| **Client → Service**          | A Service offers methods; Clients call them directly.    |
| **Client → Router → Service** | A Router forwards the calls of Clients to Services.      |

See [Architecture](architecture.md) for diagrams and component roles, or jump to [Getting Started](getting-started.md) for runnable examples.
