"""
:class:`AsyncService` and :class:`AsyncServiceGroup`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any, Optional
from weakref import WeakKeyDictionary

from daffi.aio.app import AsyncServiceNode, join_nodes
from daffi.app import Runtime, ServerMode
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

# The nodes of each event loop, and the lock for changing them.  Services on
# one address share one node.
_loops: "WeakKeyDictionary[Any, tuple[list[AsyncServiceNode], asyncio.Lock]]" = (
    WeakKeyDictionary()
)


def _state() -> "tuple[list[AsyncServiceNode], asyncio.Lock]":
    return _loops.setdefault(asyncio.get_running_loop(), ([], asyncio.Lock()))


async def _run(
    services: "tuple[AsyncService, ...]",
    mode: Optional[ServerMode],
    transport: TransportArg,
    workers: Optional[int],
    settings: "dict[str, Any]",
) -> None:
    """Run *services* on the node for *transport*, started if there is none.
    All or nothing."""
    transports = normalize_transports(transport)
    count = coerce_workers(workers)
    nodes, lock = _state()
    async with lock:
        require_stopped(services)
        await _leave(detach(nodes, services))  # Nodes that are gone.
        nodes[:] = [node for node in nodes if node.alive]
        node = find_node(nodes, mode, transports, settings)
        started = node is None
        if started:
            node = new_node(
                AsyncServiceNode,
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
                await node.start()
                nodes.append(node)
            else:
                await node.announce()
        except BaseException:
            await _leave(detach(nodes, services))
            raise
        for service in services:
            service._daffi_started = True


async def _release(services: "tuple[AsyncService, ...]") -> None:
    """Take *services* off their nodes and stop the nodes left without any."""
    nodes, lock = _state()
    async with lock:
        left = detach(nodes, services)
    # Without the lock: stopping waits for running calls, and those may start
    # or stop services themselves.
    await _leave(left)


async def _leave(left: "tuple[list[Any], list[Any]]") -> None:
    busy, idle = left
    for node in busy:
        await node.announce_quietly()
    for node in idle:
        await node.stop()


class AsyncService(ServiceBase, _daffi_library_class=True):
    """Offers methods to remote callers.

    Inherit from it.  Every public method is offered as
    ``<service_name>.<method>``; ``service_name`` defaults to the name of the
    class::

        class UserService(AsyncService):
            service_name = "users"

            def __init__(self, db):
                self._db = db

            async def get_user(self, user_id):
                return await self._db.fetch_user(user_id)

        users = UserService(db)
        await users.start(TCPTransport("127.0.0.1", 5000))
        # or: await users.connect_to_router(TCPTransport("127.0.0.1", 6000))
        await users.join()

    ``__init__`` is all yours and need not call ``super().__init__()``, unless
    to name each instance::

        class OrderService(AsyncService):
            def __init__(self, service_name):
                super().__init__(service_name=service_name)

    Not offered are names that start with ``_``, methods marked
    :func:`~daffi.local`, class methods, and the names this class defines
    itself (``start``, ``stop``, ``callback``, …).

    Or make a service of plain functions::

        users = AsyncService("users", callbacks=[get_user])

        @users.callback
        async def delete_user(user_id): ...

    Clients name the service in the call:
    ``conn.rpc("users").get_user(1)``.

    A service makes no calls of its own; use an
    :class:`~daffi.aio.AsyncClient` for that.

    A subclass is told about peers that join or leave if it defines
    ``on_client_connect(self, name)`` / ``on_client_disconnect(self, name)``.
    """

    async def start(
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
        use :class:`AsyncServiceGroup`: clients that connect between two starts do
        not see the later service.

        Args:
            transport:  One transport to listen on, or several.
            workers:    How many calls of this service run at a time.  ``1``,
                        the default, runs them one after another.  Coroutine
                        methods run on the event loop, plain ones on threads
                        of this service.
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
        await _run(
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

    async def connect_to_router(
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
        await _run(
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

    async def join(self) -> None:
        """Block until the node of this service is stopped: by Ctrl+C, or with
        the last service on it.

        After losing its router the node tries to reconnect once and, if that
        works, keeps blocking; otherwise the disconnect error is raised.
        """
        await _join((self,))

    async def stop(self) -> None:
        """Stop serving.  The last service on a node stops the node.

        It can be started again.  Does nothing if it is not running.
        """
        await _release((self,))


async def _join(services: "tuple[AsyncService, ...]") -> None:
    await join_nodes(nodes_to_join(services))


class AsyncServiceGroup:
    """Several services started, joined and stopped together::

        group = AsyncServiceGroup(UserService(db), OrderService())
        await group.start(TCPTransport("127.0.0.1", 5000))
        # or: await group.connect_to_router(TCPTransport("127.0.0.1", 6000))
        await group.join()

    They share one address or, on a router, one connection, but never their
    workers: ``workers=4`` gives four to each service.
    """

    def __init__(self, *services: AsyncService) -> None:
        check_group(services, AsyncService)
        self.services = services

    async def start(
        self,
        transport: TransportArg,
        *,
        workers: Optional[int] = None,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: "Runtime | str | None" = None,
    ) -> None:
        """Start all services on *transport*, or none if that fails.  See
        :meth:`AsyncService.start`."""
        await _run(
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

    async def connect_to_router(
        self,
        transport: Transport,
        *,
        workers: Optional[int] = None,
        serdes: Optional[Iterable[int]] = None,
        auth_token: Optional[str] = None,
        runtime: "Runtime | str | None" = None,
    ) -> None:
        """Connect all services to the router at *transport*, or none if that
        fails.  See :meth:`AsyncService.connect_to_router`."""
        await _run(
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

    async def join(self) -> None:
        """Block until the services are stopped.  See :meth:`AsyncService.join`."""
        await _join(self.services)

    async def stop(self) -> None:
        """Stop all services.  The group can be started again."""
        await _release(self.services)
