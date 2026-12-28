"""Fill in pages whose content is stored beside them.

TED, YouTube and Project Gutenberg archives are web apps. The page a search
finds holds a title and a script, or only a redirect into the app. What was
said is in a subtitle file, and the description of a video or the place of a
book is in a JSON record. ``course_pages`` does the same for the lessons of
freeCodeCamp and the simulations of PhET. ``full_page`` builds the page a reader of the app
would see, as HTML, before anything else looks at it. Sections, summaries,
links, snippets and citations then work as they do on any page. A PDF becomes
a page in the same way.

Nothing here knows about a single archive. A page is recognised by how it is
written, so ordinary pages cost one look at their own bytes, and a record that
is missing or damaged leaves the page as it was.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from collections import Counter
from functools import lru_cache
from html import escape
from posixpath import basename, dirname, join
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote

from bs4 import BeautifulSoup
from bs4.element import Tag

from openzim_mcp import course_pages
from openzim_mcp.app_records import (
    MOST_LISTED,
    Record,
    as_html,
    as_list,
    beside,
    document,
    facts,
    languages,
    link_to,
    read_entry,
    record_at,
    rows_of,
    text_of,
)
from openzim_mcp.content_processor import HTML_PARSER
from openzim_mcp.pdf_text import PdfLocked, PdfText
from openzim_mcp.pdf_text import read as read_pdf
from openzim_mcp.transcripts import as_text, clock, paragraphs

logger = logging.getLogger(__name__)

# What one page may have read in subtitles. An hour of speech is about 100 KB.
_MOST_SUBTITLES = 8_000_000
# Redirect pages are a few hundred bytes, plus a summary for a book.
_MAX_SHELL_BYTES = 65_536
_MOST_DOCUMENTS = 50_000
_PAGE_BLOCKS = frozenset({"body", "main", "article", "[document]"})

_PDF = "application/pdf"
_TRANSCRIPT = "<h2>Transcript</h2>"

# ``URL='../index.html#/watch/<slug>?list=...'``
_ROUTE = re.compile(
    rb"""http-equiv="refresh"[^>]{0,40}URL='([^'#]{0,200})#/([^'?]{1,600})(\?[^']*)?'"""
)
_DURATION = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")
_COVER = re.compile(r"(\d+)_cover")

# Language code and path of a subtitle file.
Subtitle = Tuple[str, str]


def served_as(mime: str) -> str:
    """The type of what ``full_page`` makes of an entry of type ``mime``."""
    return "text/html" if mime.startswith(_PDF) else mime


def full_page(
    archive: Any, path: str, mime: str, raw: bytes, pages: Optional[int] = None
) -> bytes:
    """``raw`` with the content that is stored beside it, or ``raw`` itself.

    ``pages`` is how much of a PDF is enough, for a preview.
    """
    if mime.startswith(_PDF):
        return _pdf_page(archive, path, raw, pages).encode("utf-8", "replace")
    try:
        if mime.startswith("text/vtt"):
            said = paragraphs(raw.decode("utf-8", errors="replace"))
            return as_text(said).encode() if said else raw
        if not mime.startswith("text/html"):
            return raw
        page = _filled_in(archive, path, raw)
        return page.encode("utf-8", "replace") if page else raw
    except Exception as e:
        logger.warning("could not fill in %s: %s", path, e)
        return raw


def inner_text(
    archive: Any, path: str, mime: str, raw: bytes
) -> Optional[Tuple[str, List[Tuple[str, str]]]]:
    """What a search of the archive misses in this entry, or ``None``.

    The title, and passages of text, each with its place: a time or a page.
    The first has no place and says what the video or document is.
    """
    if mime.startswith(_PDF):
        title, about = _pdf_record(archive, path)
        known = (title, text_of(about, "aut"), text_of(about, "dsc"))
        pages = [(f"Page {number}", text) for number, text in read_pdf(raw).pages]
        return title, [("", " ".join(filter(None, known))), *pages]
    taught = course_pages.passages(archive, path, raw)
    if taught:
        return str(archive.get_entry_by_path(path).title), taught
    page = _filled_in(archive, path, raw)
    if page is None or _TRANSCRIPT not in page:
        return None
    soup = BeautifulSoup(page, HTML_PARSER)
    said = []
    for heading in soup.find_all("h2", string="Transcript"):
        for paragraph in heading.find_next_siblings("p"):
            time = paragraph.find("b", recursive=False)
            if time is None:
                break
            at = f"At {time.extract().get_text()}"
            said.append((at, paragraph.extract().get_text(" ", strip=True)))
    title = str(archive.get_entry_by_path(path).title)
    return title, [("", soup.get_text(" ", strip=True)), *said]


def _filled_in(archive: Any, path: str, raw: bytes) -> Optional[str]:
    if b"<track" in raw:
        return _page_with_player(archive, path, raw)
    if len(raw) > _MAX_SHELL_BYTES:
        return None
    page = course_pages.filled_in(archive, path, raw)
    if page:
        return page
    if b"#/" in raw:
        return _routed_page(archive, path, raw)
    if b"nautilus.js" in raw:
        return _documents_page(archive, path, raw)
    if b"assets/app.js" in raw and b"assets/db.js" in raw:
        return _talks_page(archive, path)
    if basename(path) == "index.html" and b'type="module"' in raw:
        root = dirname(path)
        return _channel_page(archive, path, root) or _library_page(archive, path, root)
    return None


# -- subtitles --------------------------------------------------------------


def _by_preference(archive: Any, subtitles: Sequence[Subtitle]) -> List[Subtitle]:
    """The archive's own languages first, then English, then as listed."""
    wanted = languages(archive)

    def place(subtitle: Subtitle) -> int:
        code = subtitle[0].lower().split("-")[0]
        return wanted.index(code) if code in wanted else len(wanted)

    return sorted(subtitles, key=place)


def _transcript(
    archive: Any, subtitles: Sequence[Subtitle], most: int = _MOST_SUBTITLES
) -> Tuple[str, str, int]:
    """``(language, HTML, bytes read)`` for the best subtitles that can be read."""
    ordered = _by_preference(archive, subtitles)
    size = 0
    for code, path in ordered:
        raw = read_entry(archive, path, most - size)
        size += len(raw or b"")
        said = paragraphs(raw.decode("utf-8", errors="replace")) if raw else []
        if not said:
            continue
        body = "".join(
            f"<p><b>{clock(start)}</b> {escape(text)}</p>" for start, text in said
        )
        others = [subtitle for subtitle in ordered if subtitle[1] != path]
        also = ""
        if others:
            # One path shows the pattern. Forty would outgrow a short talk.
            first, at = others[0]
            named = [f"{escape(first)} (<code>{escape(at)}</code>)"]
            named += [escape(other) for other, _ in others[1:]]
            also = f"<p>Also in {', '.join(named)}.</p>"
        return code, f"{_TRANSCRIPT}{body}{also}", size
    return "", "", size


def _page_with_player(archive: Any, path: str, raw: bytes) -> Optional[str]:
    """A page with a video and subtitles in it, such as a TED talk."""
    soup = BeautifulSoup(raw.decode("utf-8", errors="replace"), HTML_PARSER)
    players = soup.find_all(["video", "audio"], limit=MOST_LISTED)
    videos_in = Counter(id(block) for player in players for block in player.parents)
    spoken, left = "", _MOST_SUBTITLES
    for player in players:
        subtitles = [
            (str(track.get("srclang") or "?"), beside(path, str(track["src"])))
            for track in player.find_all("track", src=True)
            if track.get("kind") in {None, "subtitles", "captions"}
        ]
        language, transcript, size = _transcript(archive, subtitles, left)
        left -= size
        spoken = spoken or language
        # The end of the largest block that is about this video alone: after
        # all that is told about it, before whatever the page goes on to.
        block = None
        for parent in player.parents:
            if parent.name in _PAGE_BLOCKS or videos_in[id(parent)] > 1:
                break
            block = parent
        words = BeautifulSoup(transcript, HTML_PARSER)
        if block is None:
            player.insert_after(words)
        else:
            block.append(words)
    if not spoken:
        return None
    _keep_one_language(soup, spoken)
    return str(soup)


def _keep_one_language(soup: BeautifulSoup, language: str) -> None:
    """Drop the other versions of a text written once per language.

    TED marks them ``class="title lang-nl"``. The default is a copy of one, and
    where there is none these are separate texts, such as a language lesson.
    The title that stays becomes the heading of the page.
    """
    versions: Dict[str, List[Tuple[str, Tag]]] = {}
    for tag in soup.select('p[class*="lang-"]'):
        classes = [str(name) for name in tag["class"]]
        code = next((name[5:] for name in classes if name.startswith("lang-")), "")
        kind = " ".join(name for name in classes if not name.startswith("lang-"))
        versions.setdefault(kind, []).append((code, tag))
    for kind, found in versions.items():
        codes = [code for code, _ in found]
        if "default" not in codes:
            continue
        keep = language if language in codes else "default"
        for code, tag in found:
            if code != keep:
                tag.decompose()
            elif kind == "title":
                tag.name = "h1"


# -- pages that are a redirect into the app ----------------------------------


def _routed_page(archive: Any, path: str, raw: bytes) -> Optional[str]:
    route = _ROUTE.search(raw)
    if route is None:
        return None
    app = beside(path, route[1].decode("utf-8", "replace"))
    root = dirname(app)
    kind, _, name = unquote(route[2].decode("utf-8", "replace")).partition("/")
    if kind == "collections" and route[3]:
        name = unquote(route[3].decode("utf-8", "replace")).partition("collection=")[2]
    if kind in {"books", "authors"} or (kind == "collections" and not name):
        return _library_page(archive, path, root)
    folder, build = _ROUTES.get(kind, ("", None))
    if build is None or not name or "/" in name or name.startswith("."):
        return None
    record = record_at(archive, join(root, folder, f"{name}.json"))
    return build(archive, path, root, record) if record else None


def _duration(record: Record) -> str:
    found = _DURATION.fullmatch(text_of(record, "duration"))
    if not found or not any(found.groups()):
        return ""
    hours, minutes, seconds = (int(part or 0) for part in found.groups())
    return clock(hours * 3600 + minutes * 60 + seconds)


def _channel(record: Record) -> str:
    author = record.get("author")
    return text_of(author, "channelTitle") if isinstance(author, dict) else ""


def _video_page(archive: Any, path: str, root: str, video: Record) -> str:
    folder = text_of(video, "subtitlePath")
    subtitles = [
        (code, join(root, folder, f"video.{code}.vtt"))
        for code in (text_of(row, "code") for row in rows_of(video, "subtitleList"))
        if code and folder
    ]
    chapters = [
        f"<li>{clock(int(row.get('startTime') or 0))} {escape(text_of(row, 'title'))}</li>"
        for row in rows_of(video, "chapterList")
    ]
    _, transcript, _ = _transcript(archive, subtitles)
    return document(
        text_of(video, "title") or "Video",
        facts(
            _channel(video), text_of(video, "publicationDate")[:10], _duration(video)
        ),
        as_html(text_of(video, "description")),
        f"<h2>Chapters</h2><ul>{''.join(chapters)}</ul>" if chapters else "",
        transcript
        or "<p>This is a video with no subtitles, so what is said cannot be read.</p>",
    )


def _videos(page: str, root: str, playlist: Record) -> List[str]:
    rows = []
    for video in rows_of(playlist, "videos")[:MOST_LISTED]:
        title, slug = text_of(video, "title"), text_of(video, "slug")
        if title and slug:
            length = _duration(video)
            rows.append(
                link_to(page, join(root, "index", slug), title)
                + (f" ({length})" if length else "")
            )
    return rows


def _count(record: Record, key: str, rows: Sequence[Any]) -> int:
    value = record.get(key)
    return value if isinstance(value, int) else len(rows)


def _playlist_page(archive: Any, path: str, root: str, playlist: Record) -> str:
    rows = _videos(path, root, playlist)
    return document(
        text_of(playlist, "title") or "Playlist",
        facts(_channel(playlist)),
        as_html(text_of(playlist, "description")),
        as_list(rows, _count(playlist, "videosCount", rows)),
    )


def _by(author: Any) -> str:
    """``Henry Sweet (1845–1912)`` from an author record."""
    if not isinstance(author, dict):
        return ""
    born, died = text_of(author, "birthYear"), text_of(author, "deathYear")
    years = f" ({born}–{died})" if born or died else ""
    return text_of(author, "displayName") + years


def _book_page(archive: Any, path: str, root: str, book: Record) -> str:
    files = {
        text_of(row, "format"): join(root, text_of(row, "path"))
        for row in rows_of(book, "formats")
        if row.get("available") and text_of(row, "path")
    }
    text = files.pop("html", "")
    also = ", ".join(
        f"{escape(kind.upper())} (<code>{escape(at)}</code>)"
        for kind, at in files.items()
    )
    return document(
        text_of(book, "title") or "Book",
        facts(_by(book.get("author"))),
        (
            f"<p>{link_to(path, text, 'Read the book')}: <code>{escape(text)}</code></p>"
            if text
            else ""
        ),
        f"<p>Other formats: {also}</p>" if also else "",
        as_html(text_of(book, "description")),
    )


def _books(archive: Any, page: str, root: str, rows: Iterable[Record]) -> List[str]:
    listed: List[str] = []
    for book in rows:
        title = text_of(book, "title")
        if not title or len(listed) == MOST_LISTED:
            continue
        # A row names the book by a slug; its page goes by the number that the
        # cover is filed under.
        number = _COVER.search(text_of(book, "coverPath"))
        at = join(root, "index", f"book_{number[1]}") if number else ""
        known = archive.has_entry_by_path(at)
        by = _by(book.get("author"))
        listed.append(
            (link_to(page, at, title) if known else escape(title))
            + (f", {escape(by)}" if by else "")
        )
    return listed


def _author_page(archive: Any, path: str, root: str, author: Record) -> str:
    rows = _books(archive, path, root, rows_of(author, "books"))
    return document(
        _by(author) or "Author",
        as_html(text_of(author, "bio")),
        as_list(rows, _count(author, "bookCount", rows)),
    )


def _collection_page(archive: Any, path: str, root: str, shelf: Record) -> str:
    rows = _books(archive, path, root, rows_of(shelf, "books"))
    return document(
        f"Collection {text_of(shelf, 'name')}",
        as_list(rows, _count(shelf, "bookCount", rows)),
    )


_Build = Callable[[Any, str, str, Record], str]
_ROUTES: Dict[str, Tuple[str, Optional[_Build]]] = {
    "watch": ("videos", _video_page),
    "playlist": ("playlists", _playlist_page),
    "book": ("books", _book_page),
    "author": ("authors", _author_page),
    "collections": ("collections", _collection_page),
}


# -- front pages --------------------------------------------------------------


def _talks_page(archive: Any, path: str) -> Optional[str]:
    """TED's front page: a language menu, and the talks in a script."""
    names = [f"data_{code}.js" for code in languages(archive)] + ["data.js"]
    scripts = (
        read_entry(archive, join(dirname(path), "assets", name)) for name in names
    )
    raw = next((script for script in scripts if script), b"[]")
    talks = json.loads(raw[raw.index(b"[") : raw.rindex(b"]") + 1])
    rows = [talk for talk in talks if isinstance(talk, dict) and text_of(talk, "slug")]
    if not rows:
        return None
    listed = [
        link_to(
            path, join(dirname(path), text_of(talk, "slug")), text_of(talk, "title")
        )
        + ", "
        + escape(" ".join(text_of(talk, "speaker").split()))
        for talk in rows[:MOST_LISTED]
    ]
    return document(
        "TED Talks", f"<p>Talks: {len(rows):,}</p>", as_list(listed, len(rows))
    )


def _channel_page(archive: Any, path: str, root: str) -> Optional[str]:
    """The front page of a YouTube archive."""
    channel = record_at(archive, join(root, "channel.json"))
    playlists = rows_of(
        record_at(archive, join(root, "home_playlists.json")), "playlists"
    )
    if not channel or not playlists:
        return None
    parts, room = [], MOST_LISTED
    for playlist in playlists:
        rows = _videos(path, root, playlist)[:room]
        room -= len(rows)
        if rows:
            parts.append(f"<h2>{escape(text_of(playlist, 'title'))}</h2>")
            total = _count(playlist, "videosCount", rows)
            parts.append(as_list(rows, total))
    about = text_of(channel, "channelDescription") or text_of(channel, "description")
    return document(text_of(channel, "title") or "Videos", as_html(about), *parts)


def _library_page(archive: Any, path: str, root: str) -> Optional[str]:
    """The front page of a Gutenberg archive."""
    popular = record_at(archive, join(root, "books-pages/popularity/0.json"))
    rows = _books(archive, path, root, rows_of(popular, "books"))
    if not rows:
        return None
    about = record_at(archive, join(root, "config.json"))
    total = _count(record_at(archive, join(root, "books.json")), "totalCount", rows)
    return document(
        text_of(about, "title") or "Books",
        as_html(text_of(about, "description")),
        f"<p>Books: {total:,}. The most popular:</p>",
        as_list(rows, total),
    )


# -- PDFs -------------------------------------------------------------------


def _pdf_page(archive: Any, path: str, raw: bytes, most: Optional[int]) -> str:
    """A PDF, with a heading for each page that has text."""
    title, about = _pdf_record(archive, path)
    try:
        found = read_pdf(raw, most)
        body = "".join(
            f'<h2 id="page-{number}">Page {number}</h2>{as_html(text)}'
            for number, text in found.pages
        )
        state = _pdf_state(found, most)
        if found.bad and not found.pages:
            raise ValueError("no page could be read")
    except PdfLocked:
        body, state = "", "This PDF needs a password, so its text cannot be read."
    except Exception as e:
        logger.warning("could not read %s: %s", path, e)
        body, state = "", "This PDF could not be read."
    return document(
        title,
        facts(text_of(about, "aut")),
        as_html(text_of(about, "dsc")),
        f"<p>{state}</p>",
        body,
    )


def _pdf_record(archive: Any, path: str) -> Tuple[str, Record]:
    """The title of a PDF, and what a library says about it."""
    about: Record = {}
    try:
        for row in _documents(archive, dirname(dirname(path))):
            if basename(path) in row["fp"]:
                about = row
    except Exception as e:
        logger.warning("could not read the list of documents: %s", e)
    title = text_of(about, "ti") or str(archive.get_entry_by_path(path).title)
    return basename(path) if title == path else title, about


def _pdf_state(found: PdfText, most: Optional[int]) -> str:
    size = f"{found.total} page{'' if found.total == 1 else 's'}"
    if not found.read and found.total:
        return f"PDF, {size}. Reading the first one took too long."
    if found.read < found.total and most is None:
        return f"PDF. Only the first {found.read} of {size} could be read in time."
    if found.read == found.total > 0 and not found.pages:
        return f"PDF, {size}. They are images, so there is no text to read."
    if found.bad:
        bad = ", ".join(map(str, found.bad[:MOST_LISTED]))
        return f"PDF, {size}. Pages that could not be read: {bad}."
    return f"PDF, {size}."


def _documents(archive: Any, root: str) -> List[Record]:
    """The records of a nautilus library."""
    raw = read_entry(archive, join(root, "database.js"))
    return _parse_documents(raw) if raw else []


# Every document of a library asks for its record.
@lru_cache(maxsize=4)
def _parse_documents(script: bytes) -> List[Record]:
    """The records in a nautilus script: a Python literal on each line."""
    found: List[Record] = []
    for line in script.decode("utf-8", errors="replace").splitlines():
        # As objects a line takes hundreds of times its size, so parse no whole
        # file and no line that is not a record.
        if not line.startswith("{") or len(line) > _MAX_SHELL_BYTES:
            continue
        try:
            row = ast.literal_eval(line.rstrip().rstrip(","))
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            continue
        if isinstance(row, dict) and row.get("ti") and isinstance(row.get("fp"), list):
            found.append(row)
            if len(found) == _MOST_DOCUMENTS:
                break
    return found


def _documents_page(archive: Any, path: str, raw: bytes) -> Optional[str]:
    """The front page of a nautilus library."""
    root = dirname(path)
    rows = [
        link_to(path, join(root, "files", str(row["fp"][0])), text_of(row, "ti"))
        + "".join(f", {escape(more)}" for more in [text_of(row, "aut")] if more)
        + "".join(f": {escape(more)}" for more in [text_of(row, "dsc")] if more)
        for row in _documents(archive, root)
        if row["fp"]
    ]
    if not rows:
        return None
    named = BeautifulSoup(raw, HTML_PARSER).title
    return document(
        named.get_text(strip=True) if named else "Documents",
        f"<p>Documents: {len(rows):,}</p>",
        as_list(rows[:MOST_LISTED], len(rows)),
    )
