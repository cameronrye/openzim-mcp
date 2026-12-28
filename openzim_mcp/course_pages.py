"""Fill in the pages of freeCodeCamp and PhET archives.

A freeCodeCamp page is a redirect into a web app. The lesson is a Markdown file
beside it, cut into named parts, and the order of the lessons is in one record
for the whole course. A PhET page is a program with nothing in it to read, and
what each simulation is about is in one catalogue.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from html import escape
from posixpath import basename, dirname, join, splitext
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple
from unicodedata import category
from urllib.parse import unquote

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

from openzim_mcp.app_records import (
    MOST_LISTED,
    Record,
    as_list,
    beside,
    document,
    facts,
    languages,
    link_to,
    read_entry,
    rows_of,
    text_of,
)
from openzim_mcp.content_processor import HTML_PARSER

_LESSONS = "content/curriculum"
_OUTLINE = f"{_LESSONS}/index.json"
_INTRO = "content/locales/intro.json"
_CATALOG = "catalog.js"

# ``URL='../../../index.html#<course>/<part>/<lesson>'``
_LESSON = re.compile(
    rb"""http-equiv="refresh"[^>]{0,40}URL='([^'#]{0,200})#([^'?/][^'?]{1,600})'"""
)
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---(?:\n|\Z)", re.DOTALL)
_PART = re.compile(r"#{1,3} --([a-z0-9-]+)--\s*")
_FENCE = re.compile(r"\s{0,3}(`{3,}|~{3,})")
_PART_NAMES = {
    "description": "",
    "hints": "Tests",
    "seed-contents": "Starting code",
    "solutions": "Solution",
    "text": "Question",
    "video-solution": "Right answer",
}
# Code that runs around the learner's own and is never shown.
_HARNESS = re.compile(r"(?:before|after)-(?:each|all|user-code)")

# Beyond this a course names no more lessons on its front page.
_MOST_NAMED = 1_000
_MOST_SIMULATIONS = 500
_NOT_READABLE = (
    "<p>This is a program. It can be opened in a browser or a ZIM reader, and "
    "what it shows cannot be read here.</p>"
)

# A part of a lesson: its name, and HTML.
_Part = Tuple[str, str]


def filled_in(archive: Any, path: str, raw: bytes) -> Optional[str]:
    """The page as a reader of the app would see it, or ``None``."""
    if b"index.html#" in raw:
        lesson = _lesson(archive, path, raw)
        if lesson is None:
            return None
        parts = "".join(
            f"<h2>{escape(name)}</h2>{body}" if name else body
            for name, body in lesson.parts
        )
        return document(lesson.title, facts(*lesson.place), parts, lesson.after)
    if b"phet-sim-level" in raw:
        return _simulation_page(archive, path, raw)
    if basename(path) == "index.html":
        if _CATALOG.encode() in raw:
            return _simulations_page(archive, path, raw)
        if b'type="module"' in raw:
            return _courses_page(archive, path, raw)
    return None


def passages(archive: Any, path: str, raw: bytes) -> Optional[List[Tuple[str, str]]]:
    """What a search should find a lesson or a simulation by, or ``None``.

    Passages of text, each with the name of the part it is in.
    """
    if b"index.html#" in raw:
        lesson = _lesson(archive, path, raw)
        if lesson is None:
            return None
        about = f"{lesson.title}\n{' · '.join(lesson.place)}"
        return [("", about)] + [
            (name, BeautifulSoup(body, HTML_PARSER).get_text())
            for name, body in lesson.parts
        ]
    if b"phet-sim-level" in raw:
        known = _simulation(archive, path)
        if known:
            kind = f"Interactive simulation: {text_of(known, 'title')}"
            told = (text_of(known, "description"), f"{kind}. {_subjects(known)}")
            return [("", " ".join(told).strip())]
    return None


def what_it_teaches(archive: Any) -> str:
    """What the archive holds that its index says nothing of.

    "courses", "simulations", or nothing. Its front page lists them.
    """
    if archive.has_entry_by_path(_OUTLINE):
        return "courses"
    if archive.has_entry_by_path(_CATALOG) and _simulations(archive, ""):
        return "simulations"
    return ""


# -- lessons ------------------------------------------------------------------


class _Lesson(NamedTuple):
    title: str
    # The course, the part of it, and which lesson of that part this is.
    place: Tuple[str, ...]
    parts: List[_Part]
    # A link to the next lesson.
    after: str


def _lesson(archive: Any, path: str, raw: bytes) -> Optional[_Lesson]:
    route = _LESSON.search(raw)
    if route is None:
        return None
    root = dirname(beside(path, route[1].decode("utf-8", "replace")))
    at = unquote(route[2].decode("utf-8", "replace"))
    text = read_entry(archive, join(root, _LESSONS, f"{at}.md"))
    if text is None or at.count("/") < 2:
        return None
    parts = _parts(text.decode("utf-8", "replace").replace("\r\n", "\n"))
    title = str(archive.get_entry_by_path(path).title)
    place, after = _place(archive, path, root, at)
    return _Lesson(title, place, parts, after)


@lru_cache(maxsize=1)
def _markdown() -> MarkdownIt:
    return MarkdownIt("commonmark").enable("table")


def _parts(text: str) -> List[_Part]:
    """The named parts of a lesson that a reader is shown."""
    found: List[Tuple[str, List[str]]] = [("description", [])]
    fence = ""
    for line in _FRONT_MATTER.sub("", text, count=1).split("\n"):
        mark = _FENCE.match(line)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and line.strip() == mark[1]:
            fence = ""
        part = None if fence else _PART.fullmatch(line)
        if part:
            found.append((part[1], []))
        else:
            found[-1][1].append(line)
    shown = []
    for name, lines in found:
        if _HARNESS.fullmatch(name):
            continue
        body = _as_html("\n".join(lines), code=name != "hints")
        if body:
            shown.append((_PART_NAMES.get(name, _plain(name)), body))
    return shown


def _as_html(text: str, code: bool = True) -> str:
    """Markdown as HTML, with its blocks of ``code`` or without them.

    The code of a test checks the learner's. What it checks is the text above it.
    """
    env: Dict[str, Any] = {}
    markdown = _markdown()
    tokens = markdown.parse(text, env)
    if not code:
        tokens = [token for token in tokens if token.type != "fence"]
    return str(markdown.renderer.render(tokens, markdown.options, env)).strip()


def _plain(name: str) -> str:
    """``js-algorithms`` as ``Js algorithms``."""
    words = name.replace("-", " ").strip()
    return words[:1].upper() + words[1:]


# Every lesson of a course asks for the same two.
@lru_cache(maxsize=8)
def _parse(raw: bytes) -> Record:
    """The object in a JSON file, or in a script that begins ``name = {...}``."""
    text = raw.decode("utf-8", errors="replace")
    try:
        found: Record = json.JSONDecoder().raw_decode(text, text.index("{"))[0]
    except (ValueError, RecursionError):
        return {}
    return found


def _record(archive: Any, root: str, name: str) -> Record:
    return _parse(read_entry(archive, join(root, name)) or b"")


def _of(record: Record, key: str) -> Record:
    """The object under ``key``, or an empty one."""
    value = record.get(key)
    return value if isinstance(value, dict) else {}


def _outline(archive: Any, root: str) -> Dict[str, List[Tuple[str, List[Record]]]]:
    """Each course, its parts in order, and the lessons of each."""
    record = _record(archive, root, _OUTLINE)
    outline = {}
    for course in record:
        parts = _of(record, course)
        lessons = [
            (part, [row for row in rows_of(parts, part) if text_of(row, "slug")])
            for part in parts
        ]
        outline[course] = [(part, rows) for part, rows in lessons if rows]
    return outline


def _place(archive: Any, path: str, root: str, at: str) -> Tuple[Tuple[str, ...], str]:
    """Where the lesson ``at`` is in its course, and a link to the next one."""
    course, part, slug = at.rsplit("/", 2)
    about = _of(_record(archive, root, _INTRO), course)
    part_title = text_of(_of(_of(about, "blocks"), part), "title")
    names = (text_of(about, "title") or _plain(course), part_title or _plain(part))
    parts = _outline(archive, root).get(course, [])
    order = [(name, row) for name, rows in parts for row in rows]
    here = [(name, text_of(row, "slug")) for name, row in order]
    if (part, slug) not in here:
        return names, ""
    number = here.index((part, slug))
    first = next(n for n, (name, _) in enumerate(here) if name == part)
    of = sum(name == part for name, _ in here)
    place = (*names, f"Lesson {number - first + 1} of {of}")
    if number + 1 == len(order):
        return place, ""
    name, row = order[number + 1]
    return place, f"<p>Next: {_lesson_link(path, root, course, name, row)}</p>"


def _lesson_link(page: str, root: str, course: str, part: str, row: Record) -> str:
    slug = text_of(row, "slug")
    at = join(root, "index", course, part, f"{slug}.html")
    return link_to(page, at, text_of(row, "title") or slug)


def _courses_page(archive: Any, path: str, raw: bytes) -> Optional[str]:
    """The front page: every course, its parts and their lessons."""
    root = dirname(path)
    outline = _outline(archive, root)
    total = sum(len(rows) for parts in outline.values() for _, rows in parts)
    if not total:
        return None
    intros = _record(archive, root, _INTRO)
    blocks: List[str] = []
    room = _MOST_NAMED
    for course, parts in outline.items():
        about = _of(intros, course)
        blocks.append(f"<h2>{escape(text_of(about, 'title') or _plain(course))}</h2>")
        blocks.append(_told(about))
        for part, rows in parts:
            told = _of(_of(about, "blocks"), part)
            title = text_of(told, "title") or _plain(part)
            blocks.append(f"<h3>{escape(title)}</h3>{_told(told)}")
            named = rows[:room]
            room -= len(named)
            # The first is enough to start from: each lesson links the next.
            links = [
                (
                    _lesson_link(path, root, course, part, row)
                    if number == 0 or total <= MOST_LISTED
                    else escape(text_of(row, "title"))
                )
                for number, row in enumerate(named)
            ]
            more = len(rows) - len(named)
            if more:
                links.append(f"and {more:,} more")
            blocks.append(f"<p>Lessons: {' · '.join(links)}</p>")
    return document(_archive_title(archive, raw), *blocks)


def _told(about: Record) -> str:
    """The introduction to a course. It is HTML, so only its text is taken."""
    lines = about.get("intro")
    if not isinstance(lines, list):
        return ""
    texts = [
        BeautifulSoup(line, HTML_PARSER).get_text()
        for line in lines
        if isinstance(line, str)
    ]
    return "".join(f"<p>{escape(text)}</p>" for text in texts if text.strip())


def _archive_title(archive: Any, raw: bytes) -> str:
    try:
        named = bytes(archive.get_metadata("Title")).decode("utf-8", "replace").strip()
    except Exception:
        named = ""
    return named or _page_title(raw) or "Courses"


def _page_title(raw: bytes) -> str:
    """The title of a page, without the marks that set its direction."""
    title = BeautifulSoup(raw, HTML_PARSER).title
    text = title.get_text() if title else ""
    return "".join(c for c in text if category(c) != "Cf").strip()


# -- simulations --------------------------------------------------------------


def _simulations(archive: Any, root: str) -> Dict[str, List[Record]]:
    """The simulations in each language."""
    by_language = _of(_record(archive, root, _CATALOG), "simsByLanguage")
    found = {
        language: [
            row
            for row in rows_of(by_language, language)
            if text_of(row, "id") and text_of(row, "title")
        ]
        for language in by_language
    }
    return {language: rows for language, rows in found.items() if rows}


def _simulation(archive: Any, path: str) -> Optional[Record]:
    """What the catalogue says about this page, or ``None`` when there is none."""
    known = _simulations(archive, dirname(path))
    name = splitext(basename(path))[0]
    rows: Iterator[Record] = (
        row
        for language, sims in known.items()
        for row in sims
        if name == f"{text_of(row, 'id')}_{language}"
    )
    return next(rows, {}) if known else None


def _subjects(simulation: Record) -> str:
    named = (text_of(row, "title") for row in rows_of(simulation, "categories"))
    return ", ".join(filter(None, named))


def _simulation_page(archive: Any, path: str, raw: bytes) -> Optional[str]:
    known = _simulation(archive, path)
    if known is None:
        return None
    about = text_of(known, "description")
    return document(
        text_of(known, "title") or _page_title(raw) or "Simulation",
        facts("Interactive simulation", _subjects(known)),
        f"<p>{escape(about)}</p>" if about else "",
        _NOT_READABLE,
    )


def _simulations_page(archive: Any, path: str, raw: bytes) -> Optional[str]:
    """The front page: every simulation in the archive's own language."""
    root = dirname(path)
    known = _simulations(archive, root)
    if not known:
        return None
    language = next((code for code in languages(archive) if code in known), "")
    language = language or next(iter(known))
    rows = []
    for row in known[language]:
        at = join(root, f"{text_of(row, 'id')}_{language}.html")
        subjects = escape(_subjects(row))
        title = text_of(row, "title")
        there = archive.has_entry_by_path(at)
        rows.append(
            (link_to(path, at, title) if there else escape(title))
            + (f", {subjects}" if subjects else "")
        )
    names = _of(_record(archive, root, _CATALOG), "languageMappings")
    others = [text_of(names, code) or code for code in known if code != language]
    return document(
        _page_title(raw) or "Simulations",
        f"<p>Simulations: {len(rows):,}</p>",
        f"<p>Also in {escape(', '.join(others))}.</p>" if others else "",
        as_list(rows[:_MOST_SIMULATIONS], len(rows)),
    )
