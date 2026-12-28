"""The Kiwix catalogue: which archives there are, and getting one of them.

Only the commands ``find`` and ``download`` use this. The server itself never
fetches anything, whatever it is asked.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import time

# The catalogue comes over https from one host, and expat bounds what an
# entity may grow to.
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path
from typing import (
    BinaryIO,
    Callable,
    Dict,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Tuple,
)

import httpx2

from openzim_mcp import __version__

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_CATALOG = "https://opds.library.kiwix.org/catalog/v2/entries"
_ATOM = "{http://www.w3.org/2005/Atom}"

_FILE = re.compile(r"[A-Za-z0-9][\w.\-]*\.zim", re.ASCII)
_EDITION = re.compile(r"_\d{4}-\d{2}[a-z]?$", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}(?=\s|$)", re.ASCII)

_RANGE = re.compile(r"bytes (\d+)-\d+/(\d+)", re.ASCII)
# Where the lock is on Windows, which keeps others from reading there as well.
_FAR_BEYOND = 1 << 48
# How often to try again when nothing at all came the last time.
_TRIES = 6


class CatalogError(Exception):
    """What went wrong, said for the person who gave the command."""


class Offer(NamedTuple):
    """An archive that can be downloaded."""

    # The name of its file without the edition. No two archives share one.
    name: str
    edition: str
    url: str
    size: int
    title: str
    summary: str

    @property
    def file(self) -> str:
        """What its file is called."""
        return self.url.rsplit("/", 1)[1]


class _TryAgain(Exception):
    """The answer was not the file. The next one may be, from another mirror."""


def connect(transport: Optional[httpx2.BaseTransport] = None) -> httpx2.Client:
    """A connection for the functions below."""
    try:
        return httpx2.Client(
            transport=transport,
            headers={"User-Agent": f"openzim-mcp/{__version__}"},
            timeout=30,
            # Every file is served by a mirror near the person who asks.
            follow_redirects=True,
            event_hooks={"request": [_only_https]},
        )
    except (ImportError, OSError, ValueError, httpx2.InvalidURL) as e:
        # A proxy or a certificate file, named by an environment variable.
        raise CatalogError(f"the network settings do not work: {e}") from e


def _only_https(request: httpx2.Request) -> None:
    if request.url.scheme != "https":
        raise CatalogError(f"{request.url.host} does not offer the file over https")


def search(
    client: httpx2.Client,
    words: str = "",
    *,
    language: str = "",
    category: str = "",
    most: int,
) -> Tuple[List[Offer], int]:
    """The archives with all of ``words``, and how many there are in all."""
    return _entries(client, most, q=words, lang=language, category=category)


def offers_named(client: httpx2.Client, name: str) -> List[Offer]:
    """The archive called ``name``, or those it could mean.

    A name can end in the kind of archive, as in ``wikipedia_en_all_maxi``. The
    catalogue keeps that apart.
    """
    if not name:
        return []
    offers, _ = _entries(client, 50, name=name)
    if not offers and "_" in name:
        offers, _ = _entries(client, 50, name=name.rpartition("_")[0])
        offers = [offer for offer in offers if offer.name == name]
    exact = [offer for offer in offers if offer.name == name]
    return exact or offers


def without_edition(name: str) -> str:
    """``devdocs_en_bash_2026-10.zim`` as ``devdocs_en_bash``."""
    return _EDITION.sub("", name.removesuffix(".zim"))


def _entries(
    client: httpx2.Client, most: int, **filters: str
) -> Tuple[List[Offer], int]:
    asked = {key: value for key, value in filters.items() if value}
    try:
        reply = client.get(_CATALOG, params={**asked, "count": str(most)})
        reply.raise_for_status()
    except httpx2.HTTPError as e:
        raise CatalogError(f"could not reach the Kiwix catalogue: {e}") from e
    try:
        feed = ET.fromstring(reply.content)  # nosec B314
        total = int(feed.findtext(f"{_ATOM}totalResults", ""))
    except (ET.ParseError, ValueError) as e:
        raise CatalogError(f"the Kiwix catalogue gave a strange answer: {e}") from e
    found = [_offer(entry) for entry in feed.iter(f"{_ATOM}entry")]
    return [offer for offer in found if offer], total


def _offer(entry: ET.Element) -> Optional[Offer]:
    """What one entry offers, or nothing when it names no proper file."""

    def said(key: str) -> str:
        text = entry.findtext(f"{_ATOM}{key}") or ""
        return "".join(c for c in " ".join(text.split()) if c.isprintable())

    link = entry.find(f"{_ATOM}link[@type='application/x-zim']")
    if link is None:
        return None
    url, size = link.get("href", ""), link.get("length", "")
    file = url.rpartition("/")[2]
    edition = _EDITION.search(file.removesuffix(".zim"))
    if not (
        url.startswith("https://")
        and _FILE.fullmatch(file)
        and edition
        and size.isdecimal()
        and int(size)
    ):
        return None
    name = "_".join(filter(None, (said("name"), said("flavour"))))
    return Offer(name, edition[0][1:], url, int(size), said("title"), said("summary"))


def fetch(
    client: httpx2.Client,
    offer: Offer,
    folder: Path,
    tell: Callable[[int], None],
    note: Callable[[str], None],
) -> Path:
    """Download ``offer`` into ``folder`` and return the file.

    What has come so far is kept beside it under a name of its own, so a server
    that reads the folder never sees half a file, and the next try goes on from
    there. ``tell`` is given the number of bytes there are, ``note`` what there is
    to know in between.
    """
    target = folder / offer.file
    part = folder / f"{offer.file}.part"
    expected = _checksum(client, offer)
    folder.mkdir(parents=True, exist_ok=True)
    missing = offer.size - _size(part)
    free = shutil.disk_usage(folder).free
    if free < missing:
        raise CatalogError(
            f"{offer.file} needs another {missing:,} bytes, and {folder} has "
            f"{free:,} free"
        )
    came = -1
    try:
        with part.open("a+b") as file:
            if not _is_ours(file):
                raise CatalogError(f"{offer.file} is already being downloaded")
            try:
                if target.exists():
                    # It was, until just now.
                    return target
                _receive(client, offer, file, tell, note)
                file.seek(0)
                actual = hashlib.file_digest(file, "sha256").hexdigest()
            finally:
                came = file.seek(0, os.SEEK_END)
    finally:
        if not came:
            part.unlink(missing_ok=True)
    if actual != expected:
        part.unlink()
        raise CatalogError(
            f"{offer.file} does not match its checksum, so it was thrown away. Give "
            "the same command to download it again"
        )
    os.replace(part, target)
    return target


def _is_ours(file: BinaryIO) -> bool:
    """Whether nobody else writes to ``file``, now and until it is closed."""
    try:
        _take(file)
    except (BlockingIOError, PermissionError):
        return False
    except OSError:
        # Some network folders have no locks.
        return True
    return True


if sys.platform == "win32":

    def _take(file: BinaryIO) -> None:
        file.seek(_FAR_BEYOND)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)

else:

    def _take(file: BinaryIO) -> None:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _checksum(client: httpx2.Client, offer: Offer) -> str:
    """The checksum from Kiwix itself. The file comes from a mirror."""
    try:
        reply = client.get(f"{offer.url}.sha256", follow_redirects=False)
        reply.raise_for_status()
    except httpx2.HTTPError as e:
        raise CatalogError(f"could not get the checksum of {offer.file}: {e}") from e
    found = _SHA256.match(reply.text)
    if not found:
        raise CatalogError(f"Kiwix has no checksum for {offer.file}")
    return found[0]


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def _receive(
    client: httpx2.Client,
    offer: Offer,
    file: BinaryIO,
    tell: Callable[[int], None],
    note: Callable[[str], None],
) -> None:
    """Fill ``file``, going on from what it has as often as that helps."""
    failed = 0
    have = file.seek(0, os.SEEK_END)
    if have > offer.size:
        # Of another file that had this name.
        have = file.truncate(0)
    while have < offer.size:
        before, problem = have, ""
        try:
            for chunk in _rest_of(client, offer, have):
                have += file.write(chunk)
                tell(have)
        except (httpx2.TransportError, _TryAgain) as e:
            problem = str(e) or type(e).__name__
        except httpx2.HTTPError as e:
            raise CatalogError(f"could not download {offer.file}: {e}") from e
        failed = 0 if have > before else failed + 1
        if failed == _TRIES:
            raise CatalogError(
                f"could not go on: {problem or 'nothing came'}. Give the same command "
                "to try again from here"
            )
        if have < offer.size and (failed or problem):
            wait = 2**failed
            note(f"{problem or 'nothing came'}. Trying again in {wait} s")
            time.sleep(wait)


def _rest_of(client: httpx2.Client, offer: Offer, begin: int) -> Iterator[bytes]:
    """What the file has after its first ``begin`` bytes, and nothing after that."""
    # Packed, the bytes would not be those that a range counts.
    headers: Dict[str, str] = {"Accept-Encoding": "identity"}
    if begin:
        headers["Range"] = f"bytes={begin}-"
    left = offer.size - begin
    with client.stream("GET", offer.url, headers=headers) as reply:
        skip = begin - _first_byte(reply, offer, begin)
        # As it comes: of a larger piece, the part before a break is lost.
        for chunk in reply.iter_raw():
            wanted = chunk[skip:][:left]
            skip = max(skip - len(chunk), 0)
            left -= len(wanted)
            if wanted:
                yield wanted
            if not left:
                return


def _first_byte(reply: httpx2.Response, offer: Offer, begin: int) -> int:
    """Where in the file ``reply`` begins, once it is sure that it is the file."""
    status, host = reply.status_code, reply.url.host
    if status in (401, 403, 404, 410):
        raise CatalogError(f"{host} answered {status} for {offer.file}")
    if status == 200:
        first, size = "0", reply.headers.get("content-length", str(offer.size))
    else:
        found = _RANGE.match(reply.headers.get("content-range", ""))
        if status != 206 or not found:
            raise _TryAgain(f"{host} answered {status}")
        first, size = found[1], found[2]
    if (
        int(first) > begin
        or size != str(offer.size)
        or reply.headers.get("content-type", "").startswith("text/")
        or reply.headers.get("content-encoding", "identity") != "identity"
    ):
        raise _TryAgain(f"{host} sent something else")
    return int(first)
