"""Regression tests for code-review 2026-06-10 Phase 8 (timeout_utils).

M20/M23 (single pool shared by regex + libzim opens causes head-of-line
blocking), M21 (pool never shut down; non-daemon workers block exit),
M22 (timed-out futures never cancelled).
"""

import gc
import subprocess
import sys
import threading
import time
import weakref

import pytest

from openzim_mcp import timeout_utils as tu
from openzim_mcp.exceptions import OpenZimMcpTimeoutError


@pytest.fixture(autouse=True)
def _clean_pools():
    tu.shutdown_timeout_executors()
    yield
    tu.shutdown_timeout_executors()


# M20/M23 — io and regex use SEPARATE executors
def test_io_and_regex_pools_are_separate():
    tu.run_with_timeout(lambda: None, 1.0, "x", pool="io")
    tu.run_with_timeout(lambda: None, 1.0, "x", pool="regex")
    assert tu._get_executor("io") is not tu._get_executor("regex")


def test_regex_pool_not_starved_by_saturated_io_pool():
    """A wedged io pool must not cause regex-pool ops to time out (M20/M23)."""
    release = threading.Event()
    io = tu._get_executor("io")
    # Occupy every io worker slot with a task blocked on the event.
    for _ in range(tu._IO_MAX_WORKERS):
        io.submit(release.wait)
    try:
        # The regex pool is independent, so this completes well under its
        # timeout even though the io pool is fully saturated.
        result = tu.run_with_timeout(
            lambda: 7, 1.0, "should not time out", pool="regex"
        )
        assert result == 7
    finally:
        release.set()


# M21 — a worker stuck in libzim must not hold up interpreter exit
def test_a_stuck_call_does_not_hold_up_exit():
    """Run for real: a process whose worker never returns has to end anyway.

    The pool used to copy private parts of ``concurrent.futures`` to get daemon
    workers. Python 3.14 rearranged them, the pool fell back to the standard
    one without a word, and the process then waited for the stuck call.
    """
    script = (
        "import time\n"
        "from openzim_mcp import timeout_utils as tu\n"
        "try:\n"
        "    tu.run_with_timeout(lambda: time.sleep(120), 0.2, 'stuck')\n"
        "except tu.OpenZimMcpTimeoutError:\n"
        "    print('timed out', flush=True)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "timed out"


def test_worker_threads_are_daemon():
    tu.run_with_timeout(lambda: None, 1.0, "x", pool="io")
    workers = [
        t for t in threading.enumerate() if t.name.startswith("openzim-timeout-io")
    ]
    assert workers, "expected at least one worker thread"
    assert all(t.daemon for t in workers)


@pytest.fixture
def pool():
    """Provide a two-worker pool and the names of the threads its jobs ran on."""
    executor = tu._DaemonExecutor(max_workers=2, name="probe")
    yield executor
    executor.shutdown(wait=False, cancel_futures=True)


def _thread_name():
    return threading.current_thread().name


def _occupy(pool, release, workers=2):
    """Keep ``workers`` busy, returning once each is inside its call."""
    started = threading.Semaphore(0)

    def call():
        started.release()
        return release.wait(10)

    futures = [pool.submit(call) for _ in range(workers)]
    for _ in futures:
        assert started.acquire(timeout=5)
    return futures


def test_an_idle_worker_is_reused():
    """One caller at a time must not end up with a thread per call."""
    pool = tu._DaemonExecutor(max_workers=16, name="probe")
    names = set()
    try:
        for _ in range(40):
            names.add(pool.submit(_thread_name).result(timeout=5))
            time.sleep(0.005)  # let the worker go back to waiting
    finally:
        pool.shutdown()
    assert len(names) <= 4  # one, unless the machine is badly overloaded


def test_the_pool_never_exceeds_its_size(pool):
    release = threading.Event()
    running = _occupy(pool, release)
    queued = [pool.submit(_thread_name) for _ in range(6)]
    try:
        workers = {t.name for t in threading.enumerate() if t.name.startswith("probe")}
        assert len(workers) == 2
        assert not any(f.running() or f.done() for f in queued)
    finally:
        release.set()
    assert all(f.result(timeout=5) for f in running)
    assert {f.result(timeout=5) for f in queued} <= workers


def test_a_stuck_worker_does_not_strand_later_calls(pool):
    """The other slot has to keep serving, or one dead mount stops everything."""
    release = threading.Event()
    (stuck,) = _occupy(pool, release, workers=1)
    try:
        for i in range(200):
            assert pool.submit(lambda i=i: i).result(timeout=5) == i
    finally:
        release.set()
    assert stuck.result(timeout=5) is True


def test_a_failure_reaches_the_caller_and_the_worker_survives(pool):
    def fail(error):
        raise error

    for error in (ValueError("bad"), SystemExit(3)):
        failed = pool.submit(fail, error)
        with pytest.raises(type(error)):
            failed.result(timeout=5)
    assert pool.submit(lambda: 42).result(timeout=5) == 42


@pytest.mark.parametrize("fails", [False, True])
def test_a_finished_call_is_let_go(pool, fails):
    """An idle worker that remembers its last call keeps that archive open."""

    class Archive:
        def read(self):
            if fails:
                raise ValueError("unreadable")

    archive = Archive()
    gone = weakref.ref(archive)
    gc.disable()  # a reference cycle would only be hidden by the collector
    try:
        pool.submit(archive.read).exception(timeout=5)
        del archive
        deadline = time.monotonic() + 5
        while gone() is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert gone() is None
    finally:
        gc.enable()


def test_shutdown_cancels_queued_calls_and_refuses_new_ones(pool):
    release = threading.Event()
    running = _occupy(pool, release)
    queued = pool.submit(lambda: 1)
    pool.shutdown(wait=False, cancel_futures=True)
    assert queued.cancelled()
    with pytest.raises(RuntimeError, match="after shutdown"):
        pool.submit(lambda: 1)
    release.set()
    assert all(f.result(timeout=5) for f in running)


def test_shutdown_can_wait_for_queued_calls(pool):
    """The ``Executor`` default, which leaving a ``with`` block relies on."""
    results = [pool.submit(lambda i=i: i) for i in range(10)]
    pool.shutdown()
    assert [f.result(timeout=0) for f in results] == list(range(10))
    assert not [t for t in threading.enumerate() if t.name.startswith("probe")]


def test_shutdown_is_idempotent_and_clears_pools():
    tu.run_with_timeout(lambda: None, 1.0, "x", pool="io")
    tu.shutdown_timeout_executors()
    assert tu._EXECUTORS == {}
    # Safe to call again with nothing to do.
    tu.shutdown_timeout_executors()


# M22 — a timeout raises promptly and the pending future is cancelled
def test_timeout_raises_without_hanging():
    start = time.monotonic()
    with pytest.raises(OpenZimMcpTimeoutError):
        tu.run_with_timeout(lambda: time.sleep(5), 0.1, "timed out", pool="regex")
    # Returned quickly — did not wait for the 5s sleep.
    assert time.monotonic() - start < 2.0


def test_pending_future_is_cancelled_on_timeout():
    """A queued (not-yet-running) item is cancelled, not run after timeout."""
    release = threading.Event()
    ran = threading.Event()
    io = tu._get_executor("io")
    # Fill every slot so the next submission stays PENDING.
    for _ in range(tu._IO_MAX_WORKERS):
        io.submit(release.wait)
    try:
        # This submission queues behind the blockers and its result(timeout)
        # expires while still pending → run_with_timeout cancels it.
        with pytest.raises(OpenZimMcpTimeoutError):
            tu.run_with_timeout(ran.set, 0.1, "queued, timed out", pool="io")
    finally:
        release.set()
    # Checked only once the workers are free and the queue is drained: while
    # they are all blocked, nothing could have run it anyway.
    io.shutdown()
    assert not ran.is_set()
