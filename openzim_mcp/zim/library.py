"""Finding the archive of a library that a question is for."""

from __future__ import annotations

import logging
import math
import time
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
)

from libzim.reader import Archive  # type: ignore[import-untyped]

import openzim_mcp.zim_operations as _zim_ops_mod
from openzim_mcp.archive_types import detect_archive_type
from openzim_mcp.bundle import open_archive_token
from openzim_mcp.library import (
    About,
    Fit,
    Page,
    archive_names,
    described,
    fit,
    subject,
    without_its_name,
)
from openzim_mcp.map_questions import (
    MapQuestion,
    fold_name,
    is_kind,
    parse_map_question,
)
from openzim_mcp.pagination import archive_identity
from openzim_mcp.zim.maps import is_map

if TYPE_CHECKING:
    from openzim_mcp.passages import PassageIndexes

logger = logging.getLogger(__name__)

# What is found by then is used. A search takes a few milliseconds, so only a
# very large library on a slow disk comes near it.
_MOST_SECONDS = 5.0
_BY_TEXT = 8
_BY_TITLE = 5
# Only a map can tell the way, or what is near. Where a place is, or how far
# away, a page about it tells better: there is a street called Moon.
_ON_THE_MAP = {"near": 3.0, "route": 3.0}
_ALSO_ON_THE_MAP = 1.5
_DESCRIBES = ("Name", "Title", "Description", "Language", "Creator", "Scraper", "Tags")
_MOST_METADATA = 2_000


def _about(archive: Archive, name: str) -> About:
    """What an archive says of itself."""
    said: Dict[str, str] = {}
    for key in _DESCRIBES:
        try:
            text = bytes(archive.get_metadata(key)[:_MOST_METADATA])
        except (RuntimeError, KeyError):
            continue
        said[key] = text.decode("utf-8", errors="replace")
    words = described([name, *(said.get(key, "") for key in _DESCRIBES[:3])])
    kind, _ = detect_archive_type(said)
    return About(
        words,
        archive.article_count,
        dictionary=kind == "wiktionary" or described(["dictionary"]) <= words,
        is_map=is_map(archive),
        title=said.get("Title", ""),
        description=said.get("Description", ""),
        language=said.get("Language", ""),
    )


def _pages(archive: Archive, paths: Iterable[str]) -> List[Page]:
    """The pages at ``paths``. One under another name keeps that name."""
    found = []
    for path in dict.fromkeys(paths):
        try:
            entry = archive.get_entry_by_path(path)
            title = entry.title or entry.path
            if entry.is_redirect:
                entry = entry.get_redirect_entry()
            other = fold_name(title) != fold_name(entry.title or entry.path)
            found.append(Page(entry.path, title, other))
        except (RuntimeError, KeyError):
            continue
    return found


def _titled(archive: Archive, text: str, most: int) -> List[str]:
    """Paths of the pages whose title starts with, or holds, ``text``."""
    if not archive.has_title_index:
        return []
    search = _zim_ops_mod.SuggestionSearcher(archive).suggest(text)
    return list(search.getResults(0, most))


def _best_pages(archive: Archive, text: str) -> Tuple[List[Page], int]:
    """An archive's best pages for ``text``, and how many hold its words."""
    paths: List[str] = []
    matches = 0
    if archive.has_fulltext_index:
        search = _zim_ops_mod.Searcher(archive).search(
            _zim_ops_mod.Query().set_query(text)
        )
        matches = search.getEstimatedMatches()
        paths += search.getResults(0, _BY_TEXT)
    return _pages(archive, paths + _titled(archive, text, _BY_TITLE)), matches


class _LibraryMixin:
    """Methods of ZimOperations that look across the library."""

    if TYPE_CHECKING:
        _passage_indexes: PassageIndexes
        _described: Dict[Tuple[str, str], About]

        def _validate_zim_path(self, zim_file_path: str) -> Path:
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

        def list_zim_files_data(
            self, name_filter: Optional[str] = None
        ) -> List[Dict[str, Any]]:
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

        def map_knows(
            self, archive: Archive, path: Path, question: MapQuestion, *, wait: bool
        ) -> bool:
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

    def _each_archive(
        self, look: Callable[[Archive, Path], Optional[Fit]], only: Optional[str] = None
    ) -> List[Fit]:
        """What ``look`` makes of every archive, or of one, the best first.

        An archive that cannot be read is passed over: the others may answer.
        """
        fits = []
        end = time.monotonic() + _MOST_SECONDS
        rows = [{"path": only}] if only else self.list_zim_files_data()
        for row in rows:
            name = str(row.get("path") or "")
            try:
                path = self._validate_zim_path(name)
                with _zim_ops_mod.zim_archive(path) as archive:
                    found = look(archive, path)
                if found:
                    fits.append(found)
            except Exception as e:
                logger.debug("passed over %s: %s", name, e)
            if time.monotonic() > end:
                logger.info("stopped looking through the library at %s", name)
                break
        return sorted(fits, key=lambda found: -found.score)

    def fitting_archives(self, query: str, asked: Optional[str] = None) -> List[Fit]:
        """The archives that have something for ``query``, the best first.

        ``asked`` is the whole question where ``query`` is only a part of it.
        """
        asked = asked or query
        text = subject(query)
        question = parse_map_question(asked)
        maps: List[Path] = []

        def look(archive: Archive, path: Path) -> Optional[Fit]:
            about = self._about(archive, path)
            if question and about.is_map:
                maps.append(path)
                if self.map_knows(archive, path, question, wait=False):
                    score = _ON_THE_MAP.get(question.ask, _ALSO_ON_THE_MAP)
                    return Fit(str(path), score, whole=True)
            return self._fit(archive, path, about, text, asked)

        fits = self._each_archive(look)
        if not question or len(maps) != 1 or not _only_for_a_map(question):
            return fits
        path = maps[0]
        if any(found.archive == str(path) for found in fits):
            return fits
        # Its streets can only be found once it has been indexed.
        with _zim_ops_mod.zim_archive(path) as archive:
            if self.map_knows(archive, path, question, wait=True):
                score = _ON_THE_MAP.get(question.ask, _ALSO_ON_THE_MAP)
                fits.append(Fit(str(path), score, whole=True))
        return sorted(fits, key=lambda found: -found.score)

    def _fit(
        self, archive: Archive, path: Path, about: About, text: str, asked: str
    ) -> Optional[Fit]:
        """How well the pages of one archive answer ``asked``, by its ``text``."""
        instead = ""
        pages, matches = _best_pages(archive, text)
        if not pages:
            rest = without_its_name(text, about)
            if rest and rest != text:
                pages, matches = _best_pages(archive, rest)
                instead = rest
        passages = self._passage_indexes.get(archive, path, start=False)
        if passages:
            known = {page.path for page in pages}
            more, count = passages.find(text, known, _BY_TITLE)
            pages += [Page(passage.path, passage.title) for passage in more]
            matches += count
        found = fit(str(path), asked, about, pages, matches)
        return found._replace(instead=instead) if found else None

    def archives_with(
        self, name: str, *, begins: bool = False, only: Optional[str] = None
    ) -> List[Fit]:
        """The archives with a page called ``name``, by title or by path.

        With ``begins``, one whose title begins that way will do. ``only`` is
        the path of the one archive to look in.
        """
        wanted = fold_name(name.replace("_", " "))
        if not wanted:
            return []

        def look(archive: Archive, path: Path) -> Optional[Fit]:
            paths = [
                p
                for p in (name, name.replace(" ", "_"))
                if archive.has_entry_by_path(p)
            ]
            by_path = bool(paths)
            paths += _titled(archive, name.replace("_", " "), _BY_TITLE)
            pages = [
                page
                for page in _pages(archive, paths)
                if any(
                    called == wanted or (begins and called.startswith(wanted))
                    for called in (
                        fold_name(page.title),
                        fold_name(page.path.replace("_", " ")),
                    )
                )
            ]
            if not pages:
                return None
            # The larger archive has more to say about the same thing.
            size = math.log1p(archive.article_count) / 100
            return Fit(str(path), 1.0 + by_path + size, (pages[0],), whole=True)

        return self._each_archive(look, only)

    def describe_library(self) -> str:
        """What each archive is, one line for each."""
        rows = self.list_zim_files_data()
        paths = [str(row.get("path") or "") for row in rows]
        lines = []
        for name, listed in zip(archive_names(paths), paths):
            try:
                path = self._validate_zim_path(listed)
                with _zim_ops_mod.zim_archive(path) as archive:
                    about = self._about(archive, path).line
            except Exception as e:
                logger.debug("could not describe %s: %s", listed, e)
                about = "cannot be read"
            lines.append(f"- `{name}`: {about}")
        return "\n".join(lines)

    def archive_a_cursor_is_from(self, identity: str) -> Optional[str]:
        """The archive that gave out a cursor, from what the cursor says."""
        for row in self.list_zim_files_data():
            name = str(row.get("path") or "")
            try:
                if archive_identity(self._validate_zim_path(name)) == identity:
                    return name
            except Exception as e:
                logger.debug("passed over %s: %s", name, e)
        return None

    def _about(self, archive: Archive, path: Path) -> About:
        """What an archive says of itself, read once for each file."""
        key = (str(path), open_archive_token(path))
        if key not in self._described:
            self._described[key] = _about(archive, path.stem)
        return self._described[key]


def _only_for_a_map(question: MapQuestion) -> bool:
    """Whether a page of text could hardly answer ``question``."""
    if question.ask in ("route", "far"):
        return bool(question.what)
    return question.ask == "near" and (not question.what or is_kind(question.what))
