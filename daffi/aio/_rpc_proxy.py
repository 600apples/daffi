"""
Async RPC proxies and the :class:`AsyncClientConnection` handle returned by
:meth:`~daffi.aio.app.AsyncClient.connect`.

Design notes
------------
``AsyncResponseNotifier``
    One per connection.  The native layer signals its fd whenever a
    response is parked; a ``loop.add_reader`` callback then takes the uuids
    that arrived and resolves only those futures.  One wakeup covers a
    burst of replies.

``AsyncRpcResult``
    Awaits its future (with a liveness-check timeout cap).

Proxy classes (``AsyncRpcProxy``, ``AsyncBroadcastProxy``, ``AsyncStreamProxy``,
``AsyncStreamNowaitProxy``)
    All ``__call__`` methods are ``async def``; otherwise the logic mirrors the
    sync counterparts verbatim.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import logging
import threading
from typing import TYPE_CHECKING, Union, List, Optional, Tuple

if TYPE_CHECKING:
    from daffi.aio.app import AsyncClient

from daffi._serialization import SerdeFormat, Serializer
from daffi.exceptions import (
    CallTimeout,
    Disconnected,
    Evicted,
    TransmissionFailure,
)
from daffi.utils.misc import iterable
from daffi._wakeup import WakeupFd
from daffi._bindings import (
    send_message_from_client,
    get_message_from_client_store,
    drain_parked_responses,
    expire_message,
    set_response_fd,
    get_available_members,
    invalidate_members,
    missing_members,
    MessageFlag,
)
from daffi._rpc_proxy import (
    SERVICES_POLL_S,
    Turns,
    _full_name,
    missing_services,
    nodes_offering,
    service_prefix,
    coerce_timeout,
    system_exception_handler,
    RpcResult,
    connection_lost_error,
    unpack_response,
)


async def _offload(client: "AsyncClient", fn, *args):
    """Run a blocking native send on the client's send executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(client._send_executor(), fn, *args)


async def _aiter_chunks(gen):
    """Yield chunks without blocking the loop on a synchronous generator."""
    if inspect.isasyncgen(gen) or hasattr(gen, "__aiter__"):
        async for chunk in gen:
            yield chunk
        return
    if not iterable(gen):
        yield gen
        return
    if isinstance(gen, (list, tuple)):
        # Nothing to compute: no executor hop per chunk.
        for chunk in gen:
            yield chunk
        return
    it = iter(gen)

    def _next():
        try:
            return True, next(it)
        except StopIteration:
            return False, None

    loop = asyncio.get_running_loop()
    while True:
        ok, chunk = await loop.run_in_executor(None, _next)
        if not ok:
            return
        yield chunk


# ---------------------------------------------------------------------------
# AsyncResponseNotifier
# ---------------------------------------------------------------------------


class AsyncResponseNotifier:
    """Per-connection response router for asyncio waiters.

    Lives on the event loop: futures are created, resolved and dropped only
    from the loop thread, so no lock is needed around them.  Closing it
    fails every waiter left, the way the sync wait reports a closed store.
    """

    _instances: dict[int, "AsyncResponseNotifier"] = {}
    _instances_lock = threading.Lock()

    def __init__(self, conn_num: int, loop: asyncio.AbstractEventLoop) -> None:
        self._conn_num = conn_num
        self._wakeup = WakeupFd()
        self._loop = loop
        self._futures: dict[int, asyncio.Future] = {}
        self._closed = False
        set_response_fd(conn_num, self._wakeup.write_fd)
        loop.add_reader(self._wakeup.read_fd, self._on_readable)

    def _on_readable(self) -> None:
        self._wakeup.drain()
        batch = drain_parked_responses(self._conn_num)
        if batch == "disconnected":
            self._fail_pending(batch)
            return
        for uuid in batch:
            fut = self._futures.get(uuid)
            if fut is None or fut.done():
                continue
            res = get_message_from_client_store(uuid, self._conn_num)
            if res is not None:
                fut.set_result(res)

    def expect(self, uuid: int) -> asyncio.Future:
        """A future resolved with the native result tuple (or reason string,
        or lifecycle error) for *uuid*."""
        fut = self._loop.create_future()
        self._futures[uuid] = fut
        if self._closed:
            fut.set_result("disconnected")
            return fut
        # The response may have been parked before this future existed.
        res = get_message_from_client_store(uuid, self._conn_num)
        if res is not None:
            fut.set_result(res)
        return fut

    def forget(self, uuid: int) -> None:
        self._futures.pop(uuid, None)

    @classmethod
    def register(cls, conn_num: int) -> "AsyncResponseNotifier":
        """Create and register a notifier.  A stale one for the same handle
        is closed after the new fd is installed, so the native layer never
        holds a closed descriptor."""
        notifier = cls(conn_num, asyncio.get_running_loop())
        with cls._instances_lock:
            old = cls._instances.pop(conn_num, None)
            cls._instances[conn_num] = notifier
        if old is not None:
            old._close()
        return notifier

    @classmethod
    def unregister(cls, conn_num: int) -> None:
        """Withdraw the fd from the native layer, then close the notifier."""
        with cls._instances_lock:
            n = cls._instances.pop(conn_num, None)
        if n is not None:
            set_response_fd(conn_num, -1)
            n._close()

    @classmethod
    def for_conn(cls, conn_num: int) -> Optional["AsyncResponseNotifier"]:
        with cls._instances_lock:
            return cls._instances.get(conn_num)

    @classmethod
    def signal_lifecycle_error(cls, conn_num: int, err: Exception) -> None:
        """Fail every pending waiter of *conn_num* with *err*."""
        with cls._instances_lock:
            n = cls._instances.get(conn_num)
        if n is not None:
            n._fail_pending(err)

    def _fail_pending(self, outcome) -> None:
        """Resolve every waiter still pending with *outcome* (a reason
        string or an exception), on the loop thread."""

        def _fail() -> None:
            for fut in self._futures.values():
                if not fut.done():
                    fut.set_result(outcome)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            _fail()
            return
        try:
            self._loop.call_soon_threadsafe(_fail)
        except RuntimeError:
            pass  # the loop is closed: nobody is waiting any more

    def _close(self) -> None:
        self._closed = True
        try:
            self._loop.remove_reader(self._wakeup.read_fd)
        except Exception:
            pass
        self._wakeup.close()
        self._fail_pending("disconnected")


# ---------------------------------------------------------------------------
# AsyncRpcResult
# ---------------------------------------------------------------------------


class AsyncRpcResult:
    """Async counterpart of :class:`~daffi._rpc_proxy.RpcResult`."""

    _LIVENESS_INTERVAL = RpcResult._LIVENESS_INTERVAL

    def __init__(
        self,
        conn_num: int,
        uuid: int,
        ts: int,
        timeout: int,
        receivers: Optional[set] = None,
        proxy=None,
        serde: Optional[int] = None,
    ) -> None:
        self.conn_num = conn_num
        self.uuid = uuid
        self.send_ts = ts
        self.timeout = timeout
        self.receivers = receivers
        self.proxy = proxy
        self.serde = serde
        self._started = time.monotonic()

    async def result(self) -> Tuple[bytes, int, int]:
        """Await the response and return ``(data, flag, serde)``.

        Every exit other than a delivered response, cancellation included,
        expires the uuid so a late response is dropped instead of parked.
        """
        notifier = AsyncResponseNotifier.for_conn(self.conn_num)
        if notifier is None:
            raise connection_lost_error(False)
        fut = notifier.expect(self.uuid)
        deadline = self._started + self.timeout if self.timeout > 0 else None
        try:
            while not fut.done():
                wait = self._LIVENESS_INTERVAL if self.receivers else None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise CallTimeout(
                            call=(
                                str(self.proxy)
                                if self.proxy
                                else f"(uuid: {self.uuid})"
                            ),
                            timeout=self.timeout,
                            elapsed=time.monotonic() - self._started,
                            receivers=self.receivers or None,
                        )
                    wait = remaining if wait is None else min(wait, remaining)
                if wait is None:
                    await fut
                else:
                    await asyncio.wait((fut,), timeout=wait)
                if not fut.done() and self.receivers:
                    self._check_receivers()
        except BaseException:
            expire_message(self.uuid, self.conn_num)
            raise
        finally:
            notifier.forget(self.uuid)
        return self._outcome(fut.result())

    def _outcome(self, res) -> Tuple[bytes, int, int]:
        if isinstance(res, BaseException):
            raise res
        if isinstance(res, str):
            name = self.proxy.conn.client.name if self.proxy else None
            raise connection_lost_error(res == "evicted", name)
        return unpack_response(res, self.serde)

    def _check_receivers(self) -> None:
        if missing := set(missing_members(self.conn_num, self.receivers)):
            raise TransmissionFailure(
                f"The anticipated receivers(s) {missing} unexpectedly"
                f" disconnected, causing an interruption in the awaiting"
                f" result of {self.proxy}."
                f" All receivers: {self.receivers}"
            )


# ---------------------------------------------------------------------------
# _AsyncBoundRpc — immutable single-call object returned by AsyncRpcProxy.__getattr__
# ---------------------------------------------------------------------------


class _AsyncBoundRpc:
    """Immutable callable that wraps one (proxy, func_name) pair.

    Created by :meth:`AsyncRpcProxy.__getattr__` and immediately awaited::

        await proxy.multiply(6, 7)
        # __getattr__('multiply') → _AsyncBoundRpc(proxy, 'multiply')
        # _AsyncBoundRpc.__call__(6, 7) → sends the RPC

    Because ``func_name`` is stored on *this* object (not on the shared proxy),
    any number of these can be created from the same proxy and gathered
    concurrently without race conditions.
    """

    __slots__ = ("_proxy", "_func_name")

    def __init__(self, proxy: "AsyncRpcProxy", func_name: str) -> None:
        self._proxy = proxy
        self._func_name = func_name

    def __str__(self) -> str:
        req_name = "rpc call" if self._proxy.return_result else "rpc_nowait"
        return f"{req_name}(fn: {self._func_name!r})"

    __repr__ = __str__

    async def __call__(self, *args, **kwargs):
        await self._proxy.conn._ensure_connected()
        if self._proxy.return_result:
            return await self._proxy._process_rpc(self._func_name, *args, **kwargs)
        else:
            await self._proxy._process_nowait(self._func_name, *args, **kwargs)


# ---------------------------------------------------------------------------
# AsyncRpcProxy
# ---------------------------------------------------------------------------


class AsyncRpcProxy:
    """Async lazy call builder returned by :meth:`~AsyncClientConnection.rpc`
    and :meth:`~AsyncClientConnection.rpc_nowait`.

    Attribute access returns a lightweight :class:`_AsyncBoundRpc` object that
    closes over the function name at capture time.  The proxy itself is never
    mutated after construction, so the same instance can be shared safely
    across any number of concurrent coroutines::

        proxy = conn.rpc("calc", timeout=5)
        # All three coroutines are safe to gather — no shared mutable state:
        results = await asyncio.gather(
            proxy.echo("a"),
            proxy.echo("b"),
            proxy.multiply(3, 4),
        )
    """

    def __init__(
        self,
        conn: "AsyncClientConnection",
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

    def __str__(self) -> str:
        return "rpc call" if self.return_result else "rpc_nowait"

    __repr__ = __str__

    def __getattr__(self, item: str) -> "_AsyncBoundRpc":
        # Return a new immutable callable that closes over `item` by value.
        # The proxy itself is NOT mutated — concurrent coroutines that hold a
        # reference to this proxy are completely isolated from each other.
        return _AsyncBoundRpc(self, _full_name(self._prefix, item))

    async def _process_rpc(self, func_name: str, *args, **kwargs):
        conn_num = self.conn.client._conn_num
        data, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        label = f"rpc call(fn: {func_name!r})"
        with system_exception_handler(
            f"Unable to proceed with {label}: {{}}", TransmissionFailure, conn_num
        ):
            uuid, ts, found_receiver = await _offload(
                self.conn.client,
                self.conn._turns.send,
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
                ),
            )
        found_receivers = {found_receiver} if found_receiver else None
        if not found_receivers:
            members = (
                ""
                if not (_m := get_available_members(conn_num))
                else f"\nAvailable receivers: {_m}"
            )
            raise TransmissionFailure(f"No receivers found for {label}." + members)
        result = AsyncRpcResult(
            conn_num=conn_num,
            uuid=uuid,
            ts=ts,
            timeout=self.timeout,
            receivers=found_receivers,
            proxy=self,
            serde=self.serde,
        )
        data, flag, serde = await result.result()
        return Serializer.unpack_result(serde, data)

    async def _process_nowait(self, func_name: str, *args, **kwargs):
        """Send one fire-and-forget call with exactly these arguments."""
        conn_num = self.conn.client._conn_num
        label = f"rpc_nowait(fn: {func_name!r})"
        payload, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        with system_exception_handler(
            f"Unable to proceed with {label}: {{}}", TransmissionFailure, conn_num
        ):
            uuid, ts, found_receiver = await _offload(
                self.conn.client,
                self.conn._turns.send,
                conn_num,
                func_name,
                lambda receiver: send_message_from_client(
                    data=payload,
                    flag=MessageFlag.REQUEST,
                    serde=self.serde,
                    receiver=receiver,
                    func_name=func_name,
                    return_result=self.return_result,
                    conn_num=conn_num,
                    is_bytes=is_bytes,
                ),
            )
        if not found_receiver:
            members = (
                ""
                if not (_m := get_available_members(conn_num))
                else f"\nAvailable receivers: {_m}"
            )
            raise TransmissionFailure(f"No receivers found for {label}." + members)

    @classmethod
    def _process_client_handshake(
        cls, conn_num: int, names: "list[str]"
    ) -> dict:
        """Sync handshake — delegates to the sync ``RpcProxy`` implementation.

        Called via ``loop.run_in_executor`` so it does not block the event
        loop.  The executor thread waits in the native layer, which hands it
        the response directly.
        """
        from daffi._rpc_proxy import RpcProxy as _SyncRpcProxy

        return _SyncRpcProxy._process_client_handshake(conn_num, names)


# ---------------------------------------------------------------------------
# _AsyncBoundBroadcast — immutable callable returned by AsyncBroadcastProxy.__getattr__
# ---------------------------------------------------------------------------


class _AsyncBoundBroadcast:
    """Immutable callable that wraps one (broadcast_proxy, func_name) pair.

    Created by :meth:`AsyncBroadcastProxy.__getattr__` — func_name is frozen
    at capture time so concurrent coroutines are fully isolated.
    """

    __slots__ = ("_proxy", "_func_name")

    def __init__(self, proxy: "AsyncBroadcastProxy", func_name: str) -> None:
        self._proxy = proxy
        self._func_name = func_name

    def __str__(self) -> str:
        kind = "broadcast" if self._proxy.return_result else "broadcast_nowait"
        return f"{kind}(fn: {self._func_name!r})"

    __repr__ = __str__

    async def __call__(self, *args, **kwargs):
        await self._proxy.conn._ensure_connected()
        if self._proxy.return_result:
            return await self._proxy._process_broadcast(self._func_name, *args, **kwargs)
        await self._proxy._process_broadcast_nowait(self._func_name, *args, **kwargs)


# ---------------------------------------------------------------------------
# AsyncBroadcastProxy
# ---------------------------------------------------------------------------


class AsyncBroadcastProxy:
    """Async counterpart of :class:`~daffi._rpc_proxy.BroadcastProxy`.

    The proxy itself is immutable after construction.  :meth:`__getattr__`
    returns a :class:`_AsyncBoundBroadcast` that closes over the function name,
    so the same proxy can be shared across concurrent coroutines safely.
    """

    def __init__(
        self,
        conn: "AsyncClientConnection",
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

    def __getattr__(self, item: str) -> "_AsyncBoundBroadcast":
        return _AsyncBoundBroadcast(self, _full_name(self._prefix, item))

    def _resolve_receivers(self, conn_num: int, func_name: str) -> List[str]:
        """Every running copy of the service that offers *func_name*."""
        # A node can change its methods without an event that drops the cache.
        invalidate_members(conn_num)
        return nodes_offering(conn_num, func_name, self.conn.client.name)

    async def _process_broadcast(self, func_name: str, *args, **kwargs) -> dict:
        conn_num = self.conn.client._conn_num
        data, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        receivers = self._resolve_receivers(conn_num, func_name)
        if not receivers:
            available = [m["name"] for m in get_available_members(conn_num)]
            raise TransmissionFailure(
                f"No receivers found for broadcast(fn={func_name!r})."
                + (f"\nAvailable peers: {available}" if available else "")
            )
        pending: dict[str, AsyncRpcResult] = {}
        sent: list = []
        try:
            try:
                await _offload(
                    self.conn.client,
                    lambda: self._send_each(
                        "broadcast",
                        receivers,
                        sent,
                        data,
                        is_bytes,
                        func_name,
                        True,
                        conn_num,
                    ),
                )
            finally:
                for receiver_name, uuid, ts, found in sent:
                    if found:
                        pending[receiver_name] = AsyncRpcResult(
                            conn_num=conn_num,
                            uuid=uuid,
                            ts=ts,
                            timeout=self.timeout,
                            receivers={receiver_name},
                            serde=self.serde,
                        )
            for receiver_name, _, _, found in sent:
                if not found:
                    self.logger.warning(
                        f"broadcast: receiver {receiver_name!r} not reachable, skipping."
                    )

            async def _take(name: str, rpc_result: AsyncRpcResult):
                try:
                    result_data, _, serde_r = await rpc_result.result()
                    return name, Serializer.unpack_result(serde_r, result_data)
                except Exception as exc:
                    return name, exc

            items = list(pending.items())
            pending.clear()
            gathered = await asyncio.gather(
                *[_take(name, rpc_result) for name, rpc_result in items]
            )
            return dict(gathered)
        finally:
            # Requests nobody will wait for any more keep their uuid taken
            # until expired.
            for rpc_result in pending.values():
                expire_message(rpc_result.uuid, conn_num)

    async def _process_broadcast_nowait(self, func_name: str, *args, **kwargs) -> None:
        conn_num = self.conn.client._conn_num
        data, is_bytes = Serializer.serialize(self.serde, *args, **kwargs)
        receivers = self._resolve_receivers(conn_num, func_name)
        if not receivers:
            available = [m["name"] for m in get_available_members(conn_num)]
            raise TransmissionFailure(
                f"No receivers found for broadcast_nowait(fn={func_name!r})."
                + (f"\nAvailable peers: {available}" if available else "")
            )
        await _offload(
            self.conn.client,
            lambda: self._send_each(
                "broadcast_nowait", receivers, [], data, is_bytes, func_name, False, conn_num
            ),
        )

    def _send_each(
        self,
        label: str,
        receivers: List[str],
        sent: list,
        data,
        is_bytes: bool,
        func_name: str,
        return_result: bool,
        conn_num: int,
    ) -> None:
        """Send one request per receiver, in order, in a single executor hop.

        Appends ``(receiver, uuid, ts, found)`` to *sent* as it goes, so the
        caller still sees the requests sent before one that failed.
        """
        for receiver_name in receivers:
            with system_exception_handler(
                f"Unable to dispatch {label} to {receiver_name!r}: {{}}",
                TransmissionFailure,
                conn_num,
            ):
                uuid, ts, found = send_message_from_client(
                    data=data,
                    flag=MessageFlag.REQUEST,
                    serde=self.serde,
                    receiver=receiver_name,
                    func_name=func_name,
                    return_result=return_result,
                    conn_num=conn_num,
                    is_bytes=is_bytes,
                )
            sent.append((receiver_name, uuid, ts, found))


# ---------------------------------------------------------------------------
# Async stream proxies
# ---------------------------------------------------------------------------


class _AsyncStreamBase:
    """Shared init for the two async stream variants.

    Like :class:`AsyncRpcProxy`, the stream proxy itself is immutable after
    construction.  :meth:`__getattr__` returns a :class:`_AsyncBoundStream`
    that closes over the function name — safe to use concurrently.
    """

    def __init__(
        self,
        conn: "AsyncClientConnection",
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

    def __getattr__(self, item: str) -> "_AsyncBoundStream":
        return _AsyncBoundStream(self, _full_name(self._prefix, item))

    async def _send_chunk(
        self, func_name: str, conn_num: int, node: str, chunk, return_result: bool
    ) -> Tuple[int, int, str]:
        """See :meth:`daffi._rpc_proxy._StreamBase._send_chunk`."""
        label = f"{self.__class__.__name__}(fn: {func_name!r})"
        data, is_bytes = Serializer.serialize(self.serde, chunk)
        with system_exception_handler(
            f"Unable to stream to {label}: {{}}", TransmissionFailure, conn_num
        ):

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

            uuid, ts, found_receiver = await (
                _offload(self.conn.client, send, node)
                if node
                else _offload(
                    self.conn.client, self.conn._turns.send, conn_num, func_name, send
                )
            )
        if not found_receiver:
            members = (
                ""
                if not (_m := get_available_members(conn_num))
                else f"\nAvailable receivers: {_m}"
            )
            raise TransmissionFailure(f"No receiver found for {label}." + members)
        return uuid, ts, found_receiver


class _AsyncBoundStream:
    """Immutable callable returned by :meth:`_AsyncStreamBase.__getattr__`.

    Closes over ``func_name`` at creation time — concurrent streams on the
    same parent proxy don't share any mutable state.
    """

    __slots__ = ("_proxy", "_func_name")

    def __init__(self, proxy: "_AsyncStreamBase", func_name: str) -> None:
        self._proxy = proxy
        self._func_name = func_name

    def __str__(self) -> str:
        return f"{self._proxy.__class__.__name__}(fn: {self._func_name!r})"

    __repr__ = __str__

    async def __call__(self, gen) -> None:
        raise NotImplementedError("Use AsyncStreamProxy or AsyncStreamNowaitProxy.")


class AsyncStreamProxy(_AsyncStreamBase):
    """Async backpressure stream — waits for ack before sending next chunk::

    await conn.stream("calc").receive_chunk(data_source())
    """

    def __getattr__(self, item: str) -> "_AsyncBoundStreamBlocking":
        return _AsyncBoundStreamBlocking(self, _full_name(self._prefix, item))


class _AsyncBoundStreamBlocking(_AsyncBoundStream):
    """Bound call for :class:`AsyncStreamProxy` — awaits each chunk ack."""

    async def __call__(self, gen) -> None:  # type: ignore[override]
        await self._proxy.conn._ensure_connected()
        conn_num = self._proxy.conn.client._conn_num
        node = ""  # Chosen by the first chunk; the others follow it.
        async for chunk in _aiter_chunks(gen):
            uuid, ts, node = await self._proxy._send_chunk(
                self._func_name, conn_num, node, chunk, return_result=True
            )
            await AsyncRpcResult(
                conn_num=conn_num,
                uuid=uuid,
                ts=ts,
                timeout=self._proxy.timeout,
                receivers={node},
                proxy=self._proxy,
                serde=self._proxy.serde,
            ).result()


class AsyncStreamNowaitProxy(_AsyncStreamBase):
    """Async fire-and-forget stream — sends each chunk without waiting::

    await conn.stream_nowait("calc").receive_chunk(data_source())
    """

    def __getattr__(self, item: str) -> "_AsyncBoundStreamNowait":
        return _AsyncBoundStreamNowait(self, _full_name(self._prefix, item))


class _AsyncBoundStreamNowait(_AsyncBoundStream):
    """Bound call for :class:`AsyncStreamNowaitProxy` — fire-and-forget."""

    async def __call__(self, gen) -> None:  # type: ignore[override]
        await self._proxy.conn._ensure_connected()
        conn_num = self._proxy.conn.client._conn_num
        node = ""  # Chosen by the first chunk; the others follow it.
        async for chunk in _aiter_chunks(gen):
            _, _, node = await self._proxy._send_chunk(
                self._func_name, conn_num, node, chunk, return_result=False
            )


# ---------------------------------------------------------------------------
# AsyncClientConnection
# ---------------------------------------------------------------------------


class AsyncClientConnection:
    """What :meth:`~daffi.aio.AsyncClient.connect` returns.

    Every call names the service first, then the method::

        user = await conn.rpc("users", timeout=5).get_user(1)
        counts = await conn.broadcast("users").get_count()

    * :meth:`rpc`, :meth:`rpc_nowait`: one running copy of the service, in turn
    * :meth:`broadcast`, :meth:`broadcast_nowait`: every running copy of it
    * :meth:`stream`, :meth:`stream_nowait`: a generator, to one copy

    Calls raise :class:`~daffi.exceptions.TransmissionFailure` if no node
    offers the method.  :meth:`bind` saves repeating the service name.
    """

    def __init__(self, client: "AsyncClient") -> None:
        self.client = client
        self._turns = Turns(client)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _ensure_connected(self) -> None:
        """Detect a background disconnect and attempt one reconnect."""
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
        if not await client._try_reconnect():
            raise TransmissionFailure(
                "Client was disconnected and the reconnect attempt failed."
            )

    # ------------------------------------------------------------------
    # Event handler registration (delegates to the underlying client)
    # ------------------------------------------------------------------

    def on_member_added(self, handler):
        """Register *handler* to be called whenever a peer joins the network.

        Delegates to :meth:`~daffi.app.AsyncClient.on_member_added` on the
        underlying client.  Can be used as a decorator or a plain call.
        """
        return self.client.on_member_added(handler)

    def on_member_removed(self, handler):
        """Register *handler* to be called whenever a peer leaves the network.

        Delegates to :meth:`~daffi.app.AsyncClient.on_member_removed` on the
        underlying client.  Can be used as a decorator or a plain call.
        """
        return self.client.on_member_removed(handler)

    def rpc(
        self,
        service_name: str,
        *,
        timeout: Union[float, None] = None,
        serde: Optional[SerdeFormat] = None,
    ) -> AsyncRpcProxy:
        """Call one running copy of a service and return the result::

            await conn.rpc("users", timeout=5).get_user(1)

        If several copies run, they take turns (round-robin).

        Args:
            service_name: The service to call.
            timeout:      Seconds to wait for the result.  ``None`` waits forever.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return AsyncRpcProxy(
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
    ) -> AsyncRpcProxy:
        """Like :meth:`rpc`, but do not wait and return nothing::

            await conn.rpc_nowait("users").log_visit(1)

        Args:
            service_name: The service to call.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return AsyncRpcProxy(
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
    ) -> AsyncBroadcastProxy:
        """Call every running copy of one service::

            await conn.broadcast("users", timeout=5).get_count()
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
        return AsyncBroadcastProxy(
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
    ) -> AsyncBroadcastProxy:
        """Like :meth:`broadcast`, but do not wait and return nothing::

            await conn.broadcast_nowait("users").clear_cache()

        Args:
            service_name: The service to call.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else MSGPACK.
        """
        return AsyncBroadcastProxy(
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
    ) -> AsyncStreamProxy:
        """Send a generator chunk by chunk, waiting until each is handled::

            await conn.stream("files").receive_chunk(data_source())

        All chunks go to the same copy of the service; streams take turns
        between copies.

        Args:
            service_name: The service to call.
            timeout:      Seconds to wait for each chunk.  ``None`` waits forever.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else OPAQUE.
        """
        return AsyncStreamProxy(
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
    ) -> AsyncStreamNowaitProxy:
        """Like :meth:`stream`, but do not wait for the chunks to be handled.
        They pile up if they are sent faster than that::

            await conn.stream_nowait("files").receive_chunk(data_source())

        Args:
            service_name: The service to call.
            serde:        Serialisation format.  Defaults to the client's ``serde=``,
                          else OPAQUE.
        """
        return AsyncStreamNowaitProxy(
            conn=self,
            service_name=service_name,
            timeout=None,
            serde=self._serde(serde, SerdeFormat.OPAQUE),
            logger=self.client.logger,
        )

    def bind(self, service_name: str) -> "AsyncBindedConnection":
        """The same calls, without repeating the service name::

            users = conn.bind("users")
            await users.rpc(timeout=5).get_user(1)
            await users.broadcast().get_count()
        """
        return AsyncBindedConnection(self, service_name)

    def _serde(
        self, given: Optional[SerdeFormat], default: SerdeFormat
    ) -> SerdeFormat:
        for serde in (given, self.client.serde):
            if serde is not None:
                return serde
        return default

    async def wait_for_services(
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

            await conn.wait_for_services("users", "orders", timeout=30)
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
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()

        def _on_join(name: str) -> None:
            # Sync or executor-run handlers must schedule onto the waiter's loop.
            loop.call_soon_threadsafe(wake.set)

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
                pause = min(SERVICES_POLL_S, remaining or SERVICES_POLL_S)
                try:
                    await asyncio.wait_for(wake.wait(), timeout=pause)
                except asyncio.TimeoutError:
                    pass
                wake.clear()
        finally:
            try:
                handlers.remove(_on_join)
            except ValueError:
                pass


class AsyncBindedConnection:
    """A connection bound to one service, see :meth:`AsyncClientConnection.bind`."""

    def __init__(self, conn: "AsyncClientConnection", service_name: str) -> None:
        service_prefix(service_name)  # Refuses an unusable name here.
        self._conn = conn
        self.service_name = service_name

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.service_name!r})"

    def rpc(
        self, *, timeout: Union[float, None] = None, serde: Optional[SerdeFormat] = None
    ) -> AsyncRpcProxy:
        """See :meth:`AsyncClientConnection.rpc`."""
        return self._conn.rpc(self.service_name, timeout=timeout, serde=serde)

    def rpc_nowait(self, *, serde: Optional[SerdeFormat] = None) -> AsyncRpcProxy:
        """See :meth:`AsyncClientConnection.rpc_nowait`."""
        return self._conn.rpc_nowait(self.service_name, serde=serde)

    def broadcast(
        self, *, timeout: Union[float, None] = None, serde: Optional[SerdeFormat] = None
    ) -> AsyncBroadcastProxy:
        """See :meth:`AsyncClientConnection.broadcast`."""
        return self._conn.broadcast(self.service_name, timeout=timeout, serde=serde)

    def broadcast_nowait(
        self, *, serde: Optional[SerdeFormat] = None
    ) -> AsyncBroadcastProxy:
        """See :meth:`AsyncClientConnection.broadcast_nowait`."""
        return self._conn.broadcast_nowait(self.service_name, serde=serde)

    def stream(
        self, *, timeout: Union[float, None] = None, serde: Optional[SerdeFormat] = None
    ) -> AsyncStreamProxy:
        """See :meth:`AsyncClientConnection.stream`."""
        return self._conn.stream(self.service_name, timeout=timeout, serde=serde)

    def stream_nowait(
        self, *, serde: Optional[SerdeFormat] = None
    ) -> AsyncStreamNowaitProxy:
        """See :meth:`AsyncClientConnection.stream_nowait`."""
        return self._conn.stream_nowait(self.service_name, serde=serde)
