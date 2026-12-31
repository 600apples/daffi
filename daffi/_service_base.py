"""
What :class:`daffi.Service` and :class:`daffi.aio.AsyncService` share: which
methods a service offers, and which node runs it.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Iterable, Iterator
from typing import Any, Callable, ClassVar, Optional

from daffi.app import ServerMode, _coerce_runtime, _coerce_serdes
from daffi.exceptions import InitializationError
from daffi.registry._executor import Executor, check_method
from daffi.utils.misc import MAX_NAME_LEN
from daffi.transports import Transport, _address_key

# Methods a service may define to be told about peers.  Never offered.
_ADDED_HOOK = "on_client_connect"
_REMOVED_HOOK = "on_client_disconnect"


class ServiceBase:
    """See :class:`daffi.Service`.

    Everything has a default on the class, so that a subclass can have an
    ``__init__`` of its own and need not call ``super().__init__()``.  Private
    names start with ``_daffi_``: the others belong to the subclass.
    """

    service_name: str = ""

    # ``Service`` or ``AsyncService``: what it defines is not offered.
    _daffi_library_class: ClassVar[type]
    # The node this service runs on, if any.
    _daffi_node: Any = None
    # Whether it ever ran.
    _daffi_started: bool = False

    def __init_subclass__(
        cls, _daffi_library_class: bool = False, **kwargs: Any
    ) -> None:
        super().__init_subclass__(**kwargs)
        if _daffi_library_class:
            cls._daffi_library_class = cls
        elif not cls.__dict__.get("service_name"):
            cls.service_name = cls.__name__

    def __init__(
        self,
        service_name: Optional[str] = None,
        callbacks: Iterable[Callable[..., Any]] = (),
    ) -> None:
        """
        Args:
            service_name: The name clients choose this service by.  Required
                          here for a service made of functions; a subclass
                          has its ``service_name`` or its class name.
            callbacks:    Functions to offer, as with :meth:`callback`.
        """
        if service_name is not None:
            self.service_name = service_name
        self._daffi_check_name()
        if isinstance(callbacks, (str, bytes)) or not isinstance(callbacks, Iterable):
            raise InitializationError(
                f"callbacks must be a collection of functions, got {callbacks!r}"
            )
        for func in callbacks:
            self.callback(func)

    def callback(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Offer a function from this service, as ``<service_name>.<name>``::

            users = Service("users")

            @users.callback
            def get_user(user_id): ...

        Returns the function unchanged.  Register functions before the service
        starts: clients already connected to a stand-alone service do not
        learn about later ones (a router does).

        Raises:
            InitializationError: If it is not a plain function, or the service
                already offers that name.
        """
        if not (inspect.isfunction(func) or inspect.ismethod(func)):
            raise InitializationError(
                f"{func!r} is not a function; for a class of methods, "
                f"inherit from {self._daffi_library_class.__name__}"
            )
        name = func.__name__
        check_method(func, name)
        if name in self._daffi_methods():
            raise InitializationError(
                f"service {self.service_name!r} already offers {name!r}"
            )
        self._daffi_functions[name] = func
        if self._daffi_node is not None:
            self._daffi_node.refresh()
        return func

    def on_member_added(self, handler: Callable[[str], Any]) -> Callable[[str], Any]:
        """Call *handler* with the name of every peer that joins.

        A subclass can define ``on_client_connect(self, name)`` instead.
        """
        self._daffi_handlers[_ADDED_HOOK].append(handler)
        return handler

    def on_member_removed(self, handler: Callable[[str], Any]) -> Callable[[str], Any]:
        """Call *handler* with the name of every peer that leaves.

        A subclass can define ``on_client_disconnect(self, name)`` instead.
        """
        self._daffi_handlers[_REMOVED_HOOK].append(handler)
        return handler

    @property
    def _daffi_functions(self) -> "dict[str, Callable[..., Any]]":
        return self.__dict__.setdefault("_daffi_functions", {})

    @property
    def _daffi_handlers(self) -> "dict[str, list[Callable[[str], Any]]]":
        return self.__dict__.setdefault(
            "_daffi_handlers", {_ADDED_HOOK: [], _REMOVED_HOOK: []}
        )

    def _daffi_member_handlers(self, hook: str) -> "list[Callable[[str], Any]]":
        own = getattr(self, hook, None)
        return [*([own] if callable(own) else []), *self._daffi_handlers[hook]]

    def _daffi_methods(self) -> "dict[str, Callable[..., Any]]":
        """What this service offers, by method name: the public methods of
        the subclass, then the functions given to it."""
        library = self._daffi_library_class
        found: dict[str, Callable[..., Any]] = {}
        seen = {*dir(library), _ADDED_HOOK, _REMOVED_HOOK}
        for base in type(self).__mro__:
            if issubclass(library, base):
                continue
            for name, member in vars(base).items():
                if name in seen:
                    continue
                seen.add(name)
                func = member.__func__ if isinstance(member, staticmethod) else member
                if (
                    name.startswith("_")
                    or not inspect.isfunction(func)
                    or hasattr(func, "local")
                ):
                    continue
                check_method(func, name)
                found[name] = getattr(self, name)
        found.update(self._daffi_functions)
        return found

    def _daffi_check_name(self) -> None:
        name = self.service_name
        if not isinstance(name, str) or not name:
            raise InitializationError(
                f"{type(self).__name__} needs a service_name (got {name!r})"
            )
        if "," in name:
            raise InitializationError(f"service_name {name!r} contains a comma")
        if len(name.encode()) > MAX_NAME_LEN:
            raise InitializationError(
                f"service_name must be at most {MAX_NAME_LEN} bytes (got {name!r})"
            )

    @property
    def _daffi_running(self) -> bool:
        return self._daffi_node is not None and self._daffi_node.alive


class HostedServices:
    """The services of one node, their workers, and their methods by full
    name."""

    def __init__(self, workers_class: type) -> None:
        self.services: "dict[str, ServiceBase]" = {}
        self._workers_class = workers_class
        # By service name: workers are never shared.
        self._workers: "dict[str, Any]" = {}
        self._executors: "dict[str, Executor]" = {}
        # Set while the node is connected, see bind().
        self._open_lane: "Callable[[str], Any] | None" = None
        self._lock = threading.Lock()

    def add(self, services: "Iterable[ServiceBase]", workers: int) -> None:
        """All of them, each with *workers* workers of its own, or none if one
        cannot be added."""
        started: "dict[str, Any]" = {}
        with self._lock:
            merged = dict(self.services)
            for service in services:
                service._daffi_check_name()
                if service.service_name in merged:
                    raise InitializationError(
                        f"two services named {service.service_name!r} on one node"
                    )
                merged[service.service_name] = service
            try:
                for name in merged.keys() - self.services.keys():
                    started[name] = self._workers_class(workers, name)
                self._replace(merged, {**self._workers, **started})
            except BaseException:
                for pool in started.values():
                    pool.close()
                raise
            self._bind(started)

    def bind(self, open_lane: "Callable[[str], Any]") -> None:
        """The node is connected: the workers of each service take its calls
        from ``open_lane(service_name)``, also those of services added later."""
        with self._lock:
            self._open_lane = open_lane
            self._bind(self._workers)

    def unbind(self) -> None:
        with self._lock:
            self._open_lane = None
            pools = list(self._workers.values())
        for pool in pools:
            pool.unbind()

    def _bind(self, workers: "dict[str, Any]") -> None:
        if self._open_lane is None:
            return
        for name, pool in workers.items():
            lane = self._open_lane(name)
            if lane is None:
                return  # The connection has ended.
            pool.bind(lane)

    def remove(self, services: "Iterable[ServiceBase]") -> None:
        gone = {id(service) for service in services}
        with self._lock:
            kept = {n: s for n, s in self.services.items() if id(s) not in gone}
            closing = [p for n, p in self._workers.items() if n not in kept]
            self._replace(kept, {n: self._workers[n] for n in kept})
        for pool in closing:
            pool.close()

    def close(self) -> None:
        """The node has stopped: so do all workers."""
        for pool in list(self._workers.values()):
            pool.close()

    def refresh(self) -> None:
        """Pick up functions given to a service since."""
        with self._lock:
            self._replace(self.services, self._workers)

    def _replace(
        self, services: "dict[str, ServiceBase]", workers: "dict[str, Any]"
    ) -> None:
        executors: "dict[str, Executor]" = {}
        for service_name, service in services.items():
            for name, func in service._daffi_methods().items():
                full = f"{service_name}.{name}"
                if len(full.encode()) > MAX_NAME_LEN:
                    raise InitializationError(
                        f"method name {full!r} is longer than {MAX_NAME_LEN} bytes"
                    )
                if full in executors:
                    raise InitializationError(f"two methods are named {full!r}")
                executors[full] = Executor(func, full, workers[service_name])
        # Swapped, never changed in place: calls look methods up meanwhile.
        self.services, self._workers = services, workers
        self._executors = executors

    def get(self, name: str) -> Optional[Executor]:
        return self._executors.get(name)

    def names(self) -> "list[str]":
        return list(self._executors)

    def handlers(self, hook: str) -> "MemberHandlers":
        return MemberHandlers(self, hook)


class MemberHandlers:
    """The event handlers of all services of a node, read when an event
    arrives, so handlers added after the start count too."""

    def __init__(self, hosted: HostedServices, hook: str) -> None:
        self._hosted = hosted
        self._hook = hook

    def __iter__(self) -> "Iterator[Callable[[str], Any]]":
        for service in list(self._hosted.services.values()):
            yield from service._daffi_member_handlers(self._hook)

    def __bool__(self) -> bool:
        return any(True for _ in self)


def new_node(
    node_class: Any, services: "Iterable[ServiceBase]", workers: int, **settings
) -> Any:
    """A node of *node_class*, not started yet, that hosts *services*."""
    hosted = HostedServices(node_class.workers_class)
    hosted.add(services, workers)
    try:
        node = node_class(hosted, **settings)
    except BaseException:
        hosted.close()
        raise
    node._on_member_added_handlers = hosted.handlers(_ADDED_HOOK)
    node._on_member_removed_handlers = hosted.handlers(_REMOVED_HOOK)
    return node


def _endpoints(transports: "Iterable[Transport]") -> "dict[tuple, dict]":
    """The options (TLS, WebSocket origins) of each address in *transports*."""
    return {
        # Port 0 is a different free port for every transport object.
        _address_key(t)
        or ("ephemeral", id(t)): {
            name.lstrip("_"): value
            for name, value in vars(t).items()
            if name not in ("host", "port", "path")
        }
        for t in transports
    }


def _differences(node: Any, wanted: "dict[tuple, dict]", settings: dict) -> "list[str]":
    """What is asked for that *node* does not have.  Settings that are
    ``None`` were not given and match anything."""
    known = _endpoints(node.transports)
    found = set() if wanted.keys() == known.keys() else {"transport"}
    for address in wanted.keys() & known.keys():
        for name, value in wanted[address].items():
            if value != known[address].get(name):
                found.add(name)
    coerce = {"serdes": _coerce_serdes, "runtime": _coerce_runtime}
    for name, value in settings.items():
        if value is None:
            continue
        if coerce.get(name, lambda v: v)(value) != getattr(node, name):
            found.add(name)
    return sorted(found)


def find_node(
    nodes: "list[Any]",
    mode: Optional[ServerMode],
    transports: "list[Transport]",
    settings: dict,
) -> Any:
    """The running node of *nodes* that services with these settings share, or
    ``None`` if they need a new one.

    Raises:
        InitializationError: If the address is taken by a node with other settings.
    """
    wanted = _endpoints(transports)
    for node in nodes:
        if node.server_mode != mode or not node.alive:
            continue
        if wanted.keys().isdisjoint(_endpoints(node.transports)):
            continue
        differences = _differences(node, wanted, settings)
        if not differences:
            return node
        # A router takes any number of connections.
        if mode is not None:
            raise InitializationError(
                f"the services on {node.info} run with a different "
                f"{', '.join(differences)}. Services on one address share one "
                "node: give the same settings or leave them out"
            )
    return None


def require_stopped(services: "Iterable[ServiceBase]") -> None:
    running = [service.service_name for service in services if service._daffi_running]
    if running:
        raise RuntimeError(f"Already running: {', '.join(running)}")


def nodes_to_join(services: "Iterable[ServiceBase]") -> "list[Any]":
    """The nodes that ``join()`` waits for: none if the services have been
    stopped already.

    Raises:
        RuntimeError: If they were never started.
    """
    nodes = nodes_of(services)
    never = [s.service_name for s in services if not s._daffi_started]
    if never and not nodes:
        raise RuntimeError(f"Not running: {', '.join(never)}")
    return nodes


def nodes_of(services: "Iterable[ServiceBase]") -> "list[Any]":
    """The nodes that run *services*, each once."""
    return list(
        dict.fromkeys(s._daffi_node for s in services if s._daffi_node is not None)
    )


def detach(
    nodes: "list[Any]", services: "Iterable[ServiceBase]"
) -> "tuple[list[Any], list[Any]]":
    """Take *services* off their nodes.  Returns the nodes that still have
    others, and those left without any, which are taken out of *nodes*."""
    busy, idle = [], []
    leaving = {id(service) for service in services}
    for node in nodes_of(services):
        if any(id(s) not in leaving for s in node.hosted.services.values()):
            node.hosted.remove(services)
            busy.append(node)
            continue
        # Stopping the node ends its services.
        idle.append(node)
        if node in nodes:
            nodes.remove(node)
    for service in services:
        service._daffi_node = None
    return busy, idle


def check_group(services: "tuple[Any, ...]", expected: type) -> None:
    if not services:
        raise InitializationError("a service group needs at least one service")
    names: "set[str]" = set()
    for service in services:
        if not isinstance(service, expected):
            raise InitializationError(
                f"expected an instance of {expected.__name__}, got {service!r}"
            )
        service._daffi_check_name()
        if service.service_name in names:
            raise InitializationError(
                f"duplicate service_name {service.service_name!r} in the service group"
            )
        names.add(service.service_name)
