"""
Async integration tests for multi-chunk (stream) data-integrity transfer.

Mirrors tests/integration/test_chunked.py using daffi.aio.
Uses ``await conn.stream()`` and ``conn.stream_nowait()`` with OPAQUE serde.
"""

from __future__ import annotations
from tests.conftest import active_runtime

import asyncio
import multiprocessing as mp
import pickle

import pytest

from daffi import SerdeFormat, TCPTransport
from daffi.aio import AsyncClient, AsyncService

from .conftest import (
    HOST,
    SERVICE,
    TIMEOUT,
    proc_router,
    quiet_kill,
    silence_subprocess,
    wait_for_port,
    wait_for_services,
)

CHUNK_SIZE = 64 * 1024
LARGE_N = 200_000


# ── subprocess: service with chunked-assembly methods ─────────────────────────


def _chunk_service() -> AsyncService:
    service = AsyncService(SERVICE)
    _buf: list[bytes] = []

    @service.callback
    async def receive_chunk(chunk: bytes) -> None:
        _buf.append(chunk)

    @service.callback
    async def get_result() -> bytes:
        data = b"".join(_buf)
        _buf.clear()
        return data

    return service


def _proc_service(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        service = _chunk_service()
        # One worker: the chunks are appended in the order they arrive.
        await service.start(TCPTransport(HOST, port), workers=1, runtime=runtime)
        await service.join()

    asyncio.run(_main())


def _proc_routed_service(runtime: str, port: int) -> None:
    silence_subprocess(runtime)

    async def _main():
        service = _chunk_service()
        await service.connect_to_router(
            TCPTransport(HOST, port), workers=1, runtime=runtime
        )
        await service.join()

    asyncio.run(_main())


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def direct_svc(free_port):
    proc = mp.Process(
        target=_proc_service,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    proc.start()
    wait_for_port(free_port)
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(proc)


@pytest.fixture
def router_service(free_port):
    rproc = mp.Process(
        target=proc_router,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    rproc.start()
    wait_for_port(free_port)

    wproc = mp.Process(
        target=_proc_routed_service,
        args=(
            active_runtime(),
            free_port,
        ),
        daemon=True,
    )
    wproc.start()
    wait_for_services(free_port, SERVICE)
    yield free_port
    quiet_kill(wproc)
    quiet_kill(rproc)


# ── helpers ───────────────────────────────────────────────────────────────────


async def _transfer(conn, payload_obj: object, nowait: bool = False) -> object:
    """Pickle *payload_obj*, split into CHUNK_SIZE chunks, stream to service,
    retrieve assembled bytes and unpickle."""
    raw = pickle.dumps(payload_obj)
    chunks = [raw[i : i + CHUNK_SIZE] for i in range(0, len(raw), CHUNK_SIZE)]

    for chunk in chunks:
        if nowait:
            # stream_nowait().__call__ is async too — await sends the chunk
            # without waiting for a remote acknowledgement.
            await conn.stream_nowait(SERVICE, serde=SerdeFormat.OPAQUE).receive_chunk(
                chunk
            )
        else:
            await conn.stream(SERVICE, serde=SerdeFormat.OPAQUE).receive_chunk(chunk)

    assembled: bytes = await conn.rpc(
        SERVICE, timeout=TIMEOUT, serde=SerdeFormat.PICKLE
    ).get_result()
    return pickle.loads(assembled)


# ── tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestChunkedDirectAsync:

    async def test_small_list(self, direct_svc):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, direct_svc), runtime=active_runtime()
        )
        payload = list(range(1_000))
        try:
            assert await _transfer(conn, payload) == payload
        finally:
            await client.stop()

    async def test_large_list(self, direct_svc):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, direct_svc), runtime=active_runtime()
        )
        payload = list(range(LARGE_N))
        try:
            assert await _transfer(conn, payload) == payload
        finally:
            await client.stop()

    async def test_string(self, direct_svc):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, direct_svc), runtime=active_runtime()
        )
        payload = "x" * (CHUNK_SIZE * 3)
        try:
            assert await _transfer(conn, payload) == payload
        finally:
            await client.stop()

    async def test_nowait_chunks(self, direct_svc):
        """stream_nowait() chunks followed by rpc() get_result() arrive in order."""
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, direct_svc), runtime=active_runtime()
        )
        payload = list(range(10_000))
        try:
            result = await _transfer(conn, payload, nowait=True)
            assert result == payload
        finally:
            await client.stop()


@pytest.mark.asyncio
class TestChunkedRouterAsync:

    async def test_large_list_via_router(self, router_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_service), runtime=active_runtime()
        )
        payload = list(range(LARGE_N))
        try:
            assert await _transfer(conn, payload) == payload
        finally:
            await client.stop()

    async def test_nowait_via_router(self, router_service):
        client = AsyncClient()
        conn = await client.connect(
            TCPTransport(HOST, router_service), runtime=active_runtime()
        )
        payload = {"key": list(range(5_000))}
        try:
            result = await _transfer(conn, payload, nowait=True)
            assert result == payload
        finally:
            await client.stop()
