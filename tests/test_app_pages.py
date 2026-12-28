"""Talks, videos and books are read in full, not as the shell they ship in.

TED, YouTube and Project Gutenberg archives are small web apps. A page in one
holds a title and a script; what was said, what the video is about or where the
book is sits in a file beside it. Read on its own, a talk was its title in
forty languages, a video page and both kinds of front page were empty, and a
book was a blurb that never said where the text was.

The archives built here copy the layout of real ones: ted2zim 3.3.0,
youtube2zim 3.5.0 and the 2026-11 Gutenberg set.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest
from libzim.writer import Creator, Hint, Item, StringProvider

from openzim_mcp import app_pages, transcripts
from openzim_mcp.app_pages import full_page
from openzim_mcp.simple_tools import SimpleToolsHandler
from openzim_mcp.zim_operations import ZimOperations
from tests.conftest_v2_fixtures import make_zim_ops

_SAID = """WEBVTT

NOTE made by hand

1
00:00:04.961 --> 00:00:07.958 align:start position:0%
Our world has many <i>superheroes</i>.

2
00:00:07.958 --> 00:00:13.516
But they have the worst superpower:
invisibility &amp; silence.

3
00:01:10.000 --> 00:01:12.000
I painted my first cart in 2007.
"""
_SAID_NL = "WEBVTT\n\n00:00:04.961 --> 00:00:07.958\nOnze wereld kent helden.\n"

_TALK = """<html><head><title>Trash cart superheroes</title></head><body>
<div id="content"><p id="speaker">Mundano</p>
<p class="title lang-default">Trash cart superheroes</p>
<p class="title lang-en">Trash cart superheroes</p>
<p class="title lang-nl">Pimp mijn vuilniskar</p>
<p class="description lang-default">Mundano paints carts.</p>
<p class="description lang-en">Mundano paints carts.</p>
<p class="description lang-nl">Mundano schildert karren.</p>
<video id="ted-video" poster="videos/2157/thumbnail.webp">
<source src="videos/2157/video.webm" type="video/webm" />
<track kind="chapters" src="videos/2157/chapters.vtt" srclang="en" />
<track kind="subtitles" src="videos/2157/subs/subs_nl.vtt" srclang="nl" label="NL" />
<track kind="subtitles" src="videos/2157/subs/subs_en.vtt" srclang="en" label="EN" />
</video><p id="speaker_desc">He lives in Brazil.</p></div></body></html>"""

_TED_INDEX = """<html><head><title>TED</title></head><body>
<select><option>English</option><option>Nederlands</option></select>
<span id="pagination-text">Page</span>
<script src="assets/db.js"></script><script src="assets/app.js"></script>
</body></html>"""


def _shell(title: str, route: str, body: str = "") -> str:
    return (
        f'<html><head><title>{title}</title><meta http-equiv="refresh" '
        f"content=\"0;URL='../index.html#/{route}'\" /></head><body>{body}</body></html>"
    )


_APP = """<!doctype html><html lang="en"><head><title>App</title>
<script type="module" crossorigin src="./assets/index-x.js"></script></head>
<body><div id="app"></div></body></html>"""

_VIDEO = {
    "id": "o91N",
    "title": "Baking change",
    "description": "Jasmine bakes <cookies>.\n\nFilmed in Pittsburgh.",
    "author": {"channelTitle": "Project FUEL"},
    "publicationDate": "2021-01-02T12:30:12Z",
    "videoPath": "videos/o91N/video.webm",
    "subtitlePath": "videos/o91N",
    "subtitleList": [
        {"code": "en", "name": "English - English"},
        {"code": "nl", "name": "Dutch - nl"},
        {"name": "No code"},
    ],
    "chapterList": [
        {"startTime": 0, "endTime": 30, "title": "Intro"},
        {"startTime": 3700, "endTime": 3800, "title": "Art"},
    ],
    "duration": "PT1H2M5S",
}
_BOOK_TEXT = "Icelandic Primer: Notes.5424"
_BOOK = {
    "id": "icelandic-primer",
    "title": "Icelandic Primer",
    "author": {"displayName": "Henry Sweet", "birthYear": "1845", "deathYear": "1912"},
    "languages": ["en"],
    "coverPath": "covers/5424_cover_image.webp",
    "description": '"Icelandic Primer" is an introduction.  It covers grammar.',
    "formats": [
        {"format": "epub", "path": _BOOK_TEXT + ".epub", "available": True},
        {"format": "html", "path": _BOOK_TEXT, "available": True},
        {"format": "pdf", "path": "", "available": False},
    ],
}


class _Entry(Item):  # type: ignore[misc]
    def __init__(self, path: str, title: str, content: str, mime: str) -> None:
        super().__init__()
        self._of = (path, title, content, mime)

    def get_path(self) -> str:
        return self._of[0]

    def get_title(self) -> str:
        return self._of[1]

    def get_mimetype(self) -> str:
        return self._of[3]

    def get_contentprovider(self) -> StringProvider:
        return StringProvider(self._of[2])

    def get_hints(self) -> Dict[Hint, int]:
        return {Hint.FRONT_ARTICLE: self._of[3] == "text/html"}


def _build(out: Path, main: str, *entries: Tuple[str, str, Any]) -> Path:
    kinds = {".json": "application/json", ".vtt": "text/vtt", ".js": "text/javascript"}
    with Creator(out).config_indexing(True, "eng") as creator:
        for path, title, content in entries:
            text = content if isinstance(content, str) else json.dumps(content)
            mime = kinds.get(Path(path).suffix, "text/html")
            creator.add_item(_Entry(path, title, text, mime))
        creator.set_mainpath(main)
        creator.add_metadata("Language", "eng")
    return out


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("app-pages")
    talks = [{"slug": "trash-cart", "title": "Trash cart", "speaker": "Mundano"}]
    _build(
        out / "ted.zim",
        "index",
        ("index", "TED Talks", _TED_INDEX),
        ("assets/data_en.js", "", f"window.json_data = {json.dumps(talks)};"),
        ("trash-cart", "Trash cart superheroes", _TALK),
        ("videos/2157/chapters.vtt", "", "WEBVTT\n\n00:00.000 --> 00:09.000\nStart\n"),
        ("videos/2157/subs/subs_en.vtt", "", _SAID),
        ("videos/2157/subs/subs_nl.vtt", "", _SAID_NL),
    )
    preview = {"slug": "baking-o91N", "id": "o91N", "title": "Baking change"}
    playlist = {
        "slug": "season-4",
        "title": "Season 4",
        "description": "The fourth.",
        "author": {"channelTitle": "Project FUEL"},
        "videos": [{**preview, "duration": "PT30S"}],
        "videosCount": 1,
    }
    channel = {"title": "Project Fuel", "channelDescription": "Lessons for life."}
    _build(
        out / "youtube.zim",
        "index.html",
        ("index.html", "Project Fuel", _APP),
        ("channel.json", "", channel),
        ("home_playlists.json", "", {"playlists": [playlist]}),
        ("playlists/season-4.json", "", playlist),
        ("videos/baking-o91N.json", "", _VIDEO),
        ("videos/silent-x.json", "", {"id": "x", "title": "Silent"}),
        ("videos/broken-x.json", "", '{"id": "x", '),
        ("videos/list-x.json", "", [1, 2]),
        ("videos/o91N/video.en.vtt", "", _SAID),
        ("videos/o91N/video.nl.vtt", "", _SAID_NL),
        ("index/baking-o91N", "Baking change", _shell("B", "watch/baking-o91N?list=s")),
        ("index/season-4", "Season 4", _shell("Season 4", "playlist/season-4")),
        ("index/silent-x", "Silent", _shell("Silent", "watch/silent-x")),
        ("index/broken-x", "Broken", _shell("Broken", "watch/broken-x", "As it was")),
        ("index/list-x", "List", _shell("List", "watch/list-x", "As it was")),
        ("index/gone-x", "Gone", _shell("Gone", "watch/gone-x", "As it was")),
    )
    row = {k: _BOOK[k] for k in ("id", "title", "author", "coverPath")}
    author = {**_BOOK["author"], "bio": "A philologist.", "books": [row]}  # type: ignore[dict-item]
    _build(
        out / "gutenberg.zim",
        "index.html",
        ("index.html", "Library", _APP),
        ("config.json", "", {"title": "Gutenberg", "description": "Old books"}),
        ("books.json", "", {"totalCount": 250, "bookCountByLanguage": {"en": 250}}),
        ("books-pages/popularity/0.json", "", {"books": [row]}),
        ("books/5424.json", "", _BOOK),
        ("authors/henry-sweet.json", "", author),
        ("collections/P.json", "", {"name": "P", "bookCount": 1, "books": [row]}),
        ("index/book_5424", "Icelandic Primer", _shell("I", "book/5424", "A blurb.")),
        ("index/author_henry-sweet", "Henry Sweet", _shell("H", "author/henry-sweet")),
        ("index/collection_P", "P", _shell("P", "collections?collection=P")),
        ("index/books_list", "All books", _shell("All", "books", "Browse all.")),
        (_BOOK_TEXT, "Icelandic Primer", "<html><body><p>Chapter 1.</p></body></html>"),
    )
    return out


@pytest.fixture(scope="module")
def ops(folder: Path) -> ZimOperations:
    return make_zim_ops(str(folder))


def _read(ops: ZimOperations, folder: Path, zim: str, path: str) -> str:
    page = ops.get_zim_entry_data(str(folder / f"{zim}.zim"), path)
    return str(page["content"])


class TestATalk:
    def test_it_holds_what_was_said_with_the_time(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "ted", "trash-cart")
        assert "## Transcript" in text
        assert (
            "**0:04** Our world has many superheroes. But they have the worst "
            "superpower: invisibility & silence." in text
        )
        assert "**1:10** I painted my first cart in 2007." in text

    def test_it_is_in_one_language_and_names_the_others(
        self, ops: Any, folder: Path
    ) -> None:
        text = _read(ops, folder, "ted", "trash-cart")
        assert text.count("Mundano paints carts.") == 1
        assert text.count("# Trash cart superheroes") == 1
        assert text.count("Trash cart superheroes") == 1
        assert "vuilniskar" not in text and "schildert" not in text
        assert "Onze wereld" not in text
        assert "Also in nl (`videos/2157/subs/subs_nl.vtt`)." in text

    def test_many_languages_are_named_and_one_path_given(self) -> None:
        """Forty paths would be longer than a short talk."""
        tracks = "".join(
            f'<track kind="captions" src="s/{code}.vtt" srclang="{code}">'
            for code in ("pt-br", "ar", "nl", "en")
        )
        raw = f"<html><body><video>{tracks}</video></body></html>".encode()
        archive = _Files({f"s/{code}.vtt": _SAID for code in ("ar", "nl", "en")})
        page = full_page(archive, "talk", "text/html", raw).decode()
        assert "Also in pt-br (<code>s/pt-br.vtt</code>), ar, nl." in page

    def test_the_archives_own_language_comes_before_english(self) -> None:
        raw = _TALK.replace('src="videos/2157/subs/subs_', 'src="s/').encode()
        files = {"s/nl.vtt": _SAID_NL, "s/en.vtt": _SAID}
        page = full_page(_Files(files, "nld"), "talk", "text/html", raw).decode()
        assert "Onze wereld" in page and "Our world" not in page
        assert "vuilniskar" in page and "Trash cart superheroes</p>" not in page

    def test_a_language_the_title_lacks_leaves_the_default_title(self) -> None:
        raw = b'<p class="title lang-default">T</p><p class="title lang-en">T</p>'
        raw += b'<div><video><track src="fr.vtt" srclang="fr"></video></div>'
        page = full_page(_Files({"fr.vtt": _SAID_NL}), "t", "text/html", raw)
        assert page.count(b"T</h1>") == 1

    @pytest.mark.parametrize(
        ("language", "code", "looks_like"),
        [
            *(("est", "et", "es"), ("slk", "sk", "sl"), ("ces", "cs", "ce")),
            *(("cat", "ca", "en"), ("fil", "fil", "fi"), ("nob", "nb", "no")),
        ],
    )
    def test_its_language_is_not_guessed_from_two_letters(
        self, language: str, code: str, looks_like: str
    ) -> None:
        """Estonian is ``est`` and ``et``, and ``es`` is Spanish."""
        raw = "".join(
            f'<video><track src="{c}.vtt" srclang="{c}">' for c in (looks_like, code)
        )
        archive = _Files(
            {f"{looks_like}.vtt": _SAID, f"{code}.vtt": _SAID_NL}, language
        )
        page = full_page(
            archive, "t", "text/html", raw.replace("><video", ">").encode()
        )
        assert b"Onze" in page and b"Our world" not in page

    def test_the_next_language_stands_in_for_an_empty_file(self) -> None:
        raw = _TALK.replace('src="videos/2157/subs/subs_', 'src="s/').encode()
        files = {"s/en.vtt": "WEBVTT\n", "s/nl.vtt": _SAID_NL}
        assert b"Onze wereld" in full_page(_Files(files), "talk", "text/html", raw)

    def test_the_transcript_comes_last(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "ted", "trash-cart")
        assert text.index("He lives in Brazil.") < text.index("## Transcript")

    def test_the_transcript_is_a_section(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "ted.zim")
        toc = json.dumps(ops.get_table_of_contents_data(zim, "trash-cart"))
        assert "Transcript" in toc

    def test_a_subtitle_file_reads_as_text(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "ted", "videos/2157/subs/subs_nl.vtt")
        assert text.strip() == "0:04 Onze wereld kent helden."

    def test_the_front_page_lists_the_talks(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "ted", "index")
        assert "[Trash cart](trash-cart" in text and "Mundano" in text
        assert "Nederlands" not in text


class TestAVideo:
    def test_it_holds_the_description_chapters_and_words(
        self, ops: Any, folder: Path
    ) -> None:
        text = _read(ops, folder, "youtube", "index/baking-o91N")
        assert "Project FUEL · 2021-01-02 · 1:02:05" in text
        assert "Jasmine bakes <cookies>." in text and "Filmed in Pittsburgh." in text
        assert "0:00 Intro" in text and "1:01:40 Art" in text
        assert "## Transcript" in text and "I painted my first cart" in text
        assert "nl (`videos/o91N/video.nl.vtt`)" in text

    def test_one_without_subtitles_says_so(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "youtube", "index/silent-x")
        assert "Silent" in text
        assert "no subtitles" in text
        assert "## Transcript" not in text

    def test_a_playlist_lists_its_videos(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "youtube", "index/season-4")
        assert "The fourth." in text
        assert "[Baking change](baking-o91N" in text and "0:30" in text

    def test_the_front_page_lists_playlists_and_videos(
        self, ops: Any, folder: Path
    ) -> None:
        text = _read(ops, folder, "youtube", "index.html")
        assert "Lessons for life." in text
        assert "Season 4" in text
        assert "[Baking change](index/baking-o91N" in text

    @pytest.mark.parametrize("path", ["broken-x", "list-x", "gone-x"])
    def test_a_record_that_cannot_be_read_leaves_the_page(
        self, ops: Any, folder: Path, path: str
    ) -> None:
        assert "As it was" in _read(ops, folder, "youtube", f"index/{path}")


class TestABook:
    def test_it_says_where_the_text_is(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "gutenberg", "index/book_5424")
        assert "Henry Sweet (1845–1912)" in text
        assert "It covers grammar." in text
        assert f"`{_BOOK_TEXT}`" in text
        assert ".epub" in text

    def test_the_path_it_gives_opens_the_book(self, ops: Any, folder: Path) -> None:
        assert "Chapter 1." in _read(ops, folder, "gutenberg", _BOOK_TEXT)
        links = ops.extract_article_links_data(
            str(folder / "gutenberg.zim"), "index/book_5424"
        )
        assert _BOOK_TEXT in json.dumps(links)

    @pytest.mark.parametrize("path", ["index/author_henry-sweet", "index/collection_P"])
    def test_an_author_and_a_shelf_list_books(
        self, ops: Any, folder: Path, path: str
    ) -> None:
        text = _read(ops, folder, "gutenberg", path)
        assert "[Icelandic Primer](book_5424" in text

    @pytest.mark.parametrize("path", ["index.html", "index/books_list"])
    def test_the_front_page_lists_popular_books(
        self, ops: Any, folder: Path, path: str
    ) -> None:
        text = _read(ops, folder, "gutenberg", path)
        assert "Icelandic Primer" in text and "Henry Sweet" in text
        assert "Books: 250." in text


class TestEveryWayToRead:
    """The page is filled in wherever it is read, not in one tool."""

    def test_the_main_page(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "gutenberg.zim")
        assert "Icelandic Primer" in json.dumps(ops.get_main_page_data(zim))

    def test_a_summary(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "youtube.zim")
        summary = ops.get_entry_summary_data(zim, "index/baking-o91N", max_words=60)
        assert "Jasmine bakes" in summary["summary"]

    def test_a_search_snippet(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "ted.zim")
        page = ops.search_zim_file_data(zim, "schildert karren", limit=3)
        assert page["results"][0]["path"] == "trash-cart"
        assert "Mundano paints carts" in page["results"][0]["snippet"]
        assert "schildert" not in page["results"][0]["snippet"]

    def test_a_browse_preview(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "youtube.zim")
        page = ops.browse_namespace_data(zim, "C", limit=50)
        rows = json.dumps(page, ensure_ascii=False)
        assert "Project FUEL · 2021-01-02" in rows

    def test_a_question_in_simple_mode(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "ted.zim")
        text = SimpleToolsHandler(ops).handle_zim_query(
            "get article Trash cart superheroes", zim, {}
        )
        assert "I painted my first cart" in text


class _Files:
    """An archive of these files, for shapes the real ones above do not have."""

    def __init__(self, files: Dict[str, str], language: str = "eng") -> None:
        self._files = {path: text.encode() for path, text in files.items()}
        self._language = language.encode()

    def get_entry_by_path(self, path: str) -> Any:
        content = self._files[path]
        item = SimpleNamespace(size=len(content), content=content)
        return SimpleNamespace(get_item=lambda: item)

    def has_entry_by_path(self, path: str) -> bool:
        return path in self._files

    def get_metadata(self, _name: str) -> bytes:
        return self._language


def _page(title: str, *parts: str) -> str:
    return (
        f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
        f"{''.join(parts)}</body></html>"
    )


_NO_WORDS = "<p>This is a video with no subtitles, so what is said cannot be read.</p>"
_JUNK = [None, 7, "text", {}, {"title": "No address"}, {"slug": "no-title"}]

# Path, how that page is written, the records beside it, and the whole result.
_WHOLE_PAGES = {
    "a video with everything": (
        "index/v",
        _shell("v", "watch/v?list=x"),
        {"videos/v.json": _VIDEO, "videos/o91N/video.en.vtt": _SAID_NL},
        _page(
            "Baking change",
            "<p>Project FUEL · 2021-01-02 · 1:02:05</p>",
            "<p>Jasmine bakes &lt;cookies&gt;.</p><p>Filmed in Pittsburgh.</p>",
            "<h2>Chapters</h2><ul><li>0:00 Intro</li><li>1:01:40 Art</li></ul>",
            "<h2>Transcript</h2><p><b>0:04</b> Onze wereld kent helden.</p>",
            "<p>Also in nl (<code>videos/o91N/video.nl.vtt</code>).</p>",
        ),
    ),
    "a video with next to nothing": (
        "index/v",
        _shell("v", "watch/v"),
        {
            "videos/v.json": {
                "duration": "PT",
                "author": "?",
                "subtitlePath": "s",
                "subtitleList": [{"name": "no code"}],
                "chapterList": [{"title": "Start"}],
            }
        },
        _page("Video", "<h2>Chapters</h2><ul><li>0:00 Start</li></ul>", _NO_WORDS),
    ),
    "a video whose subtitles have no folder": (
        "index/v",
        _shell("v", "watch/v"),
        {
            "videos/v.json": {"title": "T", "subtitleList": [{"code": "en"}]},
            "video.en.vtt": _SAID,
        },
        _page("T", _NO_WORDS),
    ),
    "a playlist with junk in it": (
        "index/p",
        _shell("p", "playlist/p"),
        {
            "playlists/p.json": {
                "title": "Mine",
                "videos": [*_JUNK, {"slug": "v", "title": "V"}],
            }
        },
        _page("Mine", '<ul><li><a href="v">V</a></li></ul>'),
    ),
    "a book with one line and one format": (
        "index/book_1",
        _shell("b", "book/1"),
        {
            "books/1.json": {
                "description": "One\nTwo",
                "author": {"displayName": "Ann", "deathYear": "1900"},
                "formats": [
                    {"format": "html", "path": "Text.1", "available": True},
                    {"format": "epub", "path": "Text.1.epub", "available": False},
                    {"format": "pdf", "path": "", "available": True},
                ],
            }
        },
        _page(
            "Book",
            "<p>Ann (–1900)</p>",
            '<p><a href="../Text.1">Read the book</a>: <code>Text.1</code></p>',
            "<p>One<br/>Two</p>",
        ),
    ),
    "a book that is not in the archive": (
        "index/book_1",
        _shell("b", "book/1"),
        {"books/1.json": {"title": "Lost", "author": {"displayName": "Ann"}}},
        _page("Lost", "<p>Ann</p>"),
    ),
    "an author with an unknown book": (
        "index/author_a",
        _shell("a", "author/a"),
        {
            "authors/a.json": {
                "birthYear": "1800",
                "displayName": "Ann",
                "bookCount": 3,
                "books": [
                    *_JUNK[:4],
                    {"title": "A", "coverPath": "covers/1_cover.webp"},
                    {"title": "B", "coverPath": "covers/2_cover.webp"},
                    {"title": "C"},
                ],
            },
            "index/book_2": "x",
            "index": "x",
        },
        _page(
            "Ann (1800–)",
            '<ul><li>A</li><li><a href="book_2">B</a></li><li>C</li></ul>',
        ),
    ),
    "an author nobody named": (
        "index/author_a",
        _shell("a", "author/a"),
        {"authors/a.json": {"bookCount": 0}},
        _page("Author"),
    ),
    "a shelf": (
        "index/collection_P",
        _shell("P", "collections?collection=P"),
        {
            "collections/P.json": {
                "name": "P",
                "bookCount": 2,
                "books": [{"title": "A"}],
            }
        },
        _page(
            "Collection P",
            "<ul><li>A</li></ul><p>Not listed here: 1 more.</p>",
        ),
    ),
    "the list of shelves": (
        "index/collections_list",
        _shell("C", "collections"),
        {"books-pages/popularity/0.json": {"books": [{"title": "A"}]}},
        _page("Books", "<p>Books: 1. The most popular:</p>", "<ul><li>A</li></ul>"),
    ),
    "the front page of a library in a folder": (
        "lib/index.html",
        _APP,
        {
            "lib/config.json": {"title": "Library", "description": "Old."},
            "lib/books-pages/popularity/0.json": {
                "books": [{"title": "A", "coverPath": "covers/1_cover.webp"}]
            },
            "lib/index/book_1": "x",
        },
        _page(
            "Library",
            "<p>Old.</p><p>Books: 1. The most popular:</p>",
            '<ul><li><a href="index/book_1">A</a></li></ul>',
        ),
    ),
    "the front page of a channel": (
        "index.html",
        _APP,
        {
            "channel.json": {"title": "Mine", "description": "Short."},
            "home_playlists.json": {
                "playlists": [
                    {"title": "Empty", "videos": []},
                    {"title": "One", "videos": [{"slug": "v", "title": "V"}]},
                ]
            },
        },
        _page(
            "Mine",
            "<p>Short.</p><h2>One</h2>",
            '<ul><li><a href="index/v">V</a></li></ul>',
        ),
    ),
    "the front page of the talks": (
        "index",
        _TED_INDEX,
        {
            "assets/data.js": "window.json_data = "
            + json.dumps(
                [*_JUNK[:4], {"slug": "t", "title": "T", "speaker": "Lily  Yeh"}]
            )
        },
        _page(
            "TED Talks", '<p>Talks: 1</p><ul><li><a href="t">T</a>, Lily Yeh</li></ul>'
        ),
    ),
}


@pytest.mark.parametrize("name", _WHOLE_PAGES)
def test_the_whole_page(name: str, caplog: pytest.LogCaptureFixture) -> None:
    path, written, records, expected = _WHOLE_PAGES[name]
    files = {
        at: content if isinstance(content, str) else json.dumps(content)
        for at, content in records.items()
    }
    page = full_page(_Files(files), path, "text/html", written.encode())
    assert page.decode() == expected
    assert not caplog.records


@pytest.mark.parametrize(
    ("path", "written", "records"),
    [
        ("index/x", _shell("x", "watch/x"), {}),
        ("index/x", _shell("x", "watch/x"), {"videos/x.json": [1]}),
        ("index/x", _shell("x", "settings/x"), {"x.json": {"title": "T"}}),
        ("index/x", _shell("x", "watch"), {"videos/.json": {"title": "T"}}),
        (
            "index/x",
            _shell("x", "watch"),
            {"books-pages/popularity/0.json": {"books": [{"title": "A"}]}},
        ),
        ("index/x", _shell("x", "watch/.x"), {"videos/.x.json": {"title": "T"}}),
        ("index/x", _shell("x", "watch/a/b"), {"videos/a/b.json": {"title": "T"}}),
        # Long pages that happen to mention a route are articles.
        (
            "index/x",
            _shell("x", "watch/x", "word " * 14_000),
            {"videos/x.json": {"title": "T"}},
        ),
        ("a", "<html><body><a href='#/watch/x'>x</a></body></html>", {}),
        ("index.html", _APP, {}),
        ("index.html", _APP, {"channel.json": {"title": "T"}}),
        ("index.html", _APP, {"home_playlists.json": {"playlists": [{"title": "T"}]}}),
        ("about.html", _APP, {"books-pages/popularity/0.json": {"books": [_BOOK]}}),
        ("index", _TED_INDEX, {}),
        (
            "index",
            _TED_INDEX.replace("db.js", "x.js"),
            {"assets/data.js": '[{"slug":"t"}]'},
        ),
        (
            "index",
            _TED_INDEX.replace("app.js", "x.js"),
            {"assets/data.js": '[{"slug":"t"}]'},
        ),
        ("t", _TALK, {}),
    ],
    # Not the page itself, which is longer than Windows allows a name to be.
    ids=lambda value: value if isinstance(value, str) and len(value) < 20 else "",
)
def test_a_page_that_cannot_be_filled_in_stays_as_it_was(
    path: str, written: str, records: Dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    raw = written.encode()
    files = {
        at: content if isinstance(content, str) else json.dumps(content)
        for at, content in records.items()
    }
    assert full_page(_Files(files), path, "text/html", raw) is raw
    assert not caplog.records


def test_the_transcript_joins_the_main_part_of_a_page() -> None:
    """A page's menus and footer are dropped, so it must not land there."""
    raw = (
        "<html><body><main><div><video>"
        '<track src="en.vtt"></video></div><p>About.</p></main>'
        "<footer>Contact</footer></body></html>"
    )
    page = full_page(_Files({"en.vtt": _SAID_NL}), "a", "text/html", raw.encode())
    assert page.decode().index("Onze") < page.decode().index("</main>")


def test_each_video_on_a_page_has_its_own_transcript() -> None:
    """As on a Wikipedia page, where the clips have nothing to do with another."""

    def clip(name: str) -> str:
        tracks = "".join(
            f'<track src="{name}.{code}.vtt" srclang="{code}">' for code in ("en", "nl")
        )
        return f"<figure><video>{tracks}</video></figure><p>After {name}.</p>"

    raw = f"<html><body>{clip('a')}{clip('b')}<video></video></body></html>"
    files = {f"{n}.en.vtt": f"WEBVTT\n\n00:01.000 --> \nIn {n}.\n" for n in "ab"}
    page = full_page(_Files(files), "x", "text/html", raw.encode()).decode()
    assert page.count("<h2>Transcript</h2>") == 2
    places = ["In a.", "e>a.nl.vtt", "After a.", "In b.", "e>b.nl.vtt", "After b."]
    assert sorted(places, key=page.index) == places


def test_clips_in_one_block_are_each_followed_by_their_words() -> None:
    """One has no subtitles, one a missing file, and they differ in language."""
    raw = (
        '<div class="reel"><p class="title lang-default">One</p>'
        '<p class="title lang-nl">Een</p>'
        '<p class="title lang-en">One</p>'
        '<span><video><track src="nl.vtt" srclang="nl"></video></span>'
        "<span><video></video></span>"
        '<span><video><track src="gone.vtt" srclang="fr"></video></span>'
        '<span><video><track src="en.vtt" srclang="en">'
        '<track src="xx.vtt"></video></span></div>'
    )
    files = {"nl.vtt": _SAID_NL, "en.vtt": "WEBVTT\n\n00:01.000 --> \nHello.\n"}
    page = full_page(_Files(files), "x", "text/html", raw.encode()).decode()
    assert page.count("<h2>Transcript</h2>") == 2
    spans = page.split("<span>")
    assert "Onze" in spans[1] and "Hello." in spans[4]
    assert "Also in ? (<code>xx.vtt</code>)." in spans[4]
    # The page is read in the language of its first transcript.
    assert "Een</h1>" in page and "One" not in page


def test_only_so_many_clips_are_transcribed() -> None:
    raw = b'<p><video><track src="a.vtt"></video></p>' * 101
    page = full_page(_Files({"a.vtt": _SAID_NL}), "x", "text/html", raw)
    assert page.count(b"<h2>Transcript</h2>") == 100


def test_a_page_reads_only_so_much_subtitles() -> None:
    """A small page can name the same large file any number of times."""
    said = "WEBVTT\n\n" + "".join(
        f"{n // 60:02}:{n % 60:02}.000 --> \n{'word ' * 9_000}\n\n" for n in range(60)
    )
    raw = b'<p><video><track src="a.vtt"></video></p>' * 50
    page = full_page(_Files({"a.vtt": said}), "x", "text/html", raw)
    assert page.count(b"<h2>Transcript</h2>") == 2


def test_files_without_speech_count_towards_that(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed: List[int] = []

    def paragraphs(vtt: str) -> Any:
        parsed.append(len(vtt))
        return transcripts.paragraphs(vtt)

    monkeypatch.setattr(app_pages, "paragraphs", paragraphs)
    archive = _Files({"a.vtt": "x" * 3_000_000, "b.vtt": _SAID})
    tracks = '<track src="a.vtt" srclang="en">' * 500 + '<track src="b.vtt">'
    raw = f"<video>{tracks}</video>".encode()
    # The small one still fits.
    assert b"Our world" in full_page(archive, "x", "text/html", raw)
    assert parsed == [3_000_000, 3_000_000, len(_SAID)]


def test_a_lesson_in_two_languages_keeps_both() -> None:
    """Only a text that has a default is one text in many languages."""
    raw = (
        '<p class="lang-en">Good morning.</p><p class="lang-fr">Bonjour.</p>'
        '<p class="note lang-en">Hello.</p><p class="note lang-fr">Salut.</p>'
        '<div><video><track src="a.vtt" srclang="en"></video></div>'
    )
    page = full_page(_Files({"a.vtt": _SAID}), "x", "text/html", raw.encode()).decode()
    assert "Transcript" in page
    assert all(text in page for text in ("morning", "Bonjour", "Hello.", "Salut"))


def test_half_a_character_does_not_lose_the_page() -> None:
    """JSON can hold one half of an emoji, which no encoding has."""
    record = '{"title": "Baking \\ud83d", "description": "Cookies."}'
    archive = _Files({"videos/x.json": record})
    raw = _shell("x", "watch/x").encode()
    assert b"Cookies." in full_page(archive, "index/x", "text/html", raw)


def test_a_video_straight_on_the_page_is_followed_by_its_words() -> None:
    raw = b'<html><body><video><track src="a.vtt"></video><p>Next.</p></body></html>'
    page = full_page(_Files({"a.vtt": _SAID_NL}), "x", "text/html", raw).decode()
    assert page.index("</video>") < page.index("Onze") < page.index("Next.")


def test_text_marked_by_language_is_only_a_heading_when_it_is_the_title() -> None:
    page = full_page(
        _Files({"videos/2157/subs/subs_en.vtt": _SAID}),
        "t",
        "text/html",
        _TALK.encode(),
    ).decode()
    assert page.count("<h1") == 1


def test_a_long_list_stops_and_says_how_much_is_left() -> None:
    rows = [{"title": f"Book {n}"} for n in range(300)]
    archive = _Files(
        {
            "books-pages/popularity/0.json": json.dumps({"books": rows}),
            "books.json": json.dumps({"totalCount": 70_000}),
        }
    )
    page = full_page(archive, "index.html", "text/html", _APP.encode()).decode()
    assert page.count("<li>") == 100
    assert "Not listed here: 69,900 more." in page


def test_a_record_too_large_to_parse_leaves_the_page() -> None:
    raw = _shell("x", "watch/x", "As it was").encode()
    record = json.dumps({"title": "T", "description": "d" * 8_000_001})
    archive = _Files({"videos/x.json": record})
    assert full_page(archive, "index/x", "text/html", raw) is raw


@pytest.mark.parametrize("record", [{"title": "Mine"}, {}])
def test_nameless_lists_get_a_plain_name(record: Dict[str, Any]) -> None:
    row = {"slug": "v", "title": "V"}
    files = {
        "playlists/p.json": json.dumps({**record, "videos": [row]}),
        "channel.json": json.dumps({**record, "x": 1}),
        "home_playlists.json": json.dumps({"playlists": [{"videos": [row]}]}),
    }
    raw = _shell("p", "playlist/p").encode()
    playlist = full_page(_Files(files), "index/p", "text/html", raw)
    channel = full_page(_Files(files), "index.html", "text/html", _APP.encode())
    assert f"<h1>{record.get('title', 'Playlist')}</h1>" in playlist.decode()
    assert f"<h1>{record.get('title', 'Videos')}</h1>" in channel.decode()


def test_what_a_record_says_is_never_markup() -> None:
    raw = _shell("x", "watch/x").encode()
    video = {"title": "<script>1</script>", "description": "<img src=x>"}
    archive = _Files({"videos/x.json": json.dumps(video)})
    page = full_page(archive, "index/x", "text/html", raw).decode()
    assert "<script" not in page and "<img" not in page


class _Archive:
    """Counts lookups, to show that ordinary pages cost none."""

    def __init__(self) -> None:
        self.asked: List[str] = []

    def get_entry_by_path(self, path: str) -> Any:
        self.asked.append(path)
        raise KeyError(path)

    def has_entry_by_path(self, path: str) -> bool:
        self.asked.append(path)
        return False


@pytest.mark.parametrize(
    ("path", "mime", "raw"),
    [
        (
            "A/Berlin",
            "text/html",
            b"<html><body><a href='#/x'>Berlin</a></body></html>",
        ),
        ("index.html", "text/html", b"<html><body>Welcome</body></html>"),
        ("logo.png", "image/png", b"\x89PNG <track"),
        ("notes.txt", "text/plain", b"00:00:01.000 --> 00:00:02.000"),
        ("page.txt", "text/plain", _TALK.encode()),
        ("empty.vtt", "text/vtt", b"WEBVTT"),
    ],
)
def test_an_ordinary_entry_is_untouched_and_free(
    path: str, mime: str, raw: bytes
) -> None:
    archive = _Archive()
    assert full_page(archive, path, mime, raw) is raw
    assert archive.asked == []


@pytest.mark.parametrize("path", ["videos/../../secret", "%2e%2e/x", "/etc/passwd"])
def test_a_page_cannot_point_outside_the_records(path: str) -> None:
    raw = _shell("x", f"watch/{path}", "As it was").encode()
    archive = _Archive()
    assert full_page(archive, "index/x", "text/html", raw) is raw
    assert all(asked.startswith("videos/") for asked in archive.asked)
