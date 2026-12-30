"""
Async integration test for ClientMessageStore — concurrent in-flight RPCs.

With the old modulo-2048 fixed array, two in-flight RPCs whose UUIDs differed
by exactly 2048 would hash to the same slot (StoreFull) and one response was
silently dropped.

With the new AutoHashMap implementation every UUID occupies a distinct entry,
so all concurrent requests are delivered successfully regardless of their
UUID values.

This test:
  1. Sends two concurrent requests and verifies BOTH responses arrive.
  2. Confirms the connection remains usable after high concurrency.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp

import pytest

from .conftest import (
    HOST,
    TIMEOUT,
    wait_for_port,
    wait_for_services,
    silence_subprocess,
    quiet_kill,
)

OVERFLOW = "overflow-aio-svc"


class _AsyncBarrier2:
    """Two-party asyncio barrier compatible with Python 3.10.

    ``asyncio.Barrier`` exists only on 3.11+; this mirrors the sync test's
    ``threading.Barrier(2)`` so both hold_echo calls release together.
    """

    def __init__(self) -> None:
        self._n = 0
        self._lock = asyncio.Lock()
        self._event = asyncio.Event()

    async def wait(self) -> None:
        async with self._lock:
            self._n += 1
            if self._n >= 2:
                self._event.set()
        await self._event.wait()


def _proc_service_overflow(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        from daffi import SerdeFormat, TCPTransport
        from daffi.aio import AsyncService

        svc = AsyncService(OVERFLOW)
        _barrier = _AsyncBarrier2()

        @svc.callback
        async def hold_echo(payload):
            """Block until two callers have sent, then return."""
            await _barrier.wait()
            return payload

        @svc.callback
        async def fast_echo(payload):
            return payload

        await svc.start(
            TCPTransport(HOST, port),
            workers=4,
            runtime=runtime,
            serdes=SerdeFormat.ALL,
        )
        await svc.join()

    asyncio.run(_main())


@pytest.fixture
def overflow_service(free_port):
    proc = mp.Process(
        target=_proc_service_overflow,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port, proc=proc)
    wait_for_services(free_port, OVERFLOW)
    yield free_port
    quiet_kill(proc)


@pytest.mark.asyncio
class TestStoreOverflowAsync:

    async def test_concurrent_requests_both_succeed(self, overflow_service):
        """Both concurrent in-flight requests must deliver their responses.

        Previously the 2048-slot modulo store would drop one response when two
        UUIDs collided at the same hash slot.  With AutoHashMap every UUID is
        stored in a distinct bucket — both responses are delivered.
        """
        from daffi.aio import AsyncClient
        from daffi import TCPTransport
        from daffi.aio._rpc_proxy import AsyncRpcResult
        from daffi._bindings import send_message_from_client, MessageFlag
        from daffi._serialization import Serializer, SerdeFormat

        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, overflow_service), runtime=active_runtime()
        )
        conn_num = client._conn_num

        try:
            # Send two concurrent hold_echo requests without registering async
            # waiters so neither is fetched from the store until we explicitly
            # poll below.
            data_a, ib_a = Serializer.serialize(SerdeFormat.PICKLE, "payload-a")
            uuid_a, ts_a, found_a = send_message_from_client(
                data=data_a,
                flag=MessageFlag.REQUEST,
                serde=SerdeFormat.PICKLE,
                receiver="",
                func_name=f"{OVERFLOW}.hold_echo",
                return_result=True,
                conn_num=conn_num,
                is_bytes=ib_a,
            )
            assert found_a, "No receiver found for hold_echo"

            data_b, ib_b = Serializer.serialize(SerdeFormat.PICKLE, "payload-b")
            uuid_b, ts_b, found_b = send_message_from_client(
                data=data_b,
                flag=MessageFlag.REQUEST,
                serde=SerdeFormat.PICKLE,
                receiver="",
                func_name=f"{OVERFLOW}.hold_echo",
                return_result=True,
                conn_num=conn_num,
                is_bytes=ib_b,
            )
            assert found_b, "No receiver found for hold_echo"

            # The two UUIDs must be distinct (no wrap-around for this small test).
            assert uuid_a != uuid_b, "UUIDs must differ for a valid concurrency test"

            # Wait for the service barrier to release and both responses to arrive.
            await asyncio.sleep(0.5)

            # Both responses must be in the store — neither should time out.
            timeout_s = 3
            results = []
            for uuid, ts in [(uuid_a, ts_a), (uuid_b, ts_b)]:
                res = await AsyncRpcResult(
                    conn_num=conn_num,
                    uuid=uuid,
                    ts=ts,
                    timeout=timeout_s,
                ).result()
                results.append(Serializer.deserialize(res[2], res[0])[0][0])

            assert set(results) == {
                "payload-a",
                "payload-b",
            }, f"Expected both payloads delivered, got: {results}"

            # Connection must still be alive.
            result = await conn.rpc(OVERFLOW, timeout=TIMEOUT).fast_echo("still-alive")
            assert result == "still-alive"
        finally:
            await client.stop()
