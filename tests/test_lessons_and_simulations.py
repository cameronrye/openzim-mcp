"""freeCodeCamp lessons and PhET simulations can be read and found.

A page of either archive is a title and a script. The lesson is a Markdown file
beside it, half of them labelled as JavaScript, and what a simulation is about
is in one catalogue for all of them. Neither is in the archive's own index: a
search for the words of a lesson found nothing.

The archives built here copy the layout of real ones: fcc2zim 2.1.0 and the
2026-11 PhET set.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
from libzim.writer import Creator, Hint, Item, StringProvider

from openzim_mcp import course_pages, passages
from openzim_mcp.app_pages import full_page, inner_text
from openzim_mcp.library import listing_asked
from openzim_mcp.passages import PassageIndexes
from openzim_mcp.simple_tools import SimpleToolsHandler
from openzim_mcp.zim_operations import ZimOperations, zim_archive
from tests.conftest_v2_fixtures import make_zim_ops

_COURSE = "js-algorithms"
_LESSON = """---
id: aaa1
title: >-
  Convert Celsius to
  Fahrenheit
challengeType: 1
dashedName: convert
---

# --description--

Multiply by `9/5`, then add <dfn>thirty-two</dfn>.

| C | F |
|---|---|
| 0 | 32 |

```js
const hot = 40 < 41;
```

# --instructions--

Assign the `fahrenheit` variable.

# --hints--

`convert(0)` should return `32`

```js
assert.strictEqual(convert(0), 32);
```

You should not use a library.

```js
assert.notMatch(__helpers.removeJSComments(code), /import/);
```

# --before-each--

```js
const secretHarness = 1;
```

# --seed--

## --seed-contents--

```js
function convert(celsius) {
  return celsius;
}
```

# --solutions--

```js
function convert(celsius) {
  return celsius * (9 / 5) + 32;
}
```
"""
_QUIZ = """---
id: aaa2
title: What Is a Closure
---

# --description--

A closure remembers the variables around it.

# --questions--

## --text--

What does a closure remember?

## --answers--

Its variables

---

Nothing

## --video-solution--

1
"""
_OUTLINE = {
    _COURSE: {
        "basics": [
            {"title": "Convert Celsius to Fahrenheit", "slug": "aaa1"},
            {"title": "What Is a Closure", "slug": "aaa2"},
        ],
        "sorting": [{"title": "Bubble Sort", "slug": "bbb1"}],
    }
}
_INTRO = {
    _COURSE: {
        "title": "JavaScript Algorithms",
        "intro": ["Learn to <b>think</b> in steps.", "It takes a while."],
        "blocks": {"basics": {"title": "The Basics", "intro": ["Start here."]}},
    }
}
_APP = """<!doctype html><html lang="en"><head><title>freeCodeCamp on Kiwix</title>
<script type="module" crossorigin src="./assets/index-x.js"></script></head>
<body><div id="app"></div></body></html>"""

_ACID = {
    "categories": [{"title": "Chemistry", "slug": "chemistry"}],
    "id": "acid-base",
    "language": "en",
    "title": "Acid-Base Solutions",
    "topics": [],
    "description": "How do weak acids differ? Dip the paper to measure the <pH>.",
}
_SKATE = {
    "categories": [{"title": "Physics"}, {"title": "Math"}],
    "id": "skate-park",
    "language": "en",
    "title": "Energy Skate Park",
    "description": "Build ramps and watch kinetic energy change.",
}
_ACID_NL = {**_ACID, "language": "nl", "title": "Zuren", "description": "Meet de pH."}
_CATALOG = {
    "languageMappings": {"en": "English", "nl": "Nederlands"},
    "simsByLanguage": {"nl": [_ACID_NL], "en": [_ACID, _SKATE]},
}
_PHET_INDEX = """<!DOCTYPE html><html lang="en"><head>
<title>PhET INTERACTIVE SIMULATIONS</title></head><body><div id="content"></div>
</body><script src='./catalog.js'></script><script src='./dist.js'></script></html>"""


def _shell(title: str, route: str, up: str = "../../../") -> str:
    return (
        f'<html><head><title>{title}</title><meta http-equiv="refresh" '
        f"content=\"0;URL='{up}index.html#{route}'\" /></head><body></body></html>"
    )


def _simulation(title: str) -> str:
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="phet-sim-level" content="production">'
        f"<title>\u202a{title}\u202c</title></head>"
        '<body><script src="0a.js"></script></body></html>'
    )


def _script(catalog: Any) -> str:
    return f"window.importedData = {json.dumps(catalog)};\n\nlsPrefix = 'phet_{{}}';"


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


_KINDS = {
    ".html": "text/html",
    ".json": "application/json",
    ".js": "application/javascript",
    ".md": "application/javascript",
}


def _build(
    out: Path, entries: Dict[str, Tuple[str, Any]], *, indexed: bool, about: str
) -> Path:
    with Creator(out).config_indexing(indexed, "eng") as creator:
        for path, (title, content) in entries.items():
            text = content if isinstance(content, str) else json.dumps(content)
            kind = _KINDS[Path(path).suffix]
            creator.add_item(_Entry(path, title, text, kind))
        creator.set_mainpath("index.html")
        creator.add_metadata("Language", "eng")
        creator.add_metadata("Title", about)
    return out


def _lessons(out: Path) -> Path:
    at = f"content/curriculum/{_COURSE}"
    page = f"index/{_COURSE}"
    return _build(
        out,
        {
            "index.html": ("freeCodeCamp", _APP),
            "content/curriculum/index.json": ("", _OUTLINE),
            "content/locales/intro.json": ("", _INTRO),
            f"{at}/basics/aaa1.md": ("", _LESSON),
            f"{at}/basics/aaa2.md": ("", _QUIZ),
            f"{at}/sorting/bbb1.md": ("", "# --description--\n\nSwap neighbours."),
            f"{page}/basics/aaa1.html": (
                "Convert Celsius to Fahrenheit",
                _shell("Convert Celsius to Fahrenheit", f"{_COURSE}/basics/aaa1"),
            ),
            f"{page}/basics/aaa2.html": (
                "What Is a Closure",
                _shell("What Is a Closure", f"{_COURSE}/basics/aaa2"),
            ),
            f"{page}/sorting/bbb1.html": (
                "Bubble Sort",
                _shell("Bubble Sort", f"{_COURSE}/sorting/bbb1"),
            ),
        },
        indexed=True,
        about="freeCodeCamp JavaScript",
    )


def _simulations(out: Path) -> Path:
    return _build(
        out,
        {
            "index.html": ("PhET", _PHET_INDEX),
            "catalog.js": ("", _script(_CATALOG)),
            "acid-base_en.html": (
                "Acid-Base Solutions",
                _simulation("Acid-Base Solutions"),
            ),
            "acid-base_nl.html": ("Zuren", _simulation("Zuren")),
            "skate-park_en.html": (
                "Energy Skate Park",
                _simulation("Energy Skate Park"),
            ),
        },
        indexed=False,
        about="PhET",
    )


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("courses")
    _lessons(out / "fcc.zim")
    _simulations(out / "phet.zim")
    return out


@pytest.fixture(scope="module")
def ops(folder: Path) -> ZimOperations:
    return make_zim_ops(str(folder))


def _read(ops: ZimOperations, folder: Path, zim: str, path: str) -> str:
    page = ops.get_zim_entry_data(str(folder / f"{zim}.zim"), path)
    return str(page["content"])


def _paths(ops: ZimOperations, folder: Path, zim: str, query: str) -> List[str]:
    found = ops.search_zim_file_data(str(folder / f"{zim}.zim"), query)
    return [row["path"] for row in found["results"]]


_FIRST = f"index/{_COURSE}/basics/aaa1.html"
_SECOND = f"index/{_COURSE}/basics/aaa2.html"
_THIRD = f"index/{_COURSE}/sorting/bbb1.html"


class TestALesson:
    def test_it_can_be_read(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "fcc", _FIRST)
        assert text.startswith("# Convert Celsius to Fahrenheit")
        assert "Multiply by `9/5`, then add" in text
        assert "thirty-two" in text
        assert "const hot = 40 < 41;" in text
        assert "Assign the `fahrenheit` variable." in text
        assert "dashedName" not in text and "--description--" not in text

    def test_its_parts_have_names(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "fcc", _FIRST)
        named = [line[3:] for line in text.splitlines() if line.startswith("## ")]
        assert named == ["Instructions", "Tests", "Starting code", "Solution"]

    def test_a_part_can_be_asked_for(self, ops: Any, folder: Path) -> None:
        found = ops.get_section_data(str(folder / "fcc.zim"), _FIRST, "solution")
        assert "celsius * (9 / 5) + 32" in str(found["content_markdown"])
        assert "return celsius;" not in str(found["content_markdown"])

    def test_the_tests_are_told_and_not_run(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "fcc", _FIRST)
        assert "`convert(0)` should return `32`" in text
        assert "You should not use a library." in text
        assert "assert." not in text and "secretHarness" not in text

    def test_it_says_where_it_belongs(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "fcc", _FIRST)
        assert "JavaScript Algorithms · The Basics · Lesson 1 of 2" in text

    def test_it_leads_to_the_next(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "fcc", _FIRST)
        assert "Next: [What Is a Closure](aaa2.html)" in text
        # Also into the next part of the course, and nowhere from the last.
        text = _read(ops, folder, "fcc", _SECOND)
        assert "Next: [Bubble Sort](../sorting/bbb1.html)" in text
        text = _read(ops, folder, "fcc", _THIRD)
        assert "Swap neighbours." in text and "Next:" not in text

    def test_a_part_without_a_title_is_named_by_its_folder(
        self, ops: Any, folder: Path
    ) -> None:
        text = _read(ops, folder, "fcc", _THIRD)
        assert "JavaScript Algorithms · Sorting · Lesson 1 of 1" in text

    def test_a_question_keeps_its_answers(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "fcc", _SECOND)
        assert "What does a closure remember?" in text
        assert "Its variables" in text and "Nothing" in text
        assert text.index("Nothing") < text.index("Right answer") < text.index("1\n")

    def test_the_front_page_is_the_table_of_contents(
        self, ops: Any, folder: Path
    ) -> None:
        text = _read(ops, folder, "fcc", "index.html")
        assert text.startswith("# freeCodeCamp JavaScript")
        assert "## JavaScript Algorithms" in text
        assert "Learn to think in steps." in text and "It takes a while." in text
        assert "### The Basics" in text and "Start here." in text
        assert f"[Convert Celsius to Fahrenheit]({_FIRST})" in text
        assert f"[What Is a Closure]({_SECOND})" in text
        assert "### Sorting" in text and f"[Bubble Sort]({_THIRD})" in text


class TestFindingALesson:
    def test_by_its_words(self, ops: Any, folder: Path) -> None:
        assert _paths(ops, folder, "fcc", "remembers variables") == [_SECOND]
        assert _paths(ops, folder, "fcc", "swap neighbours") == [_THIRD]

    def test_by_words_in_its_code(self, ops: Any, folder: Path) -> None:
        found = ops.search_zim_file_data(str(folder / "fcc.zim"), "return celsius")
        assert [row["path"] for row in found["results"]] == [_FIRST]

    def test_by_its_title(self, ops: Any, folder: Path) -> None:
        assert _paths(ops, folder, "fcc", "celsius to fahrenheit")[0] == _FIRST

    def test_what_is_not_shown_is_not_found(self, ops: Any, folder: Path) -> None:
        assert _paths(ops, folder, "fcc", "secretHarness") == []

    def test_a_question(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "fcc.zim")
        ask = SimpleToolsHandler(ops).handle_zim_query
        assert "remembers the variables" in ask("what is a closure?", zim, {})
        assert "Swap neighbours" in ask("tell me about bubble sort", zim, {})


class TestASimulation:
    def test_it_says_what_it_is(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "phet", "acid-base_en.html")
        assert text.startswith("# Acid-Base Solutions")
        assert "Interactive simulation · Chemistry" in text
        assert "Dip the paper to measure the <pH>." in text
        assert "opened in a browser" in text

    def test_in_its_own_language(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "phet", "acid-base_nl.html")
        assert text.startswith("# Zuren") and "Meet de pH." in text

    def test_the_front_page_lists_them(self, ops: Any, folder: Path) -> None:
        text = _read(ops, folder, "phet", "index.html")
        assert "Simulations: 2" in text
        assert "[Acid-Base Solutions](acid-base_en.html), Chemistry" in text
        assert "[Energy Skate Park](skate-park_en.html), Physics, Math" in text
        assert "Zuren" not in text and "Also in Nederlands" in text

    def test_it_is_found_by_what_it_teaches(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "phet.zim")
        found = ops.search_zim_file_data(zim, "kinetic energy")
        assert [row["path"] for row in found["results"]] == ["skate-park_en.html"]
        # The title is above it already.
        assert found["results"][0]["snippet"].startswith("Build ramps and watch")
        # Everything there is to search was searched.
        assert "reason" not in found["_meta"] and "hint" not in found["_meta"]

    def test_a_title_comes_first(self, ops: Any, folder: Path) -> None:
        found = ops.search_zim_file_data(str(folder / "phet.zim"), "energy")
        assert [row["path"] for row in found["results"]] == ["skate-park_en.html"]
        assert "reason" not in found["_meta"] and "hint" not in found["_meta"]
        assert _paths(ops, folder, "phet", "acid")[0] == "acid-base_en.html"

    def test_what_does_not_fit_is_mentioned(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "phet.zim")
        found = ops.search_zim_file_data(zim, "interactive", limit=1)
        assert len(found["results"]) == 1
        assert found["_meta"]["hint"].startswith("2 more pages hold these words.")

    def test_what_was_not_searched_is_not_passed_off_as_searched(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_QUICK_PAGES", 0)
        ops = make_zim_ops(str(folder))
        zim = str(folder / "phet.zim")
        for query in ("energy", "volcano"):
            found = ops.search_zim_file_data(zim, query, start_index=False)
            assert found["_meta"]["reason"] == "no_xapian_index"

    def test_a_miss_is_a_miss(self, ops: Any, folder: Path) -> None:
        found = ops.search_zim_file_data(str(folder / "phet.zim"), "volcano")
        assert found["results"] == []
        assert found["_meta"]["reason"] == "0_hits"

    def test_a_question(self, ops: Any, folder: Path) -> None:
        zim = str(folder / "phet.zim")
        ask = SimpleToolsHandler(ops).handle_zim_query
        answer = ask("is there a simulation about kinetic energy?", zim, {})
        assert "skate-park_en.html" in answer


class TestAskingWhatThereIs:
    @staticmethod
    def _ask(ops: Any, query: str, path: Optional[Path] = None) -> str:
        handler = SimpleToolsHandler(ops)
        asked = str(path) if path else None
        return str(handler.handle_zim_query(query, asked, {"compact": True}))

    @pytest.mark.parametrize(
        "query",
        [
            "list simulations",
            "list all simulations",
            "Show me the interactive simulations, please",
            "what simulations are there?",
            "which simulations do you have",
            "what are the available simulations",
        ],
    )
    @pytest.mark.parametrize("named", [True, False])
    def test_the_simulations(
        self, ops: Any, folder: Path, query: str, named: bool
    ) -> None:
        path = folder / "phet.zim" if named else None
        answer = self._ask(ops, query, path)
        assert "Simulations: " in answer
        assert ("From `phet.zim`" in answer) is not named

    @pytest.mark.parametrize("query", ["list the courses", "what lessons are there"])
    def test_the_courses(self, ops: Any, folder: Path, query: str) -> None:
        answer = self._ask(ops, query)
        assert "From `fcc.zim`" in answer
        assert answer.index("From") < answer.index("JavaScript Algorithms")

    def test_an_archive_that_has_none_is_searched(self, ops: Any, folder: Path) -> None:
        path = folder / "fcc.zim"
        answer = self._ask(ops, "list simulations", path)
        # Neither the list of another archive nor its own front page.
        assert "Simulations: " not in answer
        assert "JavaScript Algorithms" not in answer

    @pytest.mark.parametrize(
        "query",
        [
            "list simulations about waves",
            "what simulations are used for",
            "show me the courses of the Danube",
            "what courses do I need for a visa",
        ],
    )
    def test_what_asks_for_more_is_a_question(self, query: str) -> None:
        assert listing_asked(query) is None


class TestAcrossTheLibrary:
    def test_the_archive_that_teaches_it_answers(self, ops: Any) -> None:
        ask = SimpleToolsHandler(ops).handle_zim_query
        assert "remembers the variables" in ask("what is a closure?", None, {})
        assert "Dip the paper" in ask("acid-base solutions", None, {})


class TestReadingThemForTheLibrary:
    """They take a moment to read, so a question to every archive reads them."""

    def _get(self, indexes: PassageIndexes, zim: Path) -> Any:
        with zim_archive(zim) as archive:
            return indexes.get(archive, zim, start=False)

    def test_a_question_that_names_no_archive_finds_a_description(
        self, folder: Path
    ) -> None:
        ops = make_zim_ops(str(folder))
        found = ops.fitting_archives("build ramps")
        assert [Path(fit.archive).stem for fit in found] == ["phet"]
        found = ops.fitting_archives("a function to swap neighbours")
        assert [Path(fit.archive).stem for fit in found] == []
        found = ops.fitting_archives("swap neighbours")
        assert [Path(fit.archive).stem for fit in found] == ["fcc"]

    def test_it_is_read_once(self, folder: Path) -> None:
        indexes = PassageIndexes()
        first = self._get(indexes, folder / "fcc.zim")
        assert first.finished.is_set() and first.read == 3
        assert self._get(indexes, folder / "fcc.zim") is first

    def test_not_when_it_would_push_another_out(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_MOST_KEPT", 1)
        indexes = PassageIndexes()
        first = self._get(indexes, folder / "fcc.zim")
        assert self._get(indexes, folder / "phet.zim").read == 0
        assert self._get(indexes, folder / "fcc.zim") is first

    def test_not_when_there_are_too_many_pages(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_QUICK_PAGES", 3)
        assert self._get(PassageIndexes(), folder / "fcc.zim").read == 0

    def test_it_does_not_wait_for_long(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        done = threading.Event()
        monkeypatch.setattr(passages, "fill", lambda *_: done.wait(20))
        monkeypatch.setattr(passages, "_QUICK_WAIT_S", 0.05)
        started = time.perf_counter()
        indexes = PassageIndexes()
        assert self._get(indexes, folder / "fcc.zim").read == 0
        self._get(indexes, folder / "fcc.zim")
        assert time.perf_counter() - started < 5
        done.set()

    def test_the_outline_is_parsed_once(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        course_pages._parse.cache_clear()
        self._get(PassageIndexes(), folder / "fcc.zim")
        # The outline and the introductions.
        assert course_pages._parse.cache_info().misses == 2


class _Files:
    """An archive of these files, for shapes the ones above do not have."""

    def __init__(self, files: Dict[str, str]) -> None:
        self._files = {path: text.encode() for path, text in files.items()}

    def get_entry_by_path(self, path: str) -> Any:
        content = self._files[path]
        item = SimpleNamespace(size=len(content), content=content)
        return SimpleNamespace(get_item=lambda: item, title="A title")

    def has_entry_by_path(self, path: str) -> bool:
        return path in self._files

    def get_metadata(self, name: str) -> bytes:
        return {"Language": b"eng"}[name]


_AT = f"content/curriculum/{_COURSE}/basics/aaa1.md"
_SHELL = _shell("A title", f"{_COURSE}/basics/aaa1")


def _page(files: Dict[str, str], path: str = _FIRST, raw: str = _SHELL) -> str:
    archive = _Files({path: raw, **files})
    return full_page(archive, path, "text/html", raw.encode()).decode()


class TestWhatIsMissingOrDamaged:
    def test_a_lesson_that_is_not_there_leaves_the_page(self) -> None:
        assert _page({}) == _SHELL

    def test_a_lesson_without_an_outline(self) -> None:
        for outline in ("", "[1]", "{", '{"js-algorithms": 3}', '{"a": {"b": [7]}}'):
            files = {_AT: "# --description--\n\nHello.", "content/x": ""}
            files["content/curriculum/index.json"] = outline
            files["content/locales/intro.json"] = '{"js-algorithms": {"blocks": 1}}'
            text = _page(files)
            assert "<h1>A title</h1>" in text and "Hello." in text
            assert "Js algorithms · Basics" in text and "Lesson" not in text

    def test_a_lesson_with_no_named_parts_is_shown_as_it_is(self) -> None:
        text = _page({_AT: "---\ntitle: x\n---\n\nJust *this*."})
        assert "Just <em>this</em>." in text and "title: x" not in text

    def test_a_part_nobody_knows_keeps_its_name(self) -> None:
        text = _page({_AT: "# --side-note--\n\nMind the gap."})
        assert "<h2>Side note</h2>" in text and "Mind the gap." in text

    def test_an_empty_part_is_left_out(self) -> None:
        text = _page({_AT: "# --instructions--\n\n# --description--\n\nHello."})
        assert "Instructions" not in text

    def test_a_marker_inside_code_is_code(self) -> None:
        text = _page({_AT: "# --description--\n\n```py\n# --hints--\n```\n\nEnd."})
        assert "# --hints--" in text and "Tests" not in text and "End." in text

    def test_code_ends_where_its_own_fence_does(self) -> None:
        code = "````md\n```\n# --hints--\n``` js\n# --hints--\n````"
        text = _page({_AT: f"# --description--\n\n{code}\n\n# --hints--\n\nEnd."})
        assert text.count("# --hints--") == 2 and "<h2>Tests</h2>" in text

    def test_a_table_is_a_table(self) -> None:
        assert "<td>32</td>" in _page({_AT: _LESSON})

    def test_a_file_written_on_windows(self) -> None:
        text = _page({_AT: _LESSON.replace("\n", "\r\n")})
        assert "<h2>Solution</h2>" in text and "dashedName" not in text

    def test_a_route_that_is_too_short_is_no_lesson(self) -> None:
        files = {"content/curriculum/basics/aaa1.md": "Hello.", _FIRST: ""}
        raw = _shell("A title", "basics/aaa1").encode()
        assert course_pages.filled_in(_Files(files), _FIRST, raw) is None

    def test_rows_that_are_no_lessons_are_not_counted(self) -> None:
        rows = [{"title": "No slug"}, {"title": "One", "slug": "aaa1"}, 5]
        outline = {_COURSE: {"none": [{"title": "x"}], "basics": rows}}
        intro = {_COURSE: {"intro": ["", 7, "Hi."]}}
        files = {
            _AT: "Hello.",
            "content/curriculum/index.json": json.dumps(outline),
            "content/locales/intro.json": json.dumps(intro),
        }
        assert "Lesson 1 of 1" in _page(files)
        text = _page(files, "index.html", _APP)
        assert "None" not in text and "No slug" not in text
        assert "<p>Hi.</p>" in text and "<p></p>" not in text and "7" not in text

    def test_a_simulation_that_is_not_in_the_archive_is_not_linked(self) -> None:
        files = {"catalog.js": _script(_CATALOG), "acid-base_en.html": ""}
        text = _page(files, "index.html", _PHET_INDEX)
        assert text.count("<a ") == 1 and "Energy Skate Park, Physics" in text

    def test_another_catalogue_is_not_one_of_simulations(self) -> None:
        for script in ("var items = [];", "x = {'a': 1}", 'x = {"a": 1}'):
            assert not course_pages.what_it_teaches(_Files({"catalog.js": script}))
        assert course_pages.what_it_teaches(_Files({"catalog.js": _script(_CATALOG)}))

    def test_a_course_in_a_folder(self) -> None:
        route = "2022/web-design/cats/ccc1"
        text = _page(
            {f"content/curriculum/{route}.md": "# --description--\n\nMeow."},
            f"index/{route}.html",
            _shell("A title", route, "../../../../"),
        )
        assert "Meow." in text and "2022/web design · Cats" in text

    @pytest.mark.parametrize(
        "script", ["", "window.x = 1;", "window.importedData = {", "x = [1]", "x={}"]
    )
    def test_a_damaged_catalogue_leaves_the_page(self, script: str) -> None:
        raw = _simulation("Acid")
        assert _page({"catalog.js": script}, "acid-base_en.html", raw) == raw
        assert _page({"catalog.js": script}, "index.html", _PHET_INDEX) == _PHET_INDEX

    def test_a_simulation_the_catalogue_lacks_still_says_what_it_is(self) -> None:
        script = _script(_CATALOG)
        text = _page({"catalog.js": script}, "new_en.html", _simulation("New"))
        assert "<h1>New</h1>" in text and "opened in a browser" in text

    def test_rows_that_are_no_simulations_are_skipped(self) -> None:
        sims = [7, {"id": 3}, {"id": "x"}, {**_ACID, "categories": [1, {"title": 2}]}]
        script = _script({"simsByLanguage": {"xx": 5, "en": sims}})
        text = _page({"catalog.js": script}, "index.html", _PHET_INDEX)
        assert "Simulations: 1" in text and "Also in" not in text

    def test_text_is_never_markup(self) -> None:
        sim = {**_ACID, "title": "<i>T</i>", "description": "<script>x</script>"}
        script = _script({"simsByLanguage": {"en": [sim]}})
        for path, raw in (
            ("acid-base_en.html", _simulation("Acid")),
            ("index.html", _PHET_INDEX),
        ):
            text = _page({"catalog.js": script}, path, raw)
            assert "<i>" not in text and "<script>x" not in text

    def test_hostile_markdown_is_read_in_time(self) -> None:
        started = time.perf_counter()
        for piece in ("[", "*a **b ", "> ", "<a ", "` `` ", "# --a--\n", "```\n"):
            _page({_AT: "# --description--\n\n" + (piece * 60_000)[:60_000]})
        assert time.perf_counter() - started < 10

    def test_an_ordinary_page_is_not_taken_for_one(self) -> None:
        page = "<html><body><p>See index.html#a/b/c and phet-sim-level.</p></body>"
        assert _page({_AT: _LESSON}, raw=page) == page
        assert (
            inner_text(_Files({}), "a.html", "text/html", page.encode("utf-8")) is None
        )


class TestTheSizeOfAFrontPage:
    def test_a_long_course_links_the_first_of_each_part(self) -> None:
        rows = [{"title": f"Lesson {n}", "slug": f"s{n}"} for n in range(300)]
        files = {"content/curriculum/index.json": json.dumps({"c": {"b": rows}})}
        text = _page(files, "index.html", _APP)
        assert text.count("<a ") == 1 and "Lesson 299" in text

    def test_there_is_an_end_to_it(self) -> None:
        rows = [{"title": f"Lesson {n}", "slug": f"s{n}"} for n in range(9000)]
        files = {"content/curriculum/index.json": json.dumps({"c": {"b": rows}})}
        text = _page(files, "index.html", _APP)
        assert "Lesson 299" in text and "Lesson 8999" not in text
        assert "more" in text and len(text) < 60_000

    def test_the_end_counts_every_part(self) -> None:
        rows = [{"title": f"Lesson {n}", "slug": f"s{n}"} for n in range(600)]
        files = {
            "content/curriculum/index.json": json.dumps({"c": {"a": rows, "b": rows}})
        }
        text = _page(files, "index.html", _APP)
        assert text.count("Lesson 399") == 2 and text.count("Lesson 400") == 1
        assert "and 200 more" in text
