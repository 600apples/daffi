"""
:class:`Service` and :class:`ServiceGroup`.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import Any, Optional

from daffi.app import Runtime, ServerMode, ServiceNode, join_nodes
from daffi._service_base import (
    ServiceBase,
    check_group,
    detach,
    find_node,
    new_node,
    nodes_to_join,
    require_stopped,
)
from daffi._workers import coerce_workers
from daffi.transports import Transport, TransportArg, normalize_transports

# The nodes of this process.  Services on one address share one.
_nodes: "list[ServiceNode]" = []
_lock = threading.RLock()


def _run(
    services: "tuple[Service, ...]",
    mode: Optional[ServerMode],
    transport: TransportArg,
    workers: Optional[int],
    settings: "dict[str, Any]",
) -> None:
    """Run *services* on the node for *transport*, started if there is none.
    All or nothing."""
    transports = normalize_transports(transport)
    count = coerce_workers(workers)
    with _lock:
        require_stopped(services)
        _release(services)  # From nodes that are gone.
        _nodes[:] = [node for node in _nodes if node.alive]
        node = find_node(_nodes, mode, transports, settings)
        started = node is None
        if started:
            node = new_node(
                ServiceNode,
                services,
                count,
                mode=mode,
                transport=transports,
                **settings,
            )
        else:
            node.hosted.add(services, count)
        for service in services:
            service._daffi_node = node
        try:
            if started:
                node.start()
                _nodes.append(node)
            else:
                node.announce()
        except BaseException:
            _release(services)
            raise
        for service in services:
            service._daffi_started = True


def _release(services: "tuple[Service, ...]") -> None:
    """Take *services* off their nodes and stop the nodes left without any."""
    with _lock:
        busy, idle = detach(_nodes, services)
    # Without the lock: stopping waits for running calls, and those may start
    # or stop services themselves.
    for node in busy:
        node.announce_quietly()
    for node in idle:
        node.stop()


class Service(ServiceBase, _daffi_library_class=True):
    """Offers methods to remote callers.

    Inherit from it.  Every public method is offered as
    ``<service_name>.<method>``; ``service_name`` defaults to the name of the
    class::

        class UserService(Service):
            service_name = "users"

            def __init__(self, db):
                self._db = db

            def get_user(self, user_id):
                return self._db[user_id]

        users = UserService(db)
        users.start(TCPTransport("127.0.0.1", 5000))
        # or: users.connect_to_router(TCPTransport("127.0.0.1", 6000))
        users.join()

    ``__init__`` is all yours and need not call ``super().__init__()``, unless
    to name each instance::

        class OrderService(Service):
            def __init__(self, service_name):
                super().__init__(service_name=service_name)

    Not offered are names that start with ``_``, methods marked
    :func:`~daffi.local`, class methods, and the names this class defines
    itself (``start``, ``stop``, ``callback``, …).

    Or make a service of plain functions::

        users = Service("users", callbacks=[get_user])

        @users.callback
        def delete_user(user_id): ...

    Clients name the service in the call:
    ``conn.rpc("users").get_user(1)``.

    A service makes no calls of its own; use a :class:`~daffi.Client` for that.

    A subclass is told about peers that join or leave if it defines
    ``on_client_connect(self, name)`` / ``on_client_disconnect(self, name)``.
    """

    def start(
        self,
        transport: TransportArg,
        *,
        workers: Optional[int] = None,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: "Runtime | str | None" = None,
    ) -> None:
        """Stand alone: listen on *transport* and serve the clients that
        connect.

        Services started on the same address share one node, each with
        workers of its own.  They must agree on the other settings below; one left
        out is taken from the node that already runs.  To start several at once,
        use :class:`ServiceGroup`: clients that connect between two starts do
        not see the later service.

        Args:
            transport:  One transport to listen on, or several.
            workers:    How many threads run the calls of this service.  With
                        ``1``, the default, they run one after another.
            serdes:     The :class:`~daffi.SerdeFormat` values accepted in
                        requests, by default all.  Pass
                        :attr:`SerdeFormat.SAFE` to refuse PICKLE when peers
                        are not all trusted.
            auth_token: Shared secret that clients must send.  Needs TLS on
                        TCP.
            runtime:    Native runtime of the process, see
                        :class:`~daffi.Runtime`.

        Raises:
            RuntimeError: If the service is already running.
            InitializationError: If the address cannot be bound, or runs
                already with other settings or a service of the same name.
        """
        _run(
            (self,),
            ServerMode.SERVICE,
            transport,
            workers,
            dict(
                serdes=serdes,
                auth_token=auth_token,
                runtime=runtime,
            ),
        )

    def connect_to_router(
        self,
        transport: Transport,
        *,
        workers: Optional[int] = None,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: "Runtime | str | None" = None,
    ) -> None:
        """Serve the calls that the :class:`~daffi.Router` at *transport*
        passes on.

        Services of one process that connect to the same router with the same
        settings share one connection.  If several nodes offer a service of
        the same name, the router gives them the calls in turn.

        Args:
            transport:  The router's address.
            auth_token: The secret the router expects, if it has one.

        The others are as for :meth:`start`.

        Raises:
            RuntimeError: If the service is already running.
            InitializationError: If the connection fails, or the peer is not
                a router.
        """
        _run(
            (self,),
            None,
            transport,
            workers,
            dict(
                serdes=serdes,
                auth_token=auth_token,
                runtime=runtime,
            ),
        )

    def join(self) -> None:
        """Block until the node of this service is stopped: by Ctrl+C, or with
        the last service on it.

        After losing its router the node tries to reconnect once and, if that
        works, keeps blocking; otherwise the disconnect error is raised.
        """
        _join((self,))

    def stop(self) -> None:
        """Stop serving.  The last service on a node stops the node.

        It can be started again.  Does nothing if it is not running.
        """
        _release((self,))


def _join(services: "tuple[Service, ...]") -> None:
    join_nodes(nodes_to_join(services))


class ServiceGroup:
    """Several services started, joined and stopped together::

        group = ServiceGroup(UserService(db), OrderService())
        group.start(TCPTransport("127.0.0.1", 5000))
        # or: group.connect_to_router(TCPTransport("127.0.0.1", 6000))
        group.join()

    They share one address or, on a router, one connection, but never their
    workers: ``workers=4`` gives four to each service.
    """

    def __init__(self, *services: Service) -> None:
        check_group(services, Service)
        self.services = services

    def start(
        self,
        transport: TransportArg,
        *,
        workers: Optional[int] = None,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: "Runtime | str | None" = None,
    ) -> None:
        """Start all services on *transport*, or none if that fails.  See
        :meth:`Service.start`."""
        _run(
            self.services,
            ServerMode.SERVICE,
            transport,
            workers,
            dict(
                serdes=serdes,
                auth_token=auth_token,
                runtime=runtime,
            ),
        )

    def connect_to_router(
        self,
        transport: Transport,
        *,
        workers: Optional[int] = None,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: "Runtime | str | None" = None,
    ) -> None:
        """Connect all services to the router at *transport*, or none if that
        fails.  See :meth:`Service.connect_to_router`."""
        _run(
            self.services,
            None,
            transport,
            workers,
            dict(
                serdes=serdes,
                auth_token=auth_token,
                runtime=runtime,
            ),
        )

    def join(self) -> None:
        """Block until the services are stopped.  See :meth:`Service.join`."""
        _join(self.services)

    def stop(self) -> None:
        """Stop all services.  The group can be started again."""
        _release(self.services)
