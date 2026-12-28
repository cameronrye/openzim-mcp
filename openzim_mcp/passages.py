"""Search text that an archive holds and its own index leaves out.

What is said in a video is in a subtitle file, which no archive indexes. The
text of a PDF is indexed since the middle of 2024, and not in older libraries.
A lesson of freeCodeCamp and what a simulation is about are beside their pages.
All are read once, the first time such an archive is searched, into an index
that lives in memory. Nothing is written beside the archive.

Most take a few seconds and a set of thousands of talks a quarter of a minute.
A search waits a little for it, then answers from what has been read so far and
says so.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path
from time import monotonic
from typing import Any, Collection, Dict, List, NamedTuple, Optional, Sequence, Tuple
from unicodedata import category, normalize

from openzim_mcp.app_pages import inner_text
from openzim_mcp.bundle import open_archive_token
from openzim_mcp.course_pages import what_it_teaches
from openzim_mcp.timeout_utils import _DaemonExecutor

logger = logging.getLogger(__name__)

# How long the search that starts an index waits for it.
MAX_WAIT_S = 10.0
# What they take is bounded by their text. This only bounds how many there are.
_MOST_KEPT = 16
# Every TED talk there is comes to about 75 million characters.
_MOST_TEXT = 100_000_000
# Each page is opened to see whether it has a video. Beyond this it is a wiki
# with a few clips in it.
_MOST_PAGES = 50_000
_MOST_ENTRIES = 1_000_000
_MOST_WORDS = 12
_SHOWN_WORDS = 48

# Up to this many lessons or simulations are read in a second or two. That is
# soon enough for a question put to every archive.
_QUICK_PAGES = 2_000
_QUICK_WAIT_S = 2.0

# Reading stops then, whatever is left. The next archive is waiting.
_MOST_SECONDS = 600

# Thai, Lao, Burmese, Khmer, Japanese and Chinese put no space between words.
# With one between their letters, which nobody sees, a word is found inside a
# sentence: its letters are a phrase.
_UNSPACED = (
    "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff"
    "\u3005-\u3007\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf"
    "\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff"
)
_LETTER = re.compile(rf"(?=[{_UNSPACED}])(?=\w)|(?<=[{_UNSPACED}])(?=[^{_UNSPACED}])")
_NO_SPACE = "\u200b"
_PAGE = "text/html"
_PDF = "application/pdf"
_SUBTITLES = "text/vtt"
# A passage is short, so it may well lack these and still be about the rest.
_SMALL_WORDS = frozenset(
    "a about an and are as at be by for from in is it of on or that the this to "
    "was were with".split()
)


def _well_formed(text: str) -> str:
    """``text`` in the one form that is stored and searched for.

    Without half characters, which a damaged file can hold and nothing can store.
    """
    return normalize("NFC", text.encode("utf-8", "replace").decode())


def _words(text: str) -> List[str]:
    """The words of a text, each with the vowels and accents set on its letters."""
    return "".join(
        c if c.isalnum() or category(c)[0] == "M" else " " for c in text
    ).split()


class Passage(NamedTuple):
    """The part of a page that answers a search, and where in it that is."""

    path: str
    title: str
    place: str
    text: str


class PassageIndex:
    """The passages of one archive. It can be searched while it is filled."""

    def __init__(self) -> None:
        """Start empty."""
        self._lock = threading.Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute(
            "CREATE VIRTUAL TABLE passage USING fts5(text, place UNINDEXED, "
            'page UNINDEXED, tokenize = "porter unicode61 remove_diacritics 2 '
            "categories 'L* N* Co M*'\")"
        )
        self._pages: List[Tuple[str, str]] = []
        self.size = 0
        self._started = monotonic()
        self.finished = threading.Event()
        # Between 0 and 1. It stays below 1 when the reading was cut short.
        self.progress = 0.0

    @property
    def read(self) -> int:
        """How many pages are in it."""
        return len(self._pages)

    @property
    def full(self) -> bool:
        """Whether it has reached the size it may take in memory."""
        return self.size >= _MOST_TEXT

    def add(self, path: str, title: str, said: Sequence[Tuple[str, str]]) -> None:
        """Add a page and its passages, each a place and a text."""
        title = " ".join(_well_formed(title).split())
        texts = [
            (_LETTER.sub(_NO_SPACE, _well_formed(text)), place) for place, text in said
        ]
        with self._lock:
            page = len(self._pages)
            self._pages.append((path, title))
            self._db.executemany(
                "INSERT INTO passage VALUES (?, ?, ?)",
                [(text, place, page) for text, place in texts],
            )
            self.size += sum(len(text) for text, _ in texts)

    def wait(self) -> None:
        """Give an index that was just started a little time to be complete."""
        self.finished.wait(max(0.0, self._started + MAX_WAIT_S - monotonic()))

    def find(
        self, query: str, known: Collection[str], most: int
    ) -> Tuple[List[Passage], int]:
        """The best passage of up to ``most`` pages, and how many there are.

        A page counts when it has every word, as in a search of the archive.
        ``known`` are paths that are not wanted.
        """
        asked = list(dict.fromkeys(_words(_well_formed(query))))
        telling = [word for word in asked if word.lower() not in _SMALL_WORDS]
        words = [f'"{_LETTER.sub(_NO_SPACE, word)}"' for word in telling or asked][
            :_MOST_WORDS
        ]
        if not words:
            return [], 0
        one = "SELECT page FROM passage WHERE passage MATCH ?"
        with self._lock:
            pages = {
                page
                for (page,) in self._db.execute(
                    " INTERSECT ".join([one] * len(words)), words
                )
                if self._pages[page][0] not in known
            }
            # The first passage of a page is its best: they come ranked.
            best: Dict[int, int] = {}
            any_word = " OR ".join(words)
            ranked = self._db.execute(
                "SELECT rowid, page FROM passage WHERE passage MATCH ? ORDER BY rank",
                (any_word,),
            )
            while len(best) < min(most, len(pages)):
                row, page = next(ranked)
                if page in pages:
                    best.setdefault(page, row)
            found = []
            for page, row in best.items():
                place, text = self._db.execute(
                    "SELECT place, snippet(passage, 0, '', '', '…', ?) "
                    "FROM passage WHERE passage MATCH ? AND rowid = ?",
                    (_SHOWN_WORDS, any_word, row),
                ).fetchone()
                text = text.replace(_NO_SPACE, "")
                found.append(Passage(*self._pages[page], place, text))
        return found, len(pages)


def fill(index: PassageIndex, archive: Any, counts: Dict[str, int]) -> None:
    """Read what ``archive`` holds beyond its own index into ``index``."""
    pdfs = counts[_PDF] > 0
    pages = counts[_PAGE] <= _MOST_PAGES and (
        counts[_SUBTITLES] > 0 or bool(what_it_teaches(archive))
    )
    total = archive.all_entry_count
    end = monotonic() + _MOST_SECONDS
    for number in range(total):
        index.progress = number / total
        if index.full or monotonic() > end:
            return
        if not (pdfs or pages):
            break
        entry = archive._get_entry_by_id(number)
        if entry.is_redirect:
            continue
        item = entry.get_item()
        mime = item.mimetype
        is_pdf = mime.startswith(_PDF)
        if not (pdfs if is_pdf else pages and mime.startswith(_PAGE)):
            continue
        if _is_known(index, archive, entry.path, item, is_pdf):
            pdfs = False
    index.progress = 1.0


def _is_known(
    index: PassageIndex, archive: Any, path: str, item: Any, is_pdf: bool
) -> bool:
    """Whether the archive finds this PDF itself. If not, add the entry."""
    try:
        found = inner_text(archive, path, item.mimetype, bytes(item.content))
        if found:
            title, said = found
            if is_pdf and _is_indexed(archive, path, said):
                return True
            index.add(path, title, said)
    except Exception as e:
        logger.info("could not read %s for the search: %s", path, e)
    return False


def _is_indexed(archive: Any, path: str, said: Sequence[Tuple[str, str]]) -> bool:
    """Whether the archive's own search finds this document by its text."""
    from libzim.search import (  # type: ignore[import-untyped]
        Query,
        Searcher,
    )

    text = max((text for place, text in said if place), key=len, default="")
    # Its six longest words are as good as a quotation.
    words = sorted({w for w in _words(text) if not w.isdecimal()}, key=len)[-6:]
    search = Searcher(archive).search(Query().set_query(" ".join(words)))
    return path in set(search.getResults(0, 50))


def _count(archive: Any, *kinds: str) -> Dict[str, int]:
    """How many entries there are of each kind, from the archive's metadata."""
    from openzim_mcp.zim.archive import _parse_counter_metadata

    try:
        counts = _parse_counter_metadata(archive.get_metadata("Counter").decode())
    except (KeyError, RuntimeError):
        counts = {}
    return {
        kind: sum(n for mime, n in counts.items() if mime.startswith(kind))
        for kind in kinds
    }


class PassageIndexes:
    """The indexes one server has in memory."""

    def __init__(self) -> None:
        """Start with none."""
        self._kept: OrderedDict[Tuple[str, str], PassageIndex] = OrderedDict()
        self._lock = threading.Lock()
        # One at a time: it keeps a processor busy.
        self._worker = _DaemonExecutor(1, "passage-index")

    def get(
        self, archive: Any, path: str | Path, *, start: bool = True
    ) -> Optional[PassageIndex]:
        """The index of an open archive, or ``None`` when it needs none.

        With ``start`` unset, one that is not there already is empty and stays
        so: a search across every archive should not set off the reading of each.
        Lessons and simulations are read all the same when there is room, because
        that takes a moment.
        """
        # Names this very file, so an archive replaced on disk is read anew.
        key = (str(path), open_archive_token(path))
        wait = 0.0
        with self._lock:
            index = self._kept.get(key)
            if index is not None:
                self._kept.move_to_end(key)
            else:
                counts = _count(archive, _SUBTITLES, _PDF, _PAGE)
                courses = bool(what_it_teaches(archive))
                holds_more = counts[_SUBTITLES] or counts[_PDF] or courses
                if not holds_more or archive.all_entry_count > _MOST_ENTRIES:
                    return None
                index = PassageIndex()
                quick = (
                    courses
                    and counts[_PAGE] <= _QUICK_PAGES
                    and len(self._kept) < _MOST_KEPT
                )
                if start or quick:
                    self._make_room()
                    self._kept[key] = index
                    self._worker.submit(self._fill, index, archive, counts)
                    if not start:
                        wait = _QUICK_WAIT_S
        if start:
            index.wait()
        elif wait:
            index.finished.wait(wait)
        return index

    def _make_room(self) -> None:
        """Drop those used longest ago, but none that is still being read."""
        done = [key for key, index in self._kept.items() if index.finished.is_set()]
        for key in done:
            size = sum(index.size for index in self._kept.values())
            if len(self._kept) < _MOST_KEPT and size < _MOST_TEXT:
                break
            del self._kept[key]

    @staticmethod
    def _fill(index: PassageIndex, archive: Any, counts: Dict[str, int]) -> None:
        try:
            fill(index, archive, counts)
        except Exception as e:
            logger.warning("could not read an archive for the search: %r", e)
        finally:
            index.finished.set()
