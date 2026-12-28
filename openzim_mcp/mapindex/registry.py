"""Find the index of a map, or start making one.

An operator can build the index of any map beforehand. Without that, a small map
is indexed in memory the first time it is asked about. Nothing is written beside
an archive that nobody asked to have written.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, wait
from pathlib import Path
from typing import Any, Dict, Literal, NamedTuple, Optional, Tuple

from openzim_mcp.bundle import open_archive_token
from openzim_mcp.timeout_utils import _DaemonExecutor

from .builder import TooMuchToIndexError
from .reader import MapIndex

logger = logging.getLogger(__name__)

# Slovenia, at 450 MB, takes 18 seconds. Two in three published maps are smaller.
AUTO_INDEX_MAX_BYTES = 500_000_000
# How long a question waits for its map to be indexed before it is answered from
# the tiles alone. Clients give up on a call after about a minute.
MAX_WAIT_S = 20.0
# Who asks again this soon after waiting in vain is still at the same question.
SAME_QUESTION_S = 1.0
MAX_KEPT = 4
# One that could not be made may work later: memory or disk space comes back.
RETRY_AFTER_S = 60.0


class IndexState(NamedTuple):
    """The index, or why there is none."""

    map_index: Optional[MapIndex]
    status: Literal["ready", "building", "too_large", "failed", "none"]


class MapIndexes:
    """The indexes one server has in memory."""

    def __init__(self) -> None:
        """Start with none."""
        self._builds: OrderedDict[Tuple[str, str], Future[MapIndex]] = OrderedDict()
        self._failed: Dict[Tuple[str, str], float] = {}
        self._gave_up: Dict[Tuple[str, str], float] = {}
        self._lock = threading.Lock()
        # One at a time: a build keeps a processor busy and takes memory.
        self._worker = _DaemonExecutor(1, "map-index")

    def get(self, archive: Any, path: str | Path, *, start: bool = True) -> IndexState:
        """The index of an open archive.

        With ``start`` unset, only one that is there already: a search across
        every archive should not set off a build for each map among them.
        """
        built = MapIndex.open_for(path, live_archive_uuid=str(archive.uuid))
        if built is not None:
            return IndexState(built, "ready")
        # Names this very file, so an archive replaced on disk is indexed anew.
        key = (str(path), open_archive_token(path))
        with self._lock:
            build = self._builds.get(key)
            if build is None:
                if not start:
                    return IndexState(None, "none")
                failed_at = self._failed.get(key, -math.inf)
                if time.monotonic() - failed_at < RETRY_AFTER_S:
                    return IndexState(None, "failed")
                if archive.filesize > AUTO_INDEX_MAX_BYTES:
                    return IndexState(None, "too_large")
                build = self._worker.submit(MapIndex.in_memory, archive)
                self._builds[key] = build
                self._drop_oldest()
            self._builds.move_to_end(key)
        gave_up_at = self._gave_up.get(key, -math.inf)
        patient = start and time.monotonic() - gave_up_at >= SAME_QUESTION_S
        wait([build], MAX_WAIT_S if patient else 0)
        if not build.done():
            if patient:
                self._gave_up = {key: time.monotonic()}
            return IndexState(None, "building")
        error = build.exception()
        if isinstance(error, TooMuchToIndexError):
            return IndexState(None, "too_large")
        if error is not None:  # Whatever went wrong, the tiles still answer.
            logger.warning("map index of %s could not be made: %r", key[0], error)
            with self._lock:
                self._builds.pop(key, None)
                self._failed = {key: time.monotonic()}
            return IndexState(None, "failed")
        return IndexState(build.result(), "ready")

    def _drop_oldest(self) -> None:
        """Forget the least used. A question still using one keeps it alive."""
        for key in list(self._builds):
            if len(self._builds) <= MAX_KEPT:
                break
            if self._builds[key].done():
                del self._builds[key]
