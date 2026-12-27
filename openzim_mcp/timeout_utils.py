"""
Shared timeout utilities for OpenZIM MCP server.

Provides cross-platform timeout functionality. Workers run in bounded
thread pools so a sustained timeout rate can't accumulate
unkillable worker threads. Two SEPARATE pools are kept so the two very
different workloads can't starve each other (M20/M23):

* ``"io"`` — long-running libzim work (archive opens, ~30s timeout).
* ``"regex"`` — sub-second ReDoS guards on pre-compiled patterns (~1s timeout).

A single shared pool let ~16 wedged archive opens (e.g. a dead NFS mount)
permanently fill every slot, after which every regex op queued behind them and
spuriously raised ``RegexTimeoutError`` after 1s of QUEUE wait without the
regex ever running — degrading intent classification for requests against
perfectly healthy archives.

* ``"readyz"`` — the single-flight ``/readyz`` allowed-directory stat probe.

Worker threads are daemon threads (M21) so a worker stuck inside an
uninterruptible libzim call can never block interpreter exit. Timed-out
futures are cancelled (M22) so still-queued work is discarded rather than run
to completion after the caller has already given up.

**The timeout bounds how long the CALLER waits, not how long the work runs.**
CPython exposes no way to cancel a running thread, and a pure-``re`` call
holds the GIL for the entire match, so a timed-out regex keeps running to
completion and keeps occupying its worker slot. Callers that must bound the
actual work (rather than just their own wait) have to constrain the input —
see ``constants.MAX_QUERY_LENGTH`` (enforced at the zim_query and zim_search
front doors) and the linear-pattern requirement documented on
``IntentParser._PARAM_LEAK_RE``.
"""

import contextlib
import logging
import os
import threading
from collections import deque
from concurrent.futures import Executor, Future
from functools import partial
from typing import Any, Callable, Deque, Dict, List, Tuple, Type, TypeVar

from .exceptions import OpenZimMcpTimeoutError

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _DaemonExecutor(Executor):
    """A bounded thread pool whose workers never hold up interpreter exit.

    M21: a worker stuck inside an uninterruptible libzim call (an archive open
    on a wedged NFS/SMB mount — exactly the scenario this module guards) would
    otherwise block exit forever. ``ThreadPoolExecutor`` joins its workers at
    exit, so Ctrl-C prints the shutdown logs and then the process hangs and
    must be SIGKILLed. Daemon threads are skipped; the hung worker is abandoned
    (the OS reclaims it on exit), which is the correct outcome for a dead mount.

    ``ThreadPoolExecutor`` has no option for this. Overriding its private
    methods worked until Python 3.14 rearranged them, and the fallback then
    brought the hang back without a word. So this is a whole pool, built on
    public parts only.
    """

    def __init__(self, max_workers: int, name: str) -> None:
        self._max_workers = max_workers
        self._name = name
        self._calls: Deque[Tuple["Future[Any]", Callable[[], Any]]] = deque()
        self._workers: List[threading.Thread] = []
        # Workers not running a call. Exact, because it only changes under the
        # lock: a stale count would queue a call behind a stuck worker while
        # the pool still had room to start another.
        self._idle = 0
        self._closed = False
        self._changed = threading.Condition()

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> "Future[T]":
        """Queue ``fn(*args, **kwargs)``, starting a worker if none is free."""
        future: "Future[T]" = Future()
        with self._changed:
            if self._closed:
                raise RuntimeError("cannot submit a call after shutdown")
            # Before queueing, so a thread that cannot start leaves nothing
            # behind for a later worker to run.
            if len(self._calls) >= self._idle:
                self._start_worker()
            self._calls.append((future, partial(fn, *args, **kwargs)))
            self._changed.notify()
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """Refuse new calls; workers leave once the queue is empty."""
        dropped: List["Future[Any]"] = []
        with self._changed:
            self._closed = True
            if cancel_futures:
                dropped = [future for future, _ in self._calls]
                self._calls.clear()
            self._changed.notify_all()
        # Outside the lock: cancelling runs the futures' own callbacks.
        for future in dropped:
            future.cancel()
        if wait:
            for worker in self._workers:
                worker.join()

    def _start_worker(self) -> None:
        """Add a worker if there is room. The caller holds the lock."""
        if len(self._workers) >= self._max_workers:
            return
        worker = threading.Thread(
            name=f"{self._name}_{len(self._workers)}", target=self._work, daemon=True
        )
        worker.start()
        self._workers.append(worker)
        self._idle += 1

    def _work(self) -> None:
        running = True
        while running:
            running = self._run_next_call()

    def _run_next_call(self) -> bool:
        """Wait for a call and run it; False once the pool has shut down.

        One call per frame, so an idle worker holds no reference to the last
        call and the archive it had open.
        """
        with self._changed:
            while not self._calls:
                if self._closed:
                    return False
                self._changed.wait()
            future, call = self._calls.popleft()
            self._idle -= 1
        try:
            if future.set_running_or_notify_cancel():
                future.set_result(call())
        # Everything, SystemExit included: it is raised again in the caller.
        except BaseException as error:  # NOSONAR  # noqa: B036
            future.set_exception(error)
        finally:
            # The error's traceback points at this frame. Left here, the future
            # and its error would keep each other, and the archive, alive.
            del future, call
        with self._changed:
            self._idle += 1
        return True


def _env_int(name: str, default: int) -> int:
    """Parse a positive-int env var, falling back to ``default`` on garbage."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; using default %d", name, raw, default)
        return default


# A timed-out worker can't be killed (CPython exposes no thread cancellation);
# the surviving thread keeps doing libzim work and holds its archive ref. The
# per-pool cap sets a hard ceiling so sustained timeouts back up visibly
# (rising queue depth) instead of exhausting OS threads. Sized for a typical
# 4-8 vCPU server; override via the env vars below.
_IO_MAX_WORKERS = _env_int("OPENZIM_MCP_TIMEOUT_MAX_WORKERS", 16)
_REGEX_MAX_WORKERS = _env_int("OPENZIM_MCP_REGEX_MAX_WORKERS", 8)
# ``/readyz`` gets a dedicated single-slot pool. The probe is single-flight
# (see ``http_app._make_readyz``), and it must NEVER run on the loop's default
# executor: ``asyncio.wait_for`` cannot cancel work already running in
# ``asyncio.to_thread``, so every timed-out probe against a wedged mount
# permanently burned one worker of the same pool that serves every MCP tool
# call — N unauthenticated ``/readyz`` hits wedged the entire server.
_READYZ_MAX_WORKERS = 1
_POOL_SIZES: Dict[str, int] = {
    "io": _IO_MAX_WORKERS,
    "regex": _REGEX_MAX_WORKERS,
    "readyz": _READYZ_MAX_WORKERS,
}

_EXECUTORS: Dict[str, _DaemonExecutor] = {}
_EXECUTOR_LOCK = threading.Lock()


def _get_executor(pool: str) -> _DaemonExecutor:
    """Return the executor for ``pool`` ("io" / "regex" / "readyz"), lazily.

    Lazy so ``import openzim_mcp.timeout_utils`` doesn't start threads in
    environments that never call ``run_with_timeout``.
    """
    existing = _EXECUTORS.get(pool)
    if existing is not None:
        return existing
    with _EXECUTOR_LOCK:
        existing = _EXECUTORS.get(pool)
        if existing is None:
            size = _POOL_SIZES.get(pool, _IO_MAX_WORKERS)
            existing = _DaemonExecutor(size, f"openzim-timeout-{pool}")
            _EXECUTORS[pool] = existing
        return existing


def run_with_timeout(
    func: Callable[[], T],
    timeout_seconds: float,
    timeout_message: str,
    timeout_exception: Type[OpenZimMcpTimeoutError] = OpenZimMcpTimeoutError,
    *,
    pool: str = "io",
) -> T:
    """
    Run a function with a timeout in a bounded daemon thread pool.

    Best-effort interrupt: Python can't truly cancel a RUNNING worker thread,
    so on timeout a still-queued future is cancelled and a running one is
    abandoned (it continues until libzim returns, but on a daemon thread can no
    longer block process exit). ``timeout_seconds`` therefore bounds the
    CALLER's wait, not the work: a pure-CPU worker (notably ``re``, which holds
    the GIL for the whole match) runs to completion regardless and keeps its
    slot until it does.

    Args:
        func: The function to execute
        timeout_seconds: Maximum time allowed
        timeout_message: Message for timeout error
        timeout_exception: The exception class to raise on timeout
        pool: Which executor to use — ``"io"`` (default; long libzim work) or
            ``"regex"`` (sub-second ReDoS guards). Keeping them separate stops
            wedged archive opens from spuriously timing out unrelated regex ops.

    Returns:
        The result of func()

    Raises:
        OpenZimMcpTimeoutError: (or subclass) If the operation exceeds the time limit
    """
    executor = _get_executor(pool)
    future: Future[T] = executor.submit(func)
    try:
        return future.result(timeout=timeout_seconds)
    except TimeoutError as e:
        # M22: cancel the future so a still-PENDING (queued) item is discarded
        # and never occupies a worker slot after the caller has given up. A
        # running worker can't be cancelled — it continues until libzim returns
        # — but it runs on a daemon thread, so it can't block process exit.
        future.cancel()
        logger.warning(
            "run_with_timeout: worker timed out after %.1fs (%s); "
            "pending future cancelled, any running thread continues until "
            "libzim returns",
            timeout_seconds,
            timeout_message,
        )
        raise timeout_exception(timeout_message) from e


def shutdown_timeout_executors() -> None:
    """Best-effort shutdown of the timeout pools (M21).

    Intended for ``OpenZimMcpServer.run()``'s finally block. Cancels queued
    work and returns immediately (``wait=False``) — daemon workers stuck in
    libzim are abandoned rather than joined, so shutdown never hangs.
    """
    with _EXECUTOR_LOCK:
        executors = list(_EXECUTORS.values())
        _EXECUTORS.clear()
    for ex in executors:
        # Shutdown is best-effort; never let a teardown error escape.
        with contextlib.suppress(Exception):  # pragma: no cover
            ex.shutdown(wait=False, cancel_futures=True)
