"""`openzim-mcp find` and `openzim-mcp download` — archives from Kiwix.

These are for the person who runs the server. No tool can call them.
"""

from __future__ import annotations

import argparse
import errno
import io
import os
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional

from openzim_mcp import catalog
from openzim_mcp.app_records import three_letters
from openzim_mcp.catalog import CatalogError, Offer

_KINDS = {
    "maxi": "everything",
    "nopic": "without pictures",
    "mini": "only the start of each article",
}
_WIDEST_NAME = 48


def _size(count: int) -> str:
    """``count`` bytes, the way a folder shows them."""
    size, unit = count / 1024, "KB"
    for larger in ("MB", "GB"):
        if size < 1024:
            break
        size, unit = size / 1024, larger
    return f"{size:.1f} {unit}"


def _language(text: str) -> str:
    code = text.lower()
    if not (code.isalpha() and code.isascii() and len(code) in (2, 3)):
        raise argparse.ArgumentTypeError("give a code, such as en or eng")
    return three_letters(code)


# Windows calls it an invalid argument.
_PIPE_IS_CLOSED = (errno.EPIPE, errno.EINVAL)


def _run(command: Callable[[], int]) -> int:
    """Run ``command``, and turn what can go wrong into a line and an exit code."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            # Titles are in every language, and a pipe on Windows is not.
            stream.reconfigure(errors="replace")
    try:
        code = command()
        sys.stdout.flush()
        return code
    except OSError as e:
        if e.errno not in _PIPE_IS_CLOSED:
            raise
        # As in `openzim-mcp find | head`. Python would complain when it ends.
        if isinstance(sys.stdout, io.TextIOWrapper):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1
    except CatalogError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130


def find_main(argv: Optional[List[str]] = None) -> int:
    """List what the catalogue has. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="openzim-mcp find",
        description=(
            "Look for archives in the Kiwix catalogue: Wikipedia, Stack Exchange, "
            "manuals, books, talks and more."
        ),
    )
    parser.add_argument("words", nargs="*", help="words in its title or description")
    parser.add_argument("--language", type=_language, metavar="CODE")
    parser.add_argument("--category", default="", help="such as wikipedia or ted")
    parser.add_argument("--limit", type=int, default=20, metavar="N")
    args = parser.parse_args(argv)
    if not (args.words or args.language or args.category):
        parser.error("say what to look for, such as: openzim-mcp find medicine")
    return _run(lambda: _find(args))


def _find(args: argparse.Namespace) -> int:
    with catalog.connect() as client:
        offers, total = catalog.search(
            client,
            " ".join(args.words),
            language=args.language or "",
            category=args.category,
            most=max(args.limit, 1),
        )
    if not offers:
        print("Nothing in the catalogue has all of this. Try fewer words, or others.")
        return 0
    width = min(max(len(offer.name) for offer in offers), _WIDEST_NAME)
    for offer in offers:
        about = ": ".join(filter(None, (offer.title, offer.summary)))
        size = _size(offer.size)
        print(f"{offer.name:<{width}}  {size:>8}  {offer.edition}  {about}")
    print()
    kinds = {offer.name.rpartition("_")[2] for offer in offers}
    for kind, meaning in _KINDS.items():
        if kind in kinds:
            print(f"{kind}: {meaning}")
    if total > len(offers):
        print(f"These are {len(offers)} of {total}. Add a word, or use --limit.")
    print(f"To get one: openzim-mcp download {offers[0].name} --to ~/zim-files")
    return 0


def download_main(argv: Optional[List[str]] = None) -> int:
    """Download archives by name. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="openzim-mcp download",
        description=(
            "Download archives from Kiwix and check them. Stopped half way, the "
            "same command goes on from there."
        ),
    )
    parser.add_argument(
        "names", nargs="+", metavar="NAME", help="as `openzim-mcp find` lists it"
    )
    parser.add_argument(
        "--to", type=Path, default=Path(), metavar="FOLDER", help="default: this one"
    )
    parser.add_argument("--quiet", action="store_true", help="do not show progress")
    args = parser.parse_args(argv)
    return _run(lambda: _download_all(args))


def _download_all(args: argparse.Namespace) -> int:
    try:
        folder = args.to.expanduser()
    except RuntimeError as e:
        raise CatalogError(f"{args.to}: {e}") from e
    failed = False
    try:
        with catalog.connect() as client:
            for name in args.names:
                try:
                    _download(client, name, folder, quiet=args.quiet)
                except (CatalogError, OSError) as e:
                    print(f"error: {e}", file=sys.stderr)
                    failed = True
    except KeyboardInterrupt:
        print("\nStopped. Give the same command to go on from here.", file=sys.stderr)
        return 130
    if failed:
        return 1
    shown = f'"{folder}"' if " " in str(folder) else folder
    print(f"To use it: openzim-mcp {shown}")
    return 0


def _download(
    client: catalog.httpx2.Client, name: str, folder: Path, quiet: bool
) -> None:
    offer = _choose(client, name)
    target = folder / offer.file
    if target.exists():
        if target.stat().st_size != offer.size:
            raise CatalogError(
                f"{target} is there already, but is not the file that Kiwix has. "
                "Move it away to download that"
            )
        print(f"{target} is there already.")
        return
    print(f"{offer.file}, {_size(offer.size)}", flush=True)
    note: Callable[[str], None] = lambda text: print(text, file=sys.stderr, flush=True)
    catalog.fetch(client, offer, folder, _teller(offer.size, quiet), note)
    print(f"The checksum matches. Saved {target}")
    for other in sorted(folder.glob("*.zim")):
        if other != target and catalog.without_edition(other.name) == offer.name:
            print(f"An older edition is still there: {other}")


def _choose(client: catalog.httpx2.Client, asked: str) -> Offer:
    """The one archive that ``asked`` names."""
    name = catalog.without_edition(asked)
    offers = catalog.offers_named(client, name)
    if not offers:
        words = name.replace("_", " ")
        raise CatalogError(
            f"the catalogue has no archive called {name}. To look for it: "
            f"openzim-mcp find {words}"
        )
    if len(offers) > 1:
        names = ", ".join(f"{o.name} ({_size(o.size)})" for o in offers)
        raise CatalogError(f"{name} comes in several kinds. Name one: {names}")
    offer = offers[0]
    if asked.removesuffix(".zim") not in (name, offer.file.removesuffix(".zim")):
        raise CatalogError(f"the catalogue no longer has {asked}, only {offer.file}")
    return offer


def _teller(size: int, quiet: bool) -> Callable[[int], None]:
    """Something to call with the bytes there are, which says so now and then."""
    live = sys.stderr.isatty()
    shown = [-1, time.monotonic() - 1]

    def tell(have: int) -> None:
        percent, now = have * 100 // size, time.monotonic()
        due = percent == 100 or (
            now - shown[1] >= 0.5 if live else percent // 10 > shown[0] // 10
        )
        if quiet or percent == shown[0] or not due:
            return
        shown[:] = percent, now
        line = f"{percent:>4}%  {_size(have)} of {_size(size)}"
        if percent == 100:
            # Which takes minutes for the largest.
            line += ", checking it"
        end = "\r" if live and percent < 100 else "\n"
        print(f"{line:<40}", end=end, file=sys.stderr, flush=True)

    return tell
