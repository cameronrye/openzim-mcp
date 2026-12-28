"""The Kiwix catalogue: which archives there are, and getting one of them.

Only the commands ``find`` and ``download`` use this. The server itself never
fetches anything, whatever it is asked.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time

# The catalogue comes over https from one host, and expat bounds what an
# entity may grow to.
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import httpx2

from openzim_mcp import __version__

_CATALOG = "https://opds.library.kiwix.org/catalog/v2/entries"
_ATOM = "{http://www.w3.org/2005/Atom}"

_FILE = re.compile(r"[A-Za-z0-9][\w.\-]*\.zim", re.ASCII)
_EDITION = re.compile(r"_\d{4}-\d{2}[a-z]?$", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}(?=\s|$)", re.ASCII)

_NOTHING_AFTER_THAT = 416
_TOO_MANY_REQUESTS = 429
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
    """The server could not be asked just now."""


def connect(transport: Optional[httpx2.BaseTransport] = None) -> httpx2.Client:
    """A connection for the functions below."""
    return httpx2.Client(
        transport=transport,
        headers={"User-Agent": f"openzim-mcp/{__version__}"},
        timeout=30,
        # Every file is served by a mirror near the person who asks.
        follow_redirects=True,
        event_hooks={"request": [_only_https]},
    )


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
) -> Path:
    """Download ``offer`` into ``folder`` and return the file.

    What has come so far is kept beside it under a name of its own, so a server
    that reads the folder never sees half a file, and the next try goes on from
    there. ``tell`` is given the number of bytes there are.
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
    _receive(client, offer, part, tell)
    with part.open("rb") as file:
        actual = hashlib.file_digest(file, "sha256").hexdigest()
    if actual != expected:
        part.unlink()
        raise CatalogError(
            f"{offer.file} does not match its checksum, so it was thrown away. Give "
            "the same command to download it again"
        )
    os.replace(part, target)
    return target


def _checksum(client: httpx2.Client, offer: Offer) -> str:
    """The checksum from Kiwix itself. The file comes from a mirror."""
    try:
        reply = client.get(f"{offer.url}.sha256")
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
    client: httpx2.Client, offer: Offer, part: Path, tell: Callable[[int], None]
) -> None:
    """Fill ``part``, going on from what it has as often as that helps."""
    failed = 0
    while True:
        before = _size(part)
        try:
            _receive_once(client, offer, part, before, tell)
            return
        except (httpx2.TransportError, _TryAgain) as e:
            failed = 0 if _size(part) > before else failed + 1
            if failed == _TRIES:
                raise CatalogError(
                    f"lost the connection: {e}. Give the same command to go on from "
                    "here"
                ) from e
            time.sleep(2**failed)
        except httpx2.HTTPError as e:
            raise CatalogError(f"could not download {offer.file}: {e}") from e


def _receive_once(
    client: httpx2.Client,
    offer: Offer,
    part: Path,
    begin: int,
    tell: Callable[[int], None],
) -> None:
    # Packed, the bytes would not be those that a range counts.
    headers: Dict[str, Any] = {"Accept-Encoding": "identity"}
    if begin:
        headers["Range"] = f"bytes={begin}-"
    with client.stream("GET", offer.url, headers=headers) as reply:
        status = reply.status_code
        if begin and status == _NOTHING_AFTER_THAT:
            # There is nothing after what is there. The checksum tells if it is all.
            return
        if status >= 500 or status == _TOO_MANY_REQUESTS:
            raise _TryAgain(f"{reply.url.host} answered {status}")
        if not reply.is_success:
            raise CatalogError(f"{reply.url.host} answered {status} for {offer.file}")
        goes_on = status == httpx2.codes.PARTIAL_CONTENT
        have = begin if goes_on else 0
        with part.open("ab" if goes_on else "wb") as file:
            # As it comes: of a larger piece, the part before a break is lost.
            for chunk in reply.iter_raw():
                file.write(chunk)
                have += len(chunk)
                tell(have)
