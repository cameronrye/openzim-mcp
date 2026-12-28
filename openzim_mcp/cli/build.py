"""`openzim-mcp build <artifact> ...` — offline build artifacts.

Each artifact is one SQLite file written beside the archive: ``link-graph`` for
inbound links, ``map-index`` for the places on a map.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from typing import Callable, List, Optional

from openzim_mcp.exceptions import OpenZimMcpArchiveError
from openzim_mcp.linkgraph.builder import build_link_graph
from openzim_mcp.linkgraph.reader import sidecar_path_for
from openzim_mcp.mapindex.builder import NotAMapError, build_map_index
from openzim_mcp.mapindex.reader import map_index_path_for


def _build(
    args: argparse.Namespace,
    artifact: str,
    default_path: Callable[[str], str],
    build: Callable[[Callable[[int, int], None]], str],
) -> int:
    """Run one build and print what it made.

    Exit codes: 0 success; 1 user-fixable precondition (archive not found /
    not a file / not a valid ZIM / not a map / sidecar exists without --force /
    cannot write the sidecar); 2 unexpected build failure.
    """

    def _progress(done: int, total: int) -> None:
        """Emit a one-line progress message to stderr."""
        if not args.quiet:
            print(f"  …walked {done}/{total} entries", file=sys.stderr)

    # Pre-flight separates "missing" from "exists-but-invalid" so each gets a
    # distinct, actionable message instead of surfacing from deep in the
    # libzim open path.
    if not os.path.exists(args.archive):
        print(f"error: archive not found: {args.archive}", file=sys.stderr)
        return 1
    if not os.path.isfile(args.archive):
        print(f"error: not a file: {args.archive}", file=sys.stderr)
        return 1

    # Resolved the way the builders resolve it, so the messages name the file
    # they write: the one the server reads for a symlinked archive.
    out = args.output or default_path(os.path.realpath(args.archive))
    try:
        summary = build(_progress)
    except FileExistsError:
        # FileExistsError is an OSError subclass, so it MUST precede the
        # (sqlite3.OperationalError, OSError) clause below. The CLI builds its
        # own --force message rather than echoing the builder's force=True text.
        print(
            f"error: sidecar already exists: {out}; pass --force to overwrite.",
            file=sys.stderr,
        )
        return 1
    except NotAMapError:
        print(f"error: not a map archive: {args.archive}", file=sys.stderr)
        return 1
    except OpenZimMcpArchiveError:
        # The pre-flight confirmed the file exists, so an open failure here
        # means the file is not a valid ZIM archive.
        print(f"error: not a valid ZIM archive: {args.archive}", file=sys.stderr)
        return 1
    except (sqlite3.OperationalError, OSError) as e:
        print(f"error: cannot write sidecar to {out}: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — operator CLI: report + nonzero exit
        print(f"error: {artifact} build failed: {e}", file=sys.stderr)
        return 2
    print(f"built {out}: {summary}")
    return 0


def _link_graph(args: argparse.Namespace) -> int:
    def build(progress: Callable[[int, int], None]) -> str:
        stats = build_link_graph(
            args.archive, args.output, force=args.force, progress=progress
        )
        return (
            f"{stats.node_count} nodes, {stats.edge_count} edges, "
            f"{stats.bytes_written} bytes"
        )

    return _build(args, "link-graph", sidecar_path_for, build)


def _map_index(args: argparse.Namespace) -> int:
    def build(progress: Callable[[int, int], None]) -> str:
        stats = build_map_index(
            args.archive, args.output, force=args.force, progress=progress
        )
        return f"{stats.feature_count} features, {stats.bytes_written} bytes"

    return _build(args, "map-index", map_index_path_for, build)


def build_main(argv: Optional[List[str]] = None) -> int:
    """Entry point for ``openzim-mcp build ...``. Returns a process exit code."""
    parser = argparse.ArgumentParser(prog="openzim-mcp build")
    sub = parser.add_subparsers(dest="artifact", required=True)
    for name, help_text, run in (
        ("link-graph", "Build the inbound link-graph sidecar.", _link_graph),
        ("map-index", "Index the places on a map archive.", _map_index),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("archive", help="Path to the .zim archive.")
        command.add_argument("--output", default=None, help="Sidecar output path.")
        command.add_argument(
            "--force", action="store_true", help="Overwrite an existing sidecar."
        )
        command.add_argument(
            "--quiet", action="store_true", help="Suppress progress output."
        )
        command.set_defaults(func=run)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # unknown artifact / bad args -> nonzero, no traceback
        # Keep argparse's own code so ``--help`` still reports success; only a
        # bare SystemExit() (code None) needs a default.
        return 2 if e.code is None else int(e.code)
    return int(args.func(args))
