"""
Daffi is a lightweight, high-performance inter-process communication framework
powered by a compiled native core. Connect Python applications, distribute
workloads, and exchange data with exceptional speed and minimal overhead.

Public API
----------
Service
    Offers methods to remote callers.  Inherit from it, or give it functions.
    Runs stand-alone (``start()``) or on a Router (``connect_to_router()``).
ServiceGroup
    Run several services together, either way.
Router
    Start a message-routing server that passes the calls of clients on to the
    services connected to it.
Client
    Connects to a Router or a stand-alone Service and calls methods:
    ``client.connect(transport).rpc("users").get_user(1)``.  It offers nothing
    itself.
SerdeFormat
    Serialisation format selector: ``OPAQUE``, ``JSON``, ``PICKLE``, ``MSGPACK``.
    Set it for a whole client (``Client(serde=...)``) or for one call.
TCPTransport
    A TCP address.  Pass one, or a list of transports, to Router or Service.
UnixTransport
    A Unix-domain socket address.
Runtime
    Process-wide native runtime: ``THREADS`` or ``EVENTED``.
local
    Decorator for a public method that a Service must not offer.
"""

from daffi.app import (
    Router,
    Client,
    Runtime,
)
from daffi._service import Service, ServiceGroup
from daffi.transports import TCPTransport, UnixTransport
from daffi._serialization import SerdeFormat
from daffi.registry import local
from daffi.__about__ import __version__

__all__ = [
    "Router",
    "Service",
    "ServiceGroup",
    "Client",
    "TCPTransport",
    "UnixTransport",
    "Runtime",
    "SerdeFormat",
    "local",
    "__version__",
]
