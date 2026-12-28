"""Fill in pages whose content is stored beside them.

TED, YouTube and Project Gutenberg archives are web apps. The page a search
finds holds a title and a script, or only a redirect into the app. What was
said is in a subtitle file, and the description of a video or the place of a
book is in a JSON record. ``full_page`` builds the page a reader of the app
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
from posixpath import basename, dirname, join, normpath, relpath
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup
from bs4.element import Tag

from openzim_mcp.content_processor import HTML_PARSER
from openzim_mcp.pdf_text import PdfLocked, PdfText
from openzim_mcp.pdf_text import read as read_pdf
from openzim_mcp.transcripts import as_text, clock, paragraphs

logger = logging.getLogger(__name__)

# The largest record worth parsing for one page. TED's list of all 7,474 talks
# is about 1 MB.
_MAX_RECORD_BYTES = 8_000_000
# What one page may have read in subtitles. An hour of speech is about 100 KB.
_MOST_SUBTITLES = 8_000_000
# Redirect pages are a few hundred bytes, plus a summary for a book.
_MAX_SHELL_BYTES = 65_536
_MOST_LISTED = 100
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

# Archives give three-letter language codes, subtitles two-letter ones. This is
# every language that has both: ISO 639-3, then ISO 639-1.
_TWO_LETTERS = {
    pair[:3]: pair[3:]
    for pair in (
        "aaraa abkab afraf akaak amham araar argan asmas avaav aveae "
        "aymay azeaz bakba bambm belbe benbn bisbi bodbo bosbs brebr "
        "bulbg catca cescs chach chece chucu chvcv corkw cosco crecr "
        "cymcy danda deude divdv dzodz ellel engen epoeo estet euseu "
        "eweee faofo fasfa fijfj finfi frafr fryfy fulff glagd glega "
        "glggl glvgv grngn gujgu hatht hauha hbssh hebhe herhz hinhi "
        "hmoho hrvhr hunhu hyehy iboig idoio iiiii ikuiu ileie inaia "
        "indid ipkik islis itait javjv jpnja kalkl kankn kasks katka "
        "kaukr kazkk khmkm kikki kinrw kirky komkv konkg korko kuakj "
        "kurku laolo latla lavlv limli linln litlt ltzlb lublu luglg "
        "mahmh malml marmr mkdmk mlgmg mltmt monmn mrimi msams myamy "
        "nauna navnv nblnr ndend ndong nepne nldnl nnonn nobnb norno "
        "nyany ocioc ojioj orior ormom ossos panpa plipi polpl porpt "
        "pusps quequ rohrm ronro runrn rusru sagsg sansa sinsi slksk "
        "slvsl smese smosm snasn sndsd somso sotst spaes sqisq srdsc "
        "srpsr sswss sunsu swasw swesv tahty tamta tattt telte tgktg "
        "tgltl thath tirti tonto tsntn tsots tuktk turtr twitw uigug "
        "ukruk urdur uzbuz venve vievi volvo wlnwa wolwo xhoxh yidyi "
        "yoryo zhaza zhozh zulzu"
    ).split()
}

Record = Dict[str, Any]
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
        known = (title, _str(about, "aut"), _str(about, "dsc"))
        pages = [(f"Page {number}", text) for number, text in read_pdf(raw).pages]
        return title, [("", " ".join(filter(None, known))), *pages]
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


# -- reading what is stored beside the page ---------------------------------


def _read(archive: Any, path: str, most: int = _MAX_RECORD_BYTES) -> Optional[bytes]:
    try:
        item = archive.get_entry_by_path(path).get_item()
    except (KeyError, RuntimeError):
        return None
    if item.size > most:
        return None
    return bytes(item.content)


def _record(archive: Any, path: str) -> Record:
    """The JSON object at ``path``, or an empty one."""
    raw = _read(archive, path)
    if raw is None:
        return {}
    try:
        found = json.loads(raw)
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _rows(record: Record, key: str) -> List[Record]:
    rows = record.get(key)
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _str(record: Record, key: str) -> str:
    value = record.get(key)
    return value.strip() if isinstance(value, str) else ""


# -- writing HTML -----------------------------------------------------------


def _document(title: str, *parts: str) -> str:
    return (
        f"<html><head><title>{escape(title)}</title></head><body>"
        f"<h1>{escape(title)}</h1>{''.join(parts)}</body></html>"
    )


def _text(text: str) -> str:
    """Plain text as paragraphs, keeping its line breaks."""
    blocks = [block.strip() for block in re.split(r"\n\s*\n", text)]
    return "".join(
        f"<p>{escape(block).replace(chr(10), '<br/>')}</p>" for block in blocks if block
    )


def _facts(*facts: str) -> str:
    known = " · ".join(escape(fact) for fact in facts if fact)
    return f"<p>{known}</p>" if known else ""


def _link(page: str, target: str, text: str) -> str:
    """A link from the entry ``page`` to the entry ``target``."""
    href = quote(relpath(target, dirname(page)))
    return f'<a href="{href}">{escape(text)}</a>'


def _listed(rows: Sequence[str], total: int) -> str:
    if not rows:
        return ""
    more = total - len(rows)
    rest = f"<p>Not listed here: {more:,} more.</p>" if more > 0 else ""
    return f"<ul>{''.join(f'<li>{row}</li>' for row in rows)}</ul>{rest}"


# -- subtitles --------------------------------------------------------------


def _languages(archive: Any) -> List[str]:
    """The archive's own languages, coded as subtitles are, then English."""
    try:
        raw = bytes(archive.get_metadata("Language")).decode("utf-8", "replace")
    except Exception:
        raw = ""
    codes = [code.strip() for code in raw.split(",")]
    return [_TWO_LETTERS.get(code, code) for code in codes] + ["en"]


def _by_preference(archive: Any, subtitles: Sequence[Subtitle]) -> List[Subtitle]:
    """The archive's own languages first, then English, then as listed."""
    wanted = _languages(archive)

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
        raw = _read(archive, path, most - size)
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
    players = soup.find_all(["video", "audio"], limit=_MOST_LISTED)
    videos_in = Counter(id(block) for player in players for block in player.parents)
    spoken, left = "", _MOST_SUBTITLES
    for player in players:
        subtitles = [
            (str(track.get("srclang") or "?"), _beside(path, str(track["src"])))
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


def _beside(path: str, src: str) -> str:
    return normpath(join(dirname(path), unquote(src)))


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
    app = _beside(path, route[1].decode("utf-8", "replace"))
    root = dirname(app)
    kind, _, name = unquote(route[2].decode("utf-8", "replace")).partition("/")
    if kind == "collections" and route[3]:
        name = unquote(route[3].decode("utf-8", "replace")).partition("collection=")[2]
    if kind in {"books", "authors"} or (kind == "collections" and not name):
        return _library_page(archive, path, root)
    folder, build = _ROUTES.get(kind, ("", None))
    if build is None or not name or "/" in name or name.startswith("."):
        return None
    record = _record(archive, join(root, folder, f"{name}.json"))
    return build(archive, path, root, record) if record else None


def _duration(record: Record) -> str:
    found = _DURATION.fullmatch(_str(record, "duration"))
    if not found or not any(found.groups()):
        return ""
    hours, minutes, seconds = (int(part or 0) for part in found.groups())
    return clock(hours * 3600 + minutes * 60 + seconds)


def _channel(record: Record) -> str:
    author = record.get("author")
    return _str(author, "channelTitle") if isinstance(author, dict) else ""


def _video_page(archive: Any, path: str, root: str, video: Record) -> str:
    folder = _str(video, "subtitlePath")
    subtitles = [
        (code, join(root, folder, f"video.{code}.vtt"))
        for code in (_str(row, "code") for row in _rows(video, "subtitleList"))
        if code and folder
    ]
    chapters = [
        f"<li>{clock(int(row.get('startTime') or 0))} {escape(_str(row, 'title'))}</li>"
        for row in _rows(video, "chapterList")
    ]
    _, transcript, _ = _transcript(archive, subtitles)
    return _document(
        _str(video, "title") or "Video",
        _facts(_channel(video), _str(video, "publicationDate")[:10], _duration(video)),
        _text(_str(video, "description")),
        f"<h2>Chapters</h2><ul>{''.join(chapters)}</ul>" if chapters else "",
        transcript
        or "<p>This is a video with no subtitles, so what is said cannot be read.</p>",
    )


def _videos(page: str, root: str, playlist: Record) -> List[str]:
    rows = []
    for video in _rows(playlist, "videos")[:_MOST_LISTED]:
        title, slug = _str(video, "title"), _str(video, "slug")
        if title and slug:
            length = _duration(video)
            rows.append(
                _link(page, join(root, "index", slug), title)
                + (f" ({length})" if length else "")
            )
    return rows


def _count(record: Record, key: str, rows: Sequence[Any]) -> int:
    value = record.get(key)
    return value if isinstance(value, int) else len(rows)


def _playlist_page(archive: Any, path: str, root: str, playlist: Record) -> str:
    rows = _videos(path, root, playlist)
    return _document(
        _str(playlist, "title") or "Playlist",
        _facts(_channel(playlist)),
        _text(_str(playlist, "description")),
        _listed(rows, _count(playlist, "videosCount", rows)),
    )


def _by(author: Any) -> str:
    """``Henry Sweet (1845–1912)`` from an author record."""
    if not isinstance(author, dict):
        return ""
    born, died = _str(author, "birthYear"), _str(author, "deathYear")
    years = f" ({born}–{died})" if born or died else ""
    return _str(author, "displayName") + years


def _book_page(archive: Any, path: str, root: str, book: Record) -> str:
    files = {
        _str(row, "format"): join(root, _str(row, "path"))
        for row in _rows(book, "formats")
        if row.get("available") and _str(row, "path")
    }
    text = files.pop("html", "")
    also = ", ".join(
        f"{escape(kind.upper())} (<code>{escape(at)}</code>)"
        for kind, at in files.items()
    )
    return _document(
        _str(book, "title") or "Book",
        _facts(_by(book.get("author"))),
        (
            f"<p>{_link(path, text, 'Read the book')}: <code>{escape(text)}</code></p>"
            if text
            else ""
        ),
        f"<p>Other formats: {also}</p>" if also else "",
        _text(_str(book, "description")),
    )


def _books(archive: Any, page: str, root: str, rows: Iterable[Record]) -> List[str]:
    listed: List[str] = []
    for book in rows:
        title = _str(book, "title")
        if not title or len(listed) == _MOST_LISTED:
            continue
        # A row names the book by a slug; its page goes by the number that the
        # cover is filed under.
        number = _COVER.search(_str(book, "coverPath"))
        at = join(root, "index", f"book_{number[1]}") if number else ""
        known = archive.has_entry_by_path(at)
        by = _by(book.get("author"))
        listed.append(
            (_link(page, at, title) if known else escape(title))
            + (f", {escape(by)}" if by else "")
        )
    return listed


def _author_page(archive: Any, path: str, root: str, author: Record) -> str:
    rows = _books(archive, path, root, _rows(author, "books"))
    return _document(
        _by(author) or "Author",
        _text(_str(author, "bio")),
        _listed(rows, _count(author, "bookCount", rows)),
    )


def _collection_page(archive: Any, path: str, root: str, shelf: Record) -> str:
    rows = _books(archive, path, root, _rows(shelf, "books"))
    return _document(
        f"Collection {_str(shelf, 'name')}",
        _listed(rows, _count(shelf, "bookCount", rows)),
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
    names = [f"data_{code}.js" for code in _languages(archive)] + ["data.js"]
    scripts = (_read(archive, join(dirname(path), "assets", name)) for name in names)
    raw = next((script for script in scripts if script), b"[]")
    talks = json.loads(raw[raw.index(b"[") : raw.rindex(b"]") + 1])
    rows = [talk for talk in talks if isinstance(talk, dict) and _str(talk, "slug")]
    if not rows:
        return None
    listed = [
        _link(path, join(dirname(path), _str(talk, "slug")), _str(talk, "title"))
        + ", "
        + escape(" ".join(_str(talk, "speaker").split()))
        for talk in rows[:_MOST_LISTED]
    ]
    return _document(
        "TED Talks", f"<p>Talks: {len(rows):,}</p>", _listed(listed, len(rows))
    )


def _channel_page(archive: Any, path: str, root: str) -> Optional[str]:
    """The front page of a YouTube archive."""
    channel = _record(archive, join(root, "channel.json"))
    playlists = _rows(_record(archive, join(root, "home_playlists.json")), "playlists")
    if not channel or not playlists:
        return None
    parts, room = [], _MOST_LISTED
    for playlist in playlists:
        rows = _videos(path, root, playlist)[:room]
        room -= len(rows)
        if rows:
            parts.append(f"<h2>{escape(_str(playlist, 'title'))}</h2>")
            total = _count(playlist, "videosCount", rows)
            parts.append(_listed(rows, total))
    about = _str(channel, "channelDescription") or _str(channel, "description")
    return _document(_str(channel, "title") or "Videos", _text(about), *parts)


def _library_page(archive: Any, path: str, root: str) -> Optional[str]:
    """The front page of a Gutenberg archive."""
    popular = _record(archive, join(root, "books-pages/popularity/0.json"))
    rows = _books(archive, path, root, _rows(popular, "books"))
    if not rows:
        return None
    about = _record(archive, join(root, "config.json"))
    total = _count(_record(archive, join(root, "books.json")), "totalCount", rows)
    return _document(
        _str(about, "title") or "Books",
        _text(_str(about, "description")),
        f"<p>Books: {total:,}. The most popular:</p>",
        _listed(rows, total),
    )


# -- PDFs -------------------------------------------------------------------


def _pdf_page(archive: Any, path: str, raw: bytes, most: Optional[int]) -> str:
    """A PDF, with a heading for each page that has text."""
    title, about = _pdf_record(archive, path)
    try:
        found = read_pdf(raw, most)
        body = "".join(
            f'<h2 id="page-{number}">Page {number}</h2>{_text(text)}'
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
    return _document(
        title,
        _facts(_str(about, "aut")),
        _text(_str(about, "dsc")),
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
    title = _str(about, "ti") or str(archive.get_entry_by_path(path).title)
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
        bad = ", ".join(map(str, found.bad[:_MOST_LISTED]))
        return f"PDF, {size}. Pages that could not be read: {bad}."
    return f"PDF, {size}."


def _documents(archive: Any, root: str) -> List[Record]:
    """The records of a nautilus library."""
    raw = _read(archive, join(root, "database.js"))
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
        _link(path, join(root, "files", str(row["fp"][0])), _str(row, "ti"))
        + "".join(f", {escape(more)}" for more in [_str(row, "aut")] if more)
        + "".join(f": {escape(more)}" for more in [_str(row, "dsc")] if more)
        for row in _documents(archive, root)
        if row["fp"]
    ]
    if not rows:
        return None
    named = BeautifulSoup(raw, HTML_PARSER).title
    return _document(
        named.get_text(strip=True) if named else "Documents",
        f"<p>Documents: {len(rows):,}</p>",
        _listed(rows[:_MOST_LISTED], len(rows)),
    )
