"""
Call-builder proxies and the :class:`ClientConnection` handle returned by
:meth:`~daffi.app.Client.connect`.

A call names the service, then the method::

    conn.rpc("users", timeout=5).get_user(1)
"""

from __future__ import annotations

import json
import math
import os
import time
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Callable, Iterable, Union, Tuple, List, Optional
from contextlib import contextmanager

if TYPE_CHECKING:
    from daffi.app import Client

from daffi._serialization import SerdeFormat, Serializer
from daffi.exceptions import (
    InitializationError,
    CallTimeout,
    Disconnected,
    Evicted,
    TransmissionFailure,
    RemoteCallError,
)
from daffi.utils.misc import iterable
from daffi._bindings import (
    call_from_client,
    send_message_from_client,
    wait_message_from_client_store,
    expire_message,
    set_service_methods,
    send_handshake_from_client,
    get_available_members,
    invalidate_members,
    missing_members,
    MessageFlag,
)

METADATA_SEPARATOR = ","

# Plain ints: looking a member up in an enum takes longer than comparing it,
# and every call does both.
_RESPONSE = int(MessageFlag.RESPONSE)

_main_thread_id = threading.main_thread().ident


def _main_thread_changed() -> None:
    """The thread that forks is the main thread of the child."""
    global _main_thread_id
    _main_thread_id = threading.get_ident()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_main_thread_changed)


def coerce_timeout(timeout) -> float:
    """Seconds to wait; ``None`` or ``0`` means wait forever.

    Fractional values are kept (``timeout=0.5`` is half a second).  Negatives
    are rejected.
    """
    if timeout is None:
        return 0.0
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"timeout must be a number of seconds, got {timeout!r}"
        ) from exc
    if value < 0:
        raise ValueError("timeout must be >= 0")
    return value


def service_prefix(service_name: str) -> str:
    if not isinstance(service_name, str) or not service_name:
        raise ValueError(
            f"service_name must be a non-empty string, got {service_name!r}"
        )
    return f"{service_name}."


def _full_name(prefix: str, method: str) -> str:
    """``users.get_user``.  Private names are refused here: no service offers
    them, and Python looks some up on any object."""
    if method.startswith("_"):
        raise AttributeError(method)
    return prefix + method


def missing_services(conn_num: int, wanted: "Iterable[str]") -> "set[str]":
    """The services in *wanted* that no connected node offers now."""
    # A node can change its methods without an event that drops the cache.
    invalidate_members(conn_num)
    offered = {
        # A service name may contain dots, a method name does not.
        method.rpartition(".")[0]
        for member in get_available_members(conn_num)
        for method in member.get("methods") or ()
    }
    return set(wanted) - offered


# How often a wait for services looks again.  A new connection wakes it at once,
# but a service added to a connected node causes no event.
SERVICES_POLL_S = 0.2


def connection_lost_error(evicted: bool, name: Optional[str] = None) -> Exception:
    """The error for a call or connection that ended because the peer went away."""
    if evicted:
        who = f" (client_name={name!r})" if name else ""
        return Evicted(
            f"This client{who} was evicted — "
            "a new connection with the same client_name took over its slot."
        )
    return Disconnected(
        "Server disconnected unexpectedly.\n\n"
        "  The router or service this client was connected to has stopped."
    )


def unpack_response(res: Tuple, request_serde: Optional[int]) -> Tuple[bytes, int, int]:
    """Return ``(data, flag, serde)`` for a RESPONSE, or raise the remote error.

    The response must use the request's format; an error may also come as
    JSON (the native layer and OPAQUE callbacks report errors that way).
    Anything else is refused, so a peer cannot get a PICKLE payload loaded
    by a caller that never asked for one.
    """
    data, flag, serde = res
    if request_serde is not None and serde != request_serde:
        if not (flag == MessageFlag.ERROR and serde == SerdeFormat.JSON):
            raise RemoteCallError(
                f"Response format {serde} does not match the request format {request_serde}."
            )
    if flag == MessageFlag.ERROR:
        (error_tuple,), _ = Serializer.deserialize(serde, data)
        err_name, err_module, err_msg, tb = error_tuple
        restored_exc = type(err_name, (RemoteCallError,), {"__module__": err_module})
        if tb:
            raise restored_exc(err_msg).with_traceback(tb)
        raise restored_exc(err_msg)
    return data, flag, serde


def nodes_offering(conn_num: int, method: str, own_name: str) -> "list[str]":
    """The connected nodes that offer *method* (a full name)."""
    return [
        member["name"]
        for member in get_available_members(conn_num)
        # A client on a router is in the list itself.
        if member["name"] != own_name and method in (member.get("methods") or ())
    ]


class Turns:
    """Round-robin between the running copies of a service.

    Each method has turns of its own.  The native layer has one counter per
    client, and calls to other services in between would make it skip copies.
    """

    # A service that joins or leaves a connected node causes no event, so the
    # member list is read again after this long.
    REFRESH_S = 1.0

    def __init__(self, client) -> None:
        self._client = client
        self._lock = threading.Lock()
        self._next: "dict[str, int]" = {}
        self._nodes: "dict[str, list[str]]" = {}
        self._members: Optional[list] = None
        self._read_at = 0.0

    def _pick(self, conn_num: int, method: str) -> str:
        """The node whose turn it is, or ``""`` if there is no choice."""
        with self._lock:
            now = time.monotonic()
            if now - self._read_at > self.REFRESH_S:
                invalidate_members(conn_num)
                self._read_at = now
            members = get_available_members(conn_num)
            if members is not self._members:
                self._members, self._nodes = members, {}
            nodes = self._nodes.get(method)
            if nodes is None:
                nodes = nodes_offering(conn_num, method, self._client.name)
                self._nodes[method] = nodes
            if len(nodes) < 2:
                return ""
            turn = self._next.get(method, 0)
            self._next[method] = turn + 1
            return nodes[turn % len(nodes)]

    def send(self, conn_num: int, method: str, send: Callable[[str], tuple]) -> tuple:
        """``send(node)`` to the copy whose turn it is.  If that one has just
        gone, the native layer picks another."""
        node = self._pick(conn_num, method)
        if node:
            try:
                return send(node)
            except ValueError as e:
                if str(e) != "ReceiverNotFound":
                    raise
                self._read_at = 0.0
        return send("")


@contextmanager
def system_exception_handler(
    msg_template: str,
    errtype: type,
    conn_num: int = 0,
    conn_info: tuple = (),
):
    """Context manager that converts low-level errors from the native extension
    into a friendlier *errtype* exception.

    Args:
        msg_template: A ``str.format``-style template with one ``{}`` placeholder
                      for the original error message.
        errtype:      The exception class to raise.
        conn_num:     Optional native connection handle.  When provided and the
                      error is ``ReceiverNotFound``, the message is enriched with
                      the list of currently connected peers.
        conn_info:    Optional ``(host, port, unix_sock_path)`` tuple used to
                      enrich ``ConnectionRefused`` errors with address details.
    """
    try:
        yield
    except (SystemError, ValueError) as e:
        if isinstance(e, SystemError):
            origin = e.__cause__.args[0] if e.__cause__ else str(e)
        else:
            origin = str(e)

        if origin == "Evicted":
            raise connection_lost_error(True).with_traceback(None) from None
        if "ReceiverNotFound" in origin and conn_num:
            available = get_available_members(conn_num)
            if available:
                peer_parts = []
                for m in available:
                    methods = m.get("methods") or []
                    if methods:
                        cb_list = ", ".join(methods)
                        peer_parts.append(
                            f"      • {m['name']}\n          methods: [{cb_list}]"
                        )
                    else:
                        peer_parts.append(
                            f"      • {m['name']}\n          methods: (none)"
                        )
                peer_lines = "\n".join(peer_parts)
            else:
                peer_lines = "      (none connected)"
            origin = (
                "ReceiverNotFound\n\n"
                "  The peer is either not connected to the router, or it is\n"
                "  connected but does not offer that method.\n"
                f"\n"
                f"  Connected peers:\n{peer_lines}"
            )

        elif "ConnectionRefused" in origin and conn_info:
            import socket as _socket

            host, port, unix_sock_path = conn_info
            if unix_sock_path:
                addr = f"unix://{unix_sock_path}"
                hint = (
                    f"\n  Check that the socket path is writable and not already in use.\n"
                    f"  Remove a stale socket with:  rm -f {unix_sock_path}"
                )
            else:
                addr = f"{host}:{port}"
                in_use = False
                if host and port:
                    try:
                        with _socket.create_connection((host, port), timeout=0.5):
                            in_use = True
                    except OSError:
                        pass
                if in_use:
                    hint = f"\n  Port {port} on {host} is already occupied by another process."
                else:
                    hint = (
                        f"\n  The server could not bind to {addr}.\n"
                        f"  Verify the address is reachable and the port is not blocked."
                    )
            origin = (
                f"ConnectionRefused\n\n"
                f"  Failed to start the server on {addr}.{hint}"
            )

        raise errtype(msg_template.format(origin)).with_traceback(None) from None


class _BoundRpc:
    """Immutable callable returned by :meth:`RpcProxy.__getattr__`.

    Closes over ``func_name`` at creation time — the parent proxy is never
    mutated, so sharing one :class:`RpcProxy` across multiple threads is safe::

        proxy = conn.rpc("calc", timeout=5)
        t1 = threading.Thread(target=lambda: proxy.echo("a"))
        t2 = threading.Thread(target=lambda: proxy.multiply(3, 4))
        # Both threads capture distinct _BoundRpc objects with their own func_name.
    """

    __slots__ = ("_proxy", "_func_name")

    def __init__(self, proxy: "RpcProxy", func_name: str) -> None:
        self._proxy = proxy
        self._func_name = func_name

    def __str__(self) -> str:
        req_name = "rpc call" if self._proxy.return_result else "rpc_nowait"
        return f"{req_name}(fn: {self._func_name!r})"

    __repr__ = __str__

    def __call__(self, *args, **kwargs):
        proxy = self._proxy
        proxy.conn._ensure_connected()
        if proxy.return_result:
            return proxy._process_rpc(self._func_name, args, kwargs)
        proxy._process_nowait(self._func_name, *args, **kwargs)


class RpcProxy:
    """Lazy call builder returned by :meth:`~ClientConnection.rpc`
    and :meth:`~ClientConnection.rpc_nowait`.

    The proxy itself is **immutable** after construction.  :meth:`__getattr__`
    returns a :class:`_BoundRpc` that closes over the function name — the same
    proxy instance can be shared safely across threads::

        proxy = conn.rpc("calc", timeout=5)
        result = proxy.add(1, 2)          # sequential — fine
        # concurrent — also fine, each __getattr__ creates a distinct _BoundRpc:
        with ThreadPoolExecutor() as pool:
            f1 = pool.submit(proxy.echo, "a")
            f2 = pool.submit(proxy.multiply, 3, 4)
    """

    def __init__(
        self,
        conn: "ClientConnection",
        service_name: str,
        timeout: Union[int, None],
        serde: SerdeFormat,
        return_result: bool,
        logger: logging.Logger,
    ):
        self.conn = conn
        self._prefix = service_prefix(service_name)
        self.timeout = coerce_timeout(timeout)
        self.serde = serde
        self.return_result = return_result
        self.logger = logger
        self._serialize = Serializer.serializer(serde)
        # How long the first native wait may take, by whether the caller is
        # the main thread.
        self._first_wait_ms = tuple(
            math.ceil(min(step, self.timeout or step) * 1000)
            for step in (RpcResult._LIVENESS_INTERVAL, RpcResult._MAIN_THREAD_SLICE)
        )

    def __str__(self) -> str:
        return "rpc call" if self.return_result else "rpc_nowait"

    __repr__ = __str__

    def __getattr__(self, item: str) -> "_BoundRpc":
        """Return an immutable callable bound to *item* as the remote function name."""
        return _BoundRpc(self, _full_name(self._prefix, item))

    def _process_rpc(self, func_name: str, args: tuple, kwargs: dict):
        """Send a blocking RPC call and return the deserialised result.

        Calling threads take turns at everything here, as it needs the GIL.
        With many of them its length decides how many calls they make.
        """
        conn = self.conn
        client = conn.client
        conn_num = client._conn_num
        serde = self.serde
        data, is_bytes = self._serialize(*args, **kwargs)
        started = time.monotonic()
        wait_ms = self._first_wait_ms[threading.get_ident() == _main_thread_id]
        try:
            if client._conn_type == "service":
                # The one node there is.
                uuid, found_receiver, res = call_from_client(
                    data, serde, is_bytes, "", func_name, wait_ms, conn_num
                )
            else:
                uuid, found_receiver, res = conn._turns.send(
                    conn_num,
                    func_name,
                    lambda receiver: call_from_client(
                        data, serde, is_bytes, receiver, func_name, wait_ms, conn_num
                    ),
                )
        except (SystemError, ValueError):
            label = f"rpc call(fn: {func_name!r})"
            with system_exception_handler(
                f"Unable to proceed with {label}: {{}}", TransmissionFailure, conn_num
            ):
                raise
        if res.__class__ is tuple and res[1] == _RESPONSE and res[2] == serde:
            return Serializer.unpack_result(serde, res[0])
        if res is None:
            # Not answered within the first wait: keep waiting, watching the
            # deadline and the receiver.
            data, _, serde = RpcResult(
                conn_num=conn_num,
                uuid=uuid,
                ts=0,
                timeout=self.timeout,
                receivers={found_receiver},
                proxy=self,
                serde=self.serde,
                started=started,
            ).result()
        elif isinstance(res, str):
            raise connection_lost_error(res == "evicted", client.name)
        else:
            data, _, serde = unpack_response(res, serde)
        return Serializer.unpack_result(serde, data)

    def _process_nowait(self, func_name: str, *args, **kwargs):
        """Send one fire-and-forget call with exactly these arguments."""
        conn_num = self.conn.client._conn_num
        data, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        try:
            uuid, ts, found_receiver = self.conn._turns.send(
                conn_num,
                func_name,
                lambda receiver: send_message_from_client(
                    data=data,
                    flag=MessageFlag.REQUEST,
                    serde=self.serde,
                    receiver=receiver,
                    func_name=func_name,
                    return_result=self.return_result,
                    conn_num=conn_num,
                    is_bytes=is_bytes,
                )
            )
        except (SystemError, ValueError):
            label = f"rpc_nowait(fn: {func_name!r})"
            with system_exception_handler(
                f"Unable to proceed with {label}: {{}}", TransmissionFailure, conn_num
            ):
                raise
        if not found_receiver:
            members = (
                ""
                if not (_members := get_available_members(conn_num))
                else f"\nAvailable receivers: {_members}"
            )
            raise TransmissionFailure(
                f"No receivers found for rpc_nowait(fn: {func_name!r})." + members
            )

    @classmethod
    def _process_client_handshake(
        cls, conn_num: int, names: "list[str]"
    ) -> dict:
        """Perform the initial client→server handshake and return the parsed
        JSON response (contains ``meta.type`` indicating router vs service).

        Args:
            conn_num: Native connection handle.
            names:    The methods to announce.

        Raises:
            TransmissionFailure: If the handshake times out or the native layer
                                 raises a ``SystemError``.
            InitializationError: If the server *rejected* the handshake — the
                                 only such case today is a duplicate
                                 name colliding with an existing,
                                 still-live peer.
        """
        with system_exception_handler(
            "unable to establish handshake: {}", TransmissionFailure
        ):
            data = METADATA_SEPARATOR.join(names)
            uuid, ts, found_receiver = send_handshake_from_client(
                methods=data,
                conn_num=conn_num,
            )
            try:
                data, _, _ = RpcResult(
                    conn_num=conn_num,
                    uuid=uuid,
                    ts=ts,
                    timeout=30,
                    receivers=None,
                    proxy=None,
                    serde=None,
                ).result()
                payload = json.loads(data)
            except CallTimeout:
                raise TransmissionFailure("Handshake failed due to timeout.")
            # ``meta.error`` is the server's policy-rejection signal
            # (currently: duplicate name).  Surface it on the same flag
            # the success path uses — no separate ERROR-flagged response.
            err = (payload.get("meta") or {}).get("error")
            if err:
                raise InitializationError(f"Handshake rejected by server: {err}")
            return payload

    @classmethod
    def _advertise_service_methods(
        cls, conn_num: int, names: "list[str]"
    ) -> None:
        """Publish the methods of this node before any client connects."""
        data = METADATA_SEPARATOR.join(names)
        set_service_methods(data, conn_num)


class RpcResult:
    """Waits for the response to one request and returns ``(data, flag, serde)``."""

    # Longest single native wait.  Bounds how late a silent receiver
    # disconnect is noticed.
    _LIVENESS_INTERVAL = 1.0
    # Signal handlers run only once the main thread is back in Python, so it
    # waits in shorter slices to keep Ctrl+C prompt.
    _MAIN_THREAD_SLICE = 0.1

    def __init__(
        self,
        conn_num: int,
        uuid: int,
        ts: int,
        timeout: int,
        receivers: Optional[set] = None,
        proxy: Optional[RpcProxy] = None,
        serde: Optional[int] = None,
        started: Optional[float] = None,
    ):
        self.conn_num = conn_num
        self.uuid = uuid
        self.send_ts = ts
        self.timeout = timeout
        self.receivers = receivers
        self.proxy = proxy
        self.serde = serde
        self._started = time.monotonic() if started is None else started

    @classmethod
    def wait_step(cls) -> float:
        """Longest native wait, in seconds, for the calling thread."""
        if threading.current_thread() is threading.main_thread():
            return cls._MAIN_THREAD_SLICE
        return cls._LIVENESS_INTERVAL

    def result(self) -> Tuple[bytes, int, int]:
        """Block until the response arrives and return ``(data, flag, serde)``.

        The wait itself happens in the native layer without the GIL.  Every
        exit other than a delivered response expires the uuid, so a late
        response is dropped instead of parked.

        Raises:
            RemoteCallError: If the remote returned an error payload.
            TransmissionFailure: If an expected receiver disconnected mid-call.
            Disconnected, Evicted: If the connection ended first.
            CallTimeout: If *timeout* seconds elapse with no response.
        """
        deadline = self._started + self.timeout if self.timeout > 0 else None
        step = self.wait_step()
        check_at = self._started + self._LIVENESS_INTERVAL
        try:
            while True:
                wait = step
                if deadline is not None:
                    # Past the deadline this still takes a response that is
                    # already parked (e.g. a broadcast reply awaited late).
                    wait = max(0.0, min(wait, deadline - time.monotonic()))
                res = wait_message_from_client_store(
                    self.uuid, math.ceil(wait * 1000), self.conn_num
                )
                if res is None:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise self._timeout()
                    if self.receivers and time.monotonic() >= check_at:
                        self._check_receivers()
                        check_at = time.monotonic() + self._LIVENESS_INTERVAL
                    continue
                break
        except BaseException:
            expire_message(self.uuid, self.conn_num)
            raise
        if isinstance(res, str):
            name = self.proxy.conn.client.name if self.proxy else None
            raise connection_lost_error(res == "evicted", name)
        return unpack_response(res, self.serde)

    def _timeout(self) -> CallTimeout:
        return CallTimeout(
            call=str(self.proxy) if self.proxy is not None else f"(uuid: {self.uuid})",
            timeout=self.timeout,
            elapsed=time.monotonic() - self._started,
            receivers=self.receivers or None,
        )

    def _check_receivers(self) -> None:
        if missing_receivers := set(
            missing_members(self.conn_num, self.receivers)
        ):
            raise TransmissionFailure(
                f"The anticipated receivers(s) {missing_receivers}"
                f" unexpectedly disconnected, causing an interruption in the awaiting result of {self.proxy}."
                f" All receivers: {self.receivers}"
            )


class _BoundBroadcast:
    """Immutable callable returned by :meth:`BroadcastProxy.__getattr__`.

    Closes over ``func_name`` at creation time — the parent proxy is never
    mutated, making it safe to share across threads.
    """

    __slots__ = ("_proxy", "_func_name")

    def __init__(self, proxy: "BroadcastProxy", func_name: str) -> None:
        self._proxy = proxy
        self._func_name = func_name

    def __str__(self) -> str:
        kind = "broadcast" if self._proxy.return_result else "broadcast_nowait"
        return f"{kind}(fn: {self._func_name!r})"

    __repr__ = __str__

    def __call__(self, *args, **kwargs):
        self._proxy.conn._ensure_connected()
        if self._proxy.return_result:
            return self._proxy._process_broadcast(self._func_name, *args, **kwargs)
        self._proxy._process_broadcast_nowait(self._func_name, *args, **kwargs)


class BroadcastProxy:
    """Lazy call builder returned by :meth:`~ClientConnection.broadcast`
    and :meth:`~ClientConnection.broadcast_nowait`.

    The proxy itself is **immutable** after construction.  :meth:`__getattr__`
    returns a :class:`_BoundBroadcast` that closes over the function name.

    * :meth:`~ClientConnection.broadcast` waits for all responses and returns a
      ``{node: result_or_exception}`` dict.
    * :meth:`~ClientConnection.broadcast_nowait` returns ``None`` immediately.

    Works with a single :class:`~daffi.Service` (one-key dict) as well as
    a :class:`~daffi.app.Router` backed by many nodes.
    """

    def __init__(
        self,
        conn: "ClientConnection",
        service_name: str,
        timeout: Union[int, None],
        serde: SerdeFormat,
        return_result: bool,
        logger: logging.Logger,
    ):
        self.conn = conn
        self._prefix = service_prefix(service_name)
        self.timeout = coerce_timeout(timeout)
        self.serde = serde
        self.return_result = return_result
        self.logger = logger

    def __getattr__(self, item: str) -> "_BoundBroadcast":
        """Return an immutable callable bound to *item* as the remote function name."""
        return _BoundBroadcast(self, _full_name(self._prefix, item))

    def _resolve_receivers(self, conn_num: int, func_name: str) -> List[str]:
        """Every running copy of the service that offers *func_name*."""
        # A node can change its methods without an event that drops the cache.
        invalidate_members(conn_num)
        return nodes_offering(conn_num, func_name, self.conn.client.name)

    def _process_broadcast(self, func_name: str, *args, **kwargs) -> dict:
        """Fan out to all matching peers and collect ``{name: result}`` dict.

        Replies are awaited concurrently (like the async path's
        ``asyncio.gather``).  If a peer raises an exception, or cannot be
        sent to because it is not connected, the exception object is stored
        as the dict value (rather than propagating immediately) so results
        from other peers are still returned.
        """
        conn_num = self.conn.client._conn_num
        data, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        receivers = self._resolve_receivers(conn_num, func_name)
        if not receivers:
            available = [m["name"] for m in get_available_members(conn_num)]
            raise TransmissionFailure(
                f"No receivers found for broadcast(fn={func_name!r})."
                + (f"\nAvailable peers: {available}" if available else "")
            )
        results: dict = {}
        # Send to each receiver and collect (uuid → name) handles.
        pending: dict[str, RpcResult] = {}
        try:
            for receiver_name in receivers:
                try:
                    uuid, ts, found = send_message_from_client(
                        data=data,
                        flag=MessageFlag.REQUEST,
                        serde=self.serde,
                        receiver=receiver_name,
                        func_name=func_name,
                        return_result=True,
                        conn_num=conn_num,
                        is_bytes=is_bytes,
                    )
                except (SystemError, ValueError) as exc:
                    try:
                        with system_exception_handler(
                            f"Unable to dispatch broadcast to {receiver_name!r}: {{}}",
                            TransmissionFailure,
                            conn_num,
                        ):
                            raise
                    except TransmissionFailure as failure:
                        # One peer gone since the member list was read; the
                        # others still get the call.
                        if not (
                            isinstance(exc, ValueError)
                            and "ReceiverNotFound" in str(exc)
                        ):
                            raise
                        results[receiver_name] = failure
                    continue
                if found:
                    pending[receiver_name] = RpcResult(
                        conn_num=conn_num,
                        uuid=uuid,
                        ts=ts,
                        timeout=self.timeout,
                        receivers={receiver_name},
                        serde=self.serde,
                    )
                else:
                    self.logger.warning(
                        f"broadcast: receiver {receiver_name!r} not reachable, skipping."
                    )
            # Each deadline started at its send and a reply already parked is
            # taken even past it, so a hung peer does not cost the others
            # their results.
            items = list(pending.items())
            pending.clear()

            def _take(item: tuple) -> tuple:
                name, rpc_result = item
                try:
                    result_data, _, serde_r = rpc_result.result()
                    return name, Serializer.unpack_result(serde_r, result_data)
                except Exception as exc:
                    return name, exc

            if len(items) == 1:
                name, value = _take(items[0])
                results[name] = value
            elif items:
                with ThreadPoolExecutor(max_workers=len(items)) as pool:
                    for name, value in pool.map(_take, items):
                        results[name] = value
            return results
        finally:
            # Requests nobody will wait for any more keep their uuid taken
            # until expired.
            for rpc_result in pending.values():
                expire_message(rpc_result.uuid, conn_num)

    def _process_broadcast_nowait(self, func_name: str, *args, **kwargs) -> None:
        """Fan out to all matching peers, fire-and-forget."""
        conn_num = self.conn.client._conn_num
        data, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        receivers = self._resolve_receivers(conn_num, func_name)
        if not receivers:
            available = [m["name"] for m in get_available_members(conn_num)]
            raise TransmissionFailure(
                f"No receivers found for broadcast_nowait(fn={func_name!r})."
                + (f"\nAvailable peers: {available}" if available else "")
            )
        for receiver_name in receivers:
            with system_exception_handler(
                f"Unable to dispatch broadcast_nowait to {receiver_name!r}: {{}}",
                TransmissionFailure,
                conn_num,
            ):
                send_message_from_client(
                    data=data,
                    flag=MessageFlag.REQUEST,
                    serde=self.serde,
                    receiver=receiver_name,
                    func_name=func_name,
                    return_result=False,
                    conn_num=conn_num,
                    is_bytes=is_bytes,
                )


class _BoundStream:
    """Immutable callable returned by :meth:`_StreamBase.__getattr__`.

    Closes over ``func_name`` at creation time — the parent stream proxy is
    never mutated.  Subclassed by :class:`_BoundStreamBlocking` and
    :class:`_BoundStreamNowait` which implement the concrete ``__call__``.
    """

    __slots__ = ("_proxy", "_func_name")

    def __init__(self, proxy: "_StreamBase", func_name: str) -> None:
        self._proxy = proxy
        self._func_name = func_name

    def __str__(self) -> str:
        return f"{self._proxy.__class__.__name__}(fn: {self._func_name!r})"

    __repr__ = __str__


class _BoundStreamBlocking(_BoundStream):
    """Bound call for :class:`StreamProxy` — waits for ack per chunk."""

    def __call__(self, gen) -> None:
        self._proxy.conn._ensure_connected()
        conn_num = self._proxy.conn.client._conn_num
        chunks = gen if iterable(gen) else [gen]
        node = ""  # Chosen by the first chunk; the others follow it.
        for chunk in chunks:
            uuid, ts, node = self._proxy._send_chunk(
                self._func_name, conn_num, node, chunk, return_result=True
            )
            RpcResult(
                conn_num=conn_num,
                uuid=uuid,
                ts=ts,
                timeout=self._proxy.timeout,
                receivers={node},
                proxy=self._proxy,
                serde=self._proxy.serde,
            ).result()


class _BoundStreamNowait(_BoundStream):
    """Bound call for :class:`StreamNowaitProxy` — fire-and-forget per chunk."""

    def __call__(self, gen) -> None:
        self._proxy.conn._ensure_connected()
        conn_num = self._proxy.conn.client._conn_num
        chunks = gen if iterable(gen) else [gen]
        node = ""  # Chosen by the first chunk; the others follow it.
        for chunk in chunks:
            _, _, node = self._proxy._send_chunk(
                self._func_name, conn_num, node, chunk, return_result=False
            )


class _StreamBase:
    """Shared init for the two stream proxy variants.

    The proxy itself is **immutable** after construction.  :meth:`__getattr__`
    is overridden by each subclass to return the appropriate bound object.
    """

    def __init__(
        self,
        conn: "ClientConnection",
        service_name: str,
        serde: SerdeFormat,
        timeout: Union[int, None],
        logger: logging.Logger,
    ):
        self.conn = conn
        self._prefix = service_prefix(service_name)
        self.serde = serde
        self.timeout = coerce_timeout(timeout)
        self.logger = logger

    def __str__(self) -> str:
        return self.__class__.__name__

    __repr__ = __str__

    def _send_chunk(
        self, func_name: str, conn_num: int, node: str, chunk, return_result: bool
    ):
        """Send one chunk to *node*, or to the copy whose turn it is if that is
        ``""``.  Returns ``(uuid, ts, node)``."""
        data, is_bytes = Serializer.serialize(self.serde, chunk)
        try:

            def send(receiver: str) -> tuple:
                return send_message_from_client(
                    data=data,
                    flag=MessageFlag.REQUEST,
                    serde=self.serde,
                    receiver=receiver,
                    func_name=func_name,
                    return_result=return_result,
                    conn_num=conn_num,
                    is_bytes=is_bytes,
                )

            uuid, ts, found_receiver = (
                send(node)
                if node
                else self.conn._turns.send(conn_num, func_name, send)
            )
        except (SystemError, ValueError):
            label = f"{self.__class__.__name__}(fn: {func_name!r})"
            with system_exception_handler(
                f"Unable to stream to {label}: {{}}", TransmissionFailure, conn_num
            ):
                raise
        if not found_receiver:
            members = (
                ""
                if not (_members := get_available_members(conn_num))
                else f"\nAvailable receivers: {_members}"
            )
            label = f"{self.__class__.__name__}(fn: {func_name!r})"
            raise TransmissionFailure(f"No receiver found for {label}." + members)
        return uuid, ts, found_receiver


class StreamProxy(_StreamBase):
    """Lazy call builder returned by :meth:`~ClientConnection.stream`.

    Iterates a generator and sends each chunk as a **blocking** RPC call —
    the client waits for the remote method to complete before sending the
    next chunk.  This provides natural backpressure: the producer can never
    get ahead of the consumer.

    The callback's return value is discarded; only the ack matters::

        def data_source():
            for i in range(5):
                yield f"chunk-{i}".encode()

        conn.stream("calc", serde=SerdeFormat.OPAQUE).receive_chunk(data_source())
    """

    def __getattr__(self, item: str) -> "_BoundStreamBlocking":
        return _BoundStreamBlocking(self, _full_name(self._prefix, item))


class StreamNowaitProxy(_StreamBase):
    """Lazy call builder returned by :meth:`~ClientConnection.stream_nowait`.

    Iterates a generator and sends each chunk as a **fire-and-forget** message —
    no acknowledgement is waited for.  The producer can outpace the consumer;
    use this only when you control the rate yourself or can tolerate queue build-up::

        conn.stream_nowait("calc", serde=SerdeFormat.OPAQUE).receive_chunk(data_source())
    """

    def __getattr__(self, item: str) -> "_BoundStreamNowait":
        return _BoundStreamNowait(self, _full_name(self._prefix, item))


class ClientConnection:
    """What :meth:`~daffi.Client.connect` returns.

    Every call names the service first, then the method::

        user = conn.rpc("users", timeout=5).get_user(1)
        counts = conn.broadcast("users").get_count()

    * :meth:`rpc`, :meth:`rpc_nowait`: one running copy of the service, in turn
    * :meth:`broadcast`, :meth:`broadcast_nowait`: every running copy of it
    * :meth:`stream`, :meth:`stream_nowait`: a generator, to one copy

    Calls raise :class:`~daffi.exceptions.TransmissionFailure` if no node
    offers the method.  :meth:`bind` saves repeating the service name.
    """

    def __init__(self, client: "Client"):
        self.client = client
        self._turns = Turns(client)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_connected(self) -> None:
        """Detect a background disconnect and attempt one reconnect.

        Called at the start of every outgoing call (rpc, broadcast, stream …).
        When the client is healthy this is a single attribute read and
        immediate return.  When a background disconnect was flagged it logs,
        attempts one :meth:`~daffi.app.Client._try_reconnect`, and raises
        :exc:`~daffi.exceptions.TransmissionFailure` if the attempt fails so
        callers always get an actionable error instead of a cryptic
        native-layer message.
        """
        client = self.client
        if client._intentionally_stopped:
            raise TransmissionFailure("Client was stopped.")
        if not client._disconnected and client._conn_num is not None:
            return
        if isinstance(client._connection_error, Evicted):
            # Reconnecting would evict the connection that took the name.
            raise client._connection_error
        client.logger.info(
            "Connection was lost in the background; attempting one reconnect..."
        )
        if not client._try_reconnect():
            raise TransmissionFailure(
                "Client was disconnected and the reconnect attempt failed."
            )

    def rpc(
        self,
        service_name: str,
        *,
        timeout: Union[float, None] = None,
        serde: Optional[SerdeFormat] = None,
    ) -> RpcProxy:
        """Call one running copy of a service and return the result::

            conn.rpc("users", timeout=5).get_user(1)

        If several copies run, they take turns (round-robin).

        Args:
            service_name: The service to call.
            timeout:      Seconds to wait for the result.  ``None`` waits forever.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return RpcProxy(
            conn=self,
            service_name=service_name,
            timeout=timeout,
            serde=self._serde(serde, SerdeFormat.DEFAULT),
            return_result=True,
            logger=self.client.logger,
        )

    def rpc_nowait(
        self,
        service_name: str,
        *,
        serde: Optional[SerdeFormat] = None,
    ) -> RpcProxy:
        """Like :meth:`rpc`, but do not wait and return nothing::

            conn.rpc_nowait("users").log_visit(1)

        Args:
            service_name: The service to call.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return RpcProxy(
            conn=self,
            service_name=service_name,
            timeout=None,
            serde=self._serde(serde, SerdeFormat.DEFAULT),
            return_result=False,
            logger=self.client.logger,
        )

    def broadcast(
        self,
        service_name: str,
        *,
        timeout: Union[float, None] = None,
        serde: Optional[SerdeFormat] = None,
    ) -> BroadcastProxy:
        """Call every running copy of one service::

            conn.broadcast("users", timeout=5).get_count()
            # {"myhost-0x3f9a": 3, "myhost-0x81c2": 5}

        Other services are never called, even if they have a method of the
        same name.  The keys are generated ids of the copies.  If a copy
        fails, its value is the exception.

        Args:
            service_name: The service to call.
            timeout:      Seconds to wait for each copy.  ``None`` waits forever.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return BroadcastProxy(
            conn=self,
            service_name=service_name,
            timeout=timeout,
            serde=self._serde(serde, SerdeFormat.DEFAULT),
            return_result=True,
            logger=self.client.logger,
        )

    def broadcast_nowait(
        self,
        service_name: str,
        *,
        serde: Optional[SerdeFormat] = None,
    ) -> BroadcastProxy:
        """Like :meth:`broadcast`, but do not wait and return nothing::

            conn.broadcast_nowait("users").clear_cache()

        Args:
            service_name: The service to call.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return BroadcastProxy(
            conn=self,
            service_name=service_name,
            timeout=None,
            serde=self._serde(serde, SerdeFormat.DEFAULT),
            return_result=False,
            logger=self.client.logger,
        )

    def stream(
        self,
        service_name: str,
        *,
        timeout: Union[float, None] = None,
        serde: Optional[SerdeFormat] = None,
    ) -> StreamProxy:
        """Send a generator chunk by chunk, waiting until each is handled::

            conn.stream("files").receive_chunk(data_source())

        All chunks go to the same copy of the service; streams take turns
        between copies.

        Args:
            service_name: The service to call.
            timeout:      Seconds to wait for each chunk.  ``None`` waits forever.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else OPAQUE.
        """
        return StreamProxy(
            conn=self,
            service_name=service_name,
            timeout=timeout,
            serde=self._serde(serde, SerdeFormat.OPAQUE),
            logger=self.client.logger,
        )

    def stream_nowait(
        self,
        service_name: str,
        *,
        serde: Optional[SerdeFormat] = None,
    ) -> StreamNowaitProxy:
        """Like :meth:`stream`, but do not wait for the chunks to be handled.
        They pile up if they are sent faster than that::

            conn.stream_nowait("files").receive_chunk(data_source())

        Args:
            service_name: The service to call.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else OPAQUE.
        """
        return StreamNowaitProxy(
            conn=self,
            service_name=service_name,
            timeout=None,
            serde=self._serde(serde, SerdeFormat.OPAQUE),
            logger=self.client.logger,
        )

    def bind(self, service_name: str) -> "BindedConnection":
        """The same calls, without repeating the service name::

            users = conn.bind("users")
            users.rpc(timeout=5).get_user(1)
            users.broadcast().get_count()
        """
        return BindedConnection(self, service_name)

    def _serde(
        self, given: Optional[SerdeFormat], default: SerdeFormat
    ) -> SerdeFormat:
        for serde in (given, self.client.serde):
            if serde is not None:
                return serde
        return default

    def wait_for_services(
        self,
        *services: str,
        timeout: Union[float, None] = None,
    ) -> None:
        """Wait until every named service is offered by a connected node.

        Args:
            *services: Service names to wait for.
            timeout:   Maximum seconds to wait.  ``None`` waits forever.

        Raises:
            TimeoutError: If a service is still missing after *timeout*.

        Example::

            conn.wait_for_services("users", "orders", timeout=30)
        """
        if not services:
            return
        client = self.client
        if client._disconnected or client._conn_num is None:
            err = client._connection_error
            if err is not None:
                raise err
            raise Disconnected("Client is not connected.")
        needed = set(services)
        wake = threading.Event()

        def _on_join(name: str) -> None:
            wake.set()

        # Register before the first read so a CONNECTED that races the check
        # still wakes us; then re-check membership after every wake.
        handlers = client._on_member_added_handlers
        handlers.append(_on_join)
        start = time.monotonic()
        try:
            while True:
                if client._disconnected or client._conn_num is None:
                    err = client._connection_error
                    if err is not None:
                        raise err
                    raise Disconnected(
                        "Client disconnected while waiting for services."
                    )
                missing = missing_services(client._conn_num, needed)
                if not missing:
                    return
                remaining = (
                    None
                    if timeout is None
                    else timeout - (time.monotonic() - start)
                )
                if remaining is not None and remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {timeout}s waiting for services: "
                        f"{missing}"
                    )
                wake.wait(timeout=min(SERVICES_POLL_S, remaining or SERVICES_POLL_S))
                wake.clear()
        finally:
            try:
                handlers.remove(_on_join)
            except ValueError:
                pass


class BindedConnection:
    """A connection bound to one service, see :meth:`ClientConnection.bind`."""

    def __init__(self, conn: "ClientConnection", service_name: str) -> None:
        service_prefix(service_name)  # Refuses an unusable name here.
        self._conn = conn
        self.service_name = service_name

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.service_name!r})"

    def rpc(
        self, *, timeout: Union[float, None] = None, serde: Optional[SerdeFormat] = None
    ) -> RpcProxy:
        """See :meth:`ClientConnection.rpc`."""
        return self._conn.rpc(self.service_name, timeout=timeout, serde=serde)

    def rpc_nowait(self, *, serde: Optional[SerdeFormat] = None) -> RpcProxy:
        """See :meth:`ClientConnection.rpc_nowait`."""
        return self._conn.rpc_nowait(self.service_name, serde=serde)

    def broadcast(
        self, *, timeout: Union[float, None] = None, serde: Optional[SerdeFormat] = None
    ) -> BroadcastProxy:
        """See :meth:`ClientConnection.broadcast`."""
        return self._conn.broadcast(self.service_name, timeout=timeout, serde=serde)

    def broadcast_nowait(
        self, *, serde: Optional[SerdeFormat] = None
    ) -> BroadcastProxy:
        """See :meth:`ClientConnection.broadcast_nowait`."""
        return self._conn.broadcast_nowait(self.service_name, serde=serde)

    def stream(
        self, *, timeout: Union[float, None] = None, serde: Optional[SerdeFormat] = None
    ) -> StreamProxy:
        """See :meth:`ClientConnection.stream`."""
        return self._conn.stream(self.service_name, timeout=timeout, serde=serde)

    def stream_nowait(
        self, *, serde: Optional[SerdeFormat] = None
    ) -> StreamNowaitProxy:
        """See :meth:`ClientConnection.stream_nowait`."""
        return self._conn.stream_nowait(self.service_name, serde=serde)
