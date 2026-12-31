"""
The workers of a service: ``daffi._workers`` (threads) and
``daffi.aio._workers`` (asyncio tasks, and threads for sync methods).

The calls here are fakes with just what the workers use of a real one.
"""

from __future__ import annotations

import asyncio
import threading
import time
import weakref

import pytest

from daffi import _workers
from daffi._workers import WorkerThreads, coerce_workers
from daffi.aio import _workers as _aio_workers
from daffi.aio._workers import AsyncWorkers, DaemonExecutor
from daffi.exceptions import InitializationError, ServiceOverloaded

WAIT = 10  # Upper bound of every wait below; none is reached in a good run.


def _threads(prefix: str) -> "list[threading.Thread]":
    return [t for t in threading.enumerate() if t.name.startswith(prefix)]


def _join_all(threads: "list[threading.Thread]") -> None:
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive(), f"{thread.name} still runs"


def _wait_until(condition) -> None:
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.001)


class Tracker:
    """How many calls run now, and the most that ever did."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.order: list = []
        self.now = self.peak = 0

    def enter(self, name) -> None:
        with self.lock:
            self.order.append(name)
            self.now += 1
            self.peak = max(self.peak, self.now)

    def leave(self) -> None:
        with self.lock:
            self.now -= 1


@pytest.mark.parametrize("given, count", [(None, 1), (1, 1), (8, 8)])
def test_coerce_workers(given, count):
    assert coerce_workers(given) == count


@pytest.mark.parametrize("given", [0, -1, True, False, 1.0, 2.5, "2", [1]])
def test_coerce_workers_refuses(given):
    with pytest.raises(InitializationError, match="workers must be a whole number"):
        coerce_workers(given)


# ---------------------------------------------------------------------------
# WorkerThreads
# ---------------------------------------------------------------------------


class Call:
    """A call that, with ``hold=True``, runs until ``release`` is set."""

    def __init__(self, tracker=None, name=None, *, size=1, hold=False) -> None:
        self.size = size
        self.name = name
        self.tracker = tracker or Tracker()
        self.started = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.error = None
        if not hold:
            self.release.set()

    def run(self) -> None:
        self.tracker.enter(self.name)
        self.started.set()
        assert self.release.wait(WAIT)
        self.tracker.leave()
        self.done.set()

    def refuse(self, error: Exception) -> None:
        assert self.error is None, "refused twice"
        self.error = error


@pytest.fixture
def make_pool():
    pools = []

    def make(count: int, name: str) -> WorkerThreads:
        pools.append(WorkerThreads(count, name))
        return pools[-1]

    yield make
    for pool in pools:
        pool.close()


class Lane:
    """Stands in for the native queue of one service."""

    def __init__(self, *calls) -> None:
        self.calls = list(calls)
        self.changed = threading.Condition()
        self.serving = 0
        self.wakeups = 0
        self.closed = False

    def serve(self) -> bool:
        with self.changed:
            self.serving += 1
            try:
                while True:
                    self.changed.wait_for(
                        lambda: self.calls or self.wakeups or self.closed, WAIT
                    )
                    if self.closed:
                        return False
                    if self.wakeups:
                        self.wakeups -= 1
                        return True
                    call = self.calls.pop(0)
                    self.changed.release()
                    try:
                        call.run()
                    finally:
                        self.changed.acquire()
            finally:
                self.serving -= 1

    def put(self, call) -> None:
        with self.changed:
            self.calls.append(call)
            self.changed.notify()

    def wake(self) -> None:
        with self.changed:
            self.wakeups += 1
            self.changed.notify()

    def close(self) -> None:
        with self.changed:
            self.closed = True
            self.changed.notify_all()

    def refuse_rest(self, error: Exception) -> None:
        assert self.closed
        while self.calls:
            self.calls.pop(0).refuse(error)


class TestLanes:
    def test_all_workers_serve_the_lane(self, make_pool):
        pool, lane = make_pool(3, "wl-all"), Lane()
        pool.bind(lane)
        _wait_until(lambda: lane.serving == 3)
        calls = [Call(hold=True) for _ in range(3)]
        for call in calls:
            lane.put(call)
        for call in calls:
            assert call.started.wait(WAIT)
        for call in calls:
            call.release.set()

    def test_a_submitted_call_reaches_workers_that_wait_on_the_lane(self, make_pool):
        pool, lane = make_pool(1, "wl-submit"), Lane()
        pool.bind(lane)
        _wait_until(lambda: lane.serving == 1)
        call = Call()
        assert pool.submit(call) is None
        assert call.done.wait(WAIT)
        _wait_until(lambda: lane.serving == 1)

    def test_submitted_calls_go_first(self, make_pool):
        """They came before the lane was open."""
        pool, tracker = make_pool(1, "wl-first"), Tracker()
        blocker = _busy(pool)
        last = Call(tracker, "lane")
        for i in range(3):
            assert pool.submit(Call(tracker, i)) is None
        pool.bind(Lane(last))
        blocker.release.set()
        assert last.done.wait(WAIT)
        assert tracker.order == [0, 1, 2, "lane"]

    def test_a_new_connection_replaces_the_lane(self, make_pool):
        pool, old, new = make_pool(2, "wl-again"), Lane(), Lane()
        pool.bind(old)
        _wait_until(lambda: old.serving == 2)
        pool.unbind()
        assert old.closed
        _wait_until(lambda: old.serving == 0)
        pool.bind(new)
        _wait_until(lambda: new.serving == 2)
        call = Call()
        new.put(call)
        assert call.done.wait(WAIT)

    def test_close_refuses_what_is_left_in_the_lane(self, make_pool):
        pool, lane = make_pool(1, "wl-close"), Lane()
        threads = _threads("daffi-wl-close-")
        pool.bind(lane)
        running, waiting = Call(hold=True), Call()
        lane.put(running)
        assert running.started.wait(WAIT)
        lane.put(waiting)
        pool.close()
        assert "'wl-close' was stopped" in str(waiting.error)
        running.release.set()
        _join_all(threads)
        assert running.done.is_set() and not waiting.started.is_set()

    def test_bind_after_close(self, make_pool):
        pool, lane = make_pool(1, "wl-late"), Lane()
        pool.close()
        pool.bind(lane)
        assert lane.closed


def _busy(pool: WorkerThreads) -> Call:
    """Occupy the one worker of *pool* until the returned call is released."""
    blocker = Call(hold=True)
    assert pool.submit(blocker) is None
    assert blocker.started.wait(WAIT)
    return blocker


class TestWorkerThreads:
    def test_threads_are_daemons_named_after_the_service(self, make_pool):
        make_pool(3, "wt-names")
        threads = _threads("daffi-wt-names-")
        assert sorted(t.name for t in threads) == [
            "daffi-wt-names-0",
            "daffi-wt-names-1",
            "daffi-wt-names-2",
        ]
        assert all(t.daemon for t in threads)

    @pytest.mark.parametrize("count", [1, 3])
    def test_runs_at_most_count_at_a_time(self, make_pool, count):
        pool, tracker = make_pool(count, "wt-most"), Tracker()
        calls = [Call(tracker, i, hold=True) for i in range(10)]
        for call in calls:
            assert pool.submit(call) is None
        for call in calls[:count]:
            assert call.started.wait(WAIT)
        assert len(pool._waiting) == len(calls) - count
        assert not any(call.started.is_set() for call in calls[count:])
        for call in calls:
            call.release.set()
        for call in calls:
            assert call.done.wait(WAIT)
        assert tracker.peak == count

    def test_one_worker_keeps_the_order(self, make_pool):
        pool, tracker = make_pool(1, "wt-order"), Tracker()
        calls = [Call(tracker, i) for i in range(200)]
        for call in calls:
            assert pool.submit(call) is None
        assert calls[-1].done.wait(WAIT)
        assert tracker.order == list(range(200))

    def test_overload_by_count(self, make_pool, monkeypatch):
        monkeypatch.setattr(_workers, "MAX_PENDING", 3)
        pool = make_pool(1, "wt-count")
        blocker = _busy(pool)
        waiting = [Call() for _ in range(3)]
        assert [pool.submit(call) for call in waiting] == [None] * 3

        extra = Call()
        error = pool.submit(extra)
        assert isinstance(error, ServiceOverloaded)
        assert "'wt-count'" in str(error)

        blocker.release.set()
        assert waiting[-1].done.wait(WAIT)
        again = Call()
        assert pool.submit(again) is None
        assert again.done.wait(WAIT)
        assert not extra.started.is_set() and extra.error is None

    def test_overload_by_bytes(self, make_pool, monkeypatch):
        monkeypatch.setattr(_workers, "MAX_PENDING_BYTES", 100)
        pool = make_pool(1, "wt-bytes")
        blocker = _busy(pool)
        assert pool.submit(Call(size=60)) is None
        assert isinstance(pool.submit(Call(size=41)), ServiceOverloaded)
        last = Call(size=40)  # A refused call takes up nothing.
        assert pool.submit(last) is None
        assert isinstance(pool.submit(Call(size=1)), ServiceOverloaded)

        blocker.release.set()
        assert last.done.wait(WAIT)
        assert pool._bytes == 0

    def test_a_running_call_does_not_count(self, make_pool, monkeypatch):
        monkeypatch.setattr(_workers, "MAX_PENDING_BYTES", 100)
        pool = make_pool(1, "wt-running")
        running = Call(size=100, hold=True)
        assert pool.submit(running) is None
        assert running.started.wait(WAIT)
        assert pool.submit(Call(size=50)) is None
        assert pool.submit(Call(size=50)) is None
        running.release.set()

    def test_an_oversized_call_is_accepted_when_nothing_waits(
        self, make_pool, monkeypatch
    ):
        monkeypatch.setattr(_workers, "MAX_PENDING_BYTES", 100)
        pool = make_pool(1, "wt-oversized")
        blocker = _busy(pool)
        oversized = Call(size=1000)
        assert pool.submit(oversized) is None
        assert isinstance(pool.submit(Call(size=1)), ServiceOverloaded)
        blocker.release.set()
        assert oversized.done.wait(WAIT)

        blocker = _busy(pool)
        assert pool.submit(Call(size=1)) is None
        # Something waits, so this one is too much.
        assert isinstance(pool.submit(Call(size=1000)), ServiceOverloaded)
        blocker.release.set()

    def test_an_overloaded_service_does_not_affect_another(
        self, make_pool, monkeypatch
    ):
        monkeypatch.setattr(_workers, "MAX_PENDING", 1)
        full, other = make_pool(1, "wt-full"), make_pool(1, "wt-other")
        blocker = _busy(full)
        assert full.submit(Call()) is None
        assert isinstance(full.submit(Call()), ServiceOverloaded)
        call = Call()
        assert other.submit(call) is None
        assert call.done.wait(WAIT)
        blocker.release.set()

    def test_close_refuses_waiting_calls_and_lets_running_ones_finish(self, make_pool):
        pool = make_pool(2, "wt-close")
        threads = _threads("daffi-wt-close-")
        running = [Call(hold=True) for _ in range(2)]
        waiting = [Call() for _ in range(3)]
        for call in running:
            assert pool.submit(call) is None
        for call in running:
            assert call.started.wait(WAIT)
        for call in waiting:
            assert pool.submit(call) is None

        pool.close()  # Returns although two calls still run.
        for call in waiting:
            assert isinstance(call.error, LookupError)
            assert "'wt-close' was stopped" in str(call.error)
        assert all(thread.is_alive() for thread in threads)
        assert not any(call.done.is_set() for call in running)

        for call in running:
            call.release.set()
        _join_all(threads)
        assert all(call.done.is_set() and call.error is None for call in running)
        assert not any(call.started.is_set() for call in waiting)

    def test_idle_threads_end_after_close(self, make_pool):
        pool = make_pool(4, "wt-idle")
        threads = _threads("daffi-wt-idle-")
        assert len(threads) == 4
        pool.close()
        _join_all(threads)

    def test_submit_after_close_is_refused(self, make_pool):
        pool = make_pool(1, "wt-late")
        pool.close()
        call = Call()
        error = pool.submit(call)
        assert isinstance(error, LookupError)
        assert "'wt-late' was stopped" in str(error)
        # The caller reports it; the workers never touch the call.
        assert call.error is None and not call.started.is_set()

    def test_close_twice(self, make_pool):
        pool = make_pool(1, "wt-twice")
        threads = _threads("daffi-wt-twice-")
        blocker = _busy(pool)
        waiting = Call()
        assert pool.submit(waiting) is None
        pool.close()
        pool.close()
        assert waiting.error is not None  # Call.refuse() allows it only once.
        blocker.release.set()
        _join_all(threads)

    def test_close_from_a_running_call(self, make_pool):
        """A method may stop its own service."""
        pool = make_pool(1, "wt-self")
        threads = _threads("daffi-wt-self-")

        class Stops(Call):
            def run(self):
                pool.close()
                super().run()

        call = Stops()
        assert pool.submit(call) is None
        assert call.done.wait(WAIT)
        _join_all(threads)

    def test_an_idle_worker_does_not_keep_the_last_call(self, make_pool):
        pool = make_pool(1, "wt-payload")
        gone = threading.Event()
        call = Call()
        ref = weakref.ref(call, lambda _: gone.set())
        done = call.done
        assert pool.submit(call) is None
        del call
        assert done.wait(WAIT)
        assert gone.wait(WAIT), ref()

    def test_threads_already_started_end_if_one_cannot_start(self, monkeypatch):
        start, started = threading.Thread.start, []

        def limited(thread):
            if thread.name == "daffi-wt-limit-2":
                raise RuntimeError("can't start new thread")
            start(thread)
            started.append(thread)

        monkeypatch.setattr(threading.Thread, "start", limited)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            WorkerThreads(3, "wt-limit")
        assert len(started) == 2
        _join_all(started)


# ---------------------------------------------------------------------------
# AsyncWorkers
# ---------------------------------------------------------------------------


class AsyncCall:
    """The async counterpart of :class:`Call`."""

    def __init__(self, tracker=None, name=None, *, size=1, hold=False) -> None:
        self.size = size
        self.name = name
        self.tracker = tracker or Tracker()
        self.release = asyncio.Event()
        self.task = None
        self.connected = True
        self.error = None
        if not hold:
            self.release.set()

    def live(self) -> bool:
        return self.connected

    def start(self) -> asyncio.Task:
        assert self.task is None, "started twice"
        self.task = asyncio.get_running_loop().create_task(self._run())
        return self.task

    async def _run(self) -> None:
        self.tracker.enter(self.name)
        try:
            await self.release.wait()
        finally:
            self.tracker.leave()

    def refuse_soon(self, error: Exception) -> None:
        assert self.error is None, "refused twice"
        self.error = error


async def _finish(*calls: AsyncCall) -> None:
    """Release *calls* and wait until each has run."""
    for call in calls:
        call.release.set()

    async def finished() -> None:
        for call in calls:
            while call.task is None:
                await asyncio.sleep(0)
            await call.task
        await asyncio.sleep(0)  # The done callbacks of the last one.

    await asyncio.wait_for(finished(), WAIT)


class TestAsyncWorkers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [1, 3])
    async def test_runs_at_most_count_at_a_time(self, count):
        workers, tracker = AsyncWorkers(count, "aw-most"), Tracker()
        calls = [AsyncCall(tracker, i, hold=True) for i in range(10)]
        for call in calls:
            assert workers.submit(call) is None
        await asyncio.sleep(0)
        assert tracker.now == count
        assert [call.task is not None for call in calls] == [True] * count + [False] * (
            10 - count
        )
        await _finish(*calls)
        assert tracker.peak == count
        assert tracker.now == 0

    @pytest.mark.asyncio
    async def test_one_worker_keeps_the_order(self):
        workers, tracker = AsyncWorkers(1, "aw-order"), Tracker()
        calls = [AsyncCall(tracker, i) for i in range(200)]
        for call in calls:
            assert workers.submit(call) is None
        await _finish(*calls)
        assert tracker.order == list(range(200))

    @pytest.mark.asyncio
    async def test_overload_by_count(self, monkeypatch):
        monkeypatch.setattr(_aio_workers, "MAX_PENDING", 3)
        workers = AsyncWorkers(1, "aw-count")
        blocker = AsyncCall(hold=True)
        waiting = [AsyncCall() for _ in range(3)]
        assert [workers.submit(call) for call in [blocker, *waiting]] == [None] * 4

        extra = AsyncCall()
        error = workers.submit(extra)
        assert isinstance(error, ServiceOverloaded)
        assert "'aw-count'" in str(error)

        await _finish(blocker, *waiting)
        again = AsyncCall()
        assert workers.submit(again) is None
        await _finish(again)
        assert extra.task is None and extra.error is None

    @pytest.mark.asyncio
    async def test_overload_by_bytes(self, monkeypatch):
        monkeypatch.setattr(_aio_workers, "MAX_PENDING_BYTES", 100)
        workers = AsyncWorkers(1, "aw-bytes")
        # The size of a running call does not count.
        blocker = AsyncCall(size=100, hold=True)
        first, last = AsyncCall(size=60), AsyncCall(size=40)
        assert workers.submit(blocker) is None
        assert workers.submit(first) is None
        assert isinstance(workers.submit(AsyncCall(size=41)), ServiceOverloaded)
        assert workers.submit(last) is None  # A refused call takes up nothing.
        assert isinstance(workers.submit(AsyncCall(size=1)), ServiceOverloaded)
        await _finish(blocker, first, last)
        assert workers._bytes == 0

    @pytest.mark.asyncio
    async def test_an_oversized_call_is_accepted_when_nothing_waits(self, monkeypatch):
        monkeypatch.setattr(_aio_workers, "MAX_PENDING_BYTES", 100)
        workers = AsyncWorkers(1, "aw-oversized")
        blocker, oversized = AsyncCall(hold=True), AsyncCall(size=1000)
        assert workers.submit(blocker) is None
        assert workers.submit(oversized) is None
        assert isinstance(workers.submit(AsyncCall(size=1)), ServiceOverloaded)
        await _finish(blocker, oversized)

        blocker, small = AsyncCall(hold=True), AsyncCall(size=1)
        assert workers.submit(blocker) is None
        assert workers.submit(small) is None
        # Something waits, so this one is too much.
        assert isinstance(workers.submit(AsyncCall(size=1000)), ServiceOverloaded)
        await _finish(blocker, small)

    @pytest.mark.asyncio
    async def test_waiting_calls_of_a_gone_connection_are_dropped(self):
        workers = AsyncWorkers(1, "aw-gone")
        blocker, gone, live = AsyncCall(hold=True), AsyncCall(size=5), AsyncCall()
        for call in (blocker, gone, live):
            assert workers.submit(call) is None
        gone.connected = False
        await _finish(blocker, live)
        assert gone.task is None and gone.error is None
        assert workers._bytes == 0

    @pytest.mark.asyncio
    async def test_a_cancelled_call_gives_its_place_to_the_next(self):
        workers = AsyncWorkers(1, "aw-cancel")
        cancelled, following = AsyncCall(hold=True), AsyncCall()
        assert workers.submit(cancelled) is None
        assert workers.submit(following) is None
        cancelled.task.cancel()
        await _finish(following)
        assert cancelled.task.cancelled()

    @pytest.mark.asyncio
    async def test_close_refuses_waiting_calls_and_lets_running_ones_finish(self):
        workers = AsyncWorkers(2, "aw-close")
        running = [AsyncCall(hold=True) for _ in range(2)]
        waiting = [AsyncCall() for _ in range(3)]
        for call in running + waiting:
            assert workers.submit(call) is None

        workers.close()
        workers.close()  # AsyncCall.refuse_soon() allows it only once.
        for call in waiting:
            assert isinstance(call.error, LookupError)
            assert "'aw-close' was stopped" in str(call.error)
        assert not any(call.task.done() for call in running)

        await _finish(*running)
        assert all(call.error is None for call in running)
        assert not any(call.task for call in waiting)

    @pytest.mark.asyncio
    async def test_submit_after_close_is_refused(self):
        workers = AsyncWorkers(1, "aw-late")
        workers.close()
        call = AsyncCall()
        error = workers.submit(call)
        assert isinstance(error, LookupError)
        assert "'aw-late' was stopped" in str(error)
        assert call.task is None and call.error is None

    @pytest.mark.asyncio
    async def test_threads_end_after_close_and_the_last_running_call(self):
        """They serve the sync methods, so not before those have run."""
        workers = AsyncWorkers(1, "aw-threads")
        assert _threads("daffi-aw-threads") == []  # None until one is needed.
        call = AsyncCall(hold=True)
        assert workers.submit(call) is None
        workers.close()
        loop = asyncio.get_running_loop()
        name = await loop.run_in_executor(
            workers.threads, lambda: threading.current_thread().name
        )
        assert name == "daffi-aw-threads"
        threads = _threads("daffi-aw-threads")
        assert len(threads) == 1
        await _finish(call)
        _join_all(threads)

    @pytest.mark.asyncio
    async def test_idle_threads_end_after_close(self):
        workers = AsyncWorkers(2, "aw-idle")
        await asyncio.get_running_loop().run_in_executor(workers.threads, int)
        threads = _threads("daffi-aw-idle")
        assert len(threads) == 1
        workers.close()
        _join_all(threads)


# ---------------------------------------------------------------------------
# DaemonExecutor
# ---------------------------------------------------------------------------


@pytest.fixture
def make_executor():
    executors = []

    def make(max_workers: int, name: str) -> DaemonExecutor:
        executors.append(DaemonExecutor(max_workers, name))
        return executors[-1]

    yield make
    for executor in executors:
        executor.close()


class TestDaemonExecutor:
    def test_result_and_arguments(self, make_executor):
        executor = make_executor(1, "de-result")
        assert executor.submit(divmod, 7, 2).result(WAIT) == (3, 1)
        assert executor.submit(int, "11", base=2).result(WAIT) == 3

    @pytest.mark.parametrize("error", [ValueError, SystemExit])
    def test_an_exception_reaches_the_future_and_not_the_thread(
        self, make_executor, error
    ):
        # A name of its own: the thread of the other case may still be ending.
        name = f"de-error-{error.__name__}"
        executor = make_executor(1, name)

        def fail():
            raise error("no")

        assert isinstance(executor.submit(fail).exception(WAIT), error)
        assert executor.submit(int, "5").result(WAIT) == 5
        assert len(_threads(name)) == 1

    def test_runs_at_most_max_workers_at_a_time(self, make_executor):
        executor, tracker = make_executor(3, "de-most"), Tracker()
        full, release = threading.Barrier(4), threading.Event()

        def work(i):
            tracker.enter(i)
            if i < 3:
                full.wait(WAIT)
            assert release.wait(WAIT)
            tracker.leave()

        futures = [executor.submit(work, i) for i in range(10)]
        full.wait(WAIT)
        assert len(_threads("de-most")) == 3
        assert tracker.now == 3
        release.set()
        for future in futures:
            future.result(WAIT)
        assert tracker.peak == 3

    def test_one_thread_keeps_the_order(self, make_executor):
        executor, order = make_executor(1, "de-order"), []
        futures = [executor.submit(order.append, i) for i in range(200)]
        futures[-1].result(WAIT)
        assert order == list(range(200))

    def test_threads_are_daemons_started_on_demand_and_reused(self, make_executor):
        executor = make_executor(4, "de-demand")
        assert _threads("de-demand") == []
        first = executor.submit(threading.current_thread).result(WAIT)
        assert first.daemon and first.name == "de-demand"
        _wait_until(lambda: executor._idle == 1)
        assert executor.submit(threading.current_thread).result(WAIT) is first
        assert _threads("de-demand") == [first]

    def test_a_cancelled_task_does_not_run(self, make_executor):
        executor, release, ran = make_executor(1, "de-cancel"), threading.Event(), []
        blocker = executor.submit(release.wait, WAIT)
        cancelled = executor.submit(ran.append, "cancelled")
        assert cancelled.cancel()
        release.set()
        assert blocker.result(WAIT)
        executor.submit(ran.append, "next").result(WAIT)
        assert ran == ["next"]

    def test_close_runs_what_was_submitted_and_ends_the_threads(self, make_executor):
        executor, release = make_executor(2, "de-close"), threading.Event()
        running = [executor.submit(release.wait, WAIT) for _ in range(2)]
        queued = executor.submit(int, "5")
        threads = _threads("de-close")
        assert len(threads) == 2
        executor.close()  # Returns although both threads are busy.
        assert not any(future.done() for future in running)
        release.set()
        assert all(future.result(WAIT) for future in running)
        assert queued.result(WAIT) == 5
        _join_all(threads)

    def test_an_idle_thread_does_not_keep_the_last_payload(self, make_executor):
        class Payload:
            pass

        executor, gone = make_executor(1, "de-payload"), threading.Event()
        payload = Payload()
        ref = weakref.ref(payload, lambda _: gone.set())
        executor.submit(id, payload).result(WAIT)
        del payload
        assert gone.wait(WAIT), ref()
