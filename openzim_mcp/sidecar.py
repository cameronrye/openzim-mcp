"""What the files built beside an archive have in common.

The link graph and the map index are each one SQLite file, written once by
``openzim-mcp build`` and only read after that. Both carry a ``meta`` table that
names the archive and the schema they were built for.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple
from urllib.request import pathname2url


@contextmanager
def published(out_path: str, *, force: bool) -> Iterator[str]:
    """Yield a path to build at; it becomes ``out_path`` when the block succeeds."""
    if Path(out_path).exists() and not force:
        raise FileExistsError(
            f"{out_path} already exists; pass force=True to overwrite."
        )
    # A private directory beside the sidecar, unique to this build. Every
    # build used to write one fixed ``<out>.tmp``, so a concurrent build
    # deleted the first one's half-written file and wrote its own there; the
    # first then published that as its result and the second's rename
    # raised. Not ``mkstemp``: its file is 0600, and a sidecar built by the
    # operator is read by a server running as another user (the image's
    # ``appuser``); SQLite creating the file keeps the mode it always had.
    # Same directory, so ``os.replace`` stays atomic.
    tmp_dir = tempfile.mkdtemp(
        dir=os.path.dirname(os.path.abspath(out_path)),
        prefix=f".{os.path.basename(out_path)}.",
        suffix=".tmp",
    )
    try:
        tmp_path = os.path.join(tmp_dir, "sidecar.sqlite")
        yield tmp_path
        os.replace(tmp_path, out_path)
    finally:
        # Gone on success (moved out) or failure (half-written) alike.
        shutil.rmtree(tmp_dir, ignore_errors=True)


def open_read_only(path: str) -> Optional[Tuple[sqlite3.Connection, Dict[str, str]]]:
    """A sidecar and its ``meta`` table, or ``None`` when it cannot be used."""
    if not Path(path).is_file():
        return None
    # Percent-encode the path for the file: URI so archives whose path
    # contains a space or other URI-significant character still open
    # read-only (otherwise the URI is malformed and a valid sidecar would
    # silently look absent).
    uri = f"file:{pathname2url(str(Path(path).resolve()))}?mode=ro"
    try:
        # A reader shared between threads does its own locking.
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    except sqlite3.Error:
        # A sidecar this process may not read (mode 000, or built by an
        # operator the server does not run as) is as unusable as an
        # absent one, and must be reported the same way rather than
        # escape as a raw ``OperationalError``.
        return None
    try:
        rows = conn.execute("SELECT key, value FROM meta")
        return conn, {str(key): str(value) for key, value in rows}
    except sqlite3.DatabaseError:
        conn.close()
        return None
