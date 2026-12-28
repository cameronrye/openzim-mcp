"""A search also finds what is said in a video, and the text of older PDFs."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from unicodedata import normalize

import pytest
from libzim.reader import Archive
from libzim.writer import Creator, Hint, IndexData, Item, StringProvider

from openzim_mcp import passages
from openzim_mcp.passages import PassageIndex, PassageIndexes, _is_indexed
from openzim_mcp.simple_tools import SimpleToolsHandler
from tests._pdf_files import make_pdf
from tests.conftest_v2_fixtures import make_zim_ops


class _Index(IndexData):
    def __init__(self, title: str, content: str) -> None:
        super().__init__()
        self._title, self._content = title, content

    def has_indexdata(self) -> bool:
        return True

    def get_title(self) -> str:
        return self._title

    def get_content(self) -> str:
        return self._content

    def get_keywords(self) -> str:
        return ""

    def get_wordcount(self) -> int:
        return len(self._content.split())


class _Entry(Item):
    def __init__(
        self, path: str, title: str, mime: str, content: bytes, index: Optional[str]
    ) -> None:
        super().__init__()
        self._path, self._title, self._mime = path, title, mime
        self._content, self._index = content, index

    def get_path(self) -> str:
        return self._path

    def get_title(self) -> str:
        return self._title

    def get_mimetype(self) -> str:
        return self._mime

    def get_contentprovider(self) -> StringProvider:
        return StringProvider(self._content)

    def get_hints(self) -> Dict[Hint, int]:
        return {Hint.FRONT_ARTICLE: self._mime in {"text/html", "application/pdf"}}

    def get_indexdata(self) -> Any:
        if self._index is None:
            return None
        return _Index(self._title, self._index)


def _talk(slug: str, title: str, about: str, *said: str) -> List[_Entry]:
    page = (
        f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
        f"<p>{about}</p><video><track src='{slug}.vtt' srclang='en'></video></body>"
        "</html>"
    )
    cues = "\n\n".join(
        f"00:{n:02}:08.000 --> 00:{n:02}:09.000\n{text}" for n, text in enumerate(said)
    )
    return [
        _Entry(slug, title, "text/html", page.encode(), about),
        _Entry(f"{slug}.vtt", "", "text/vtt", f"WEBVTT\n\n{cues}\n".encode(), None),
    ]


def _make(path: Path, entries: Sequence[_Entry]) -> str:
    counts: Dict[str, int] = {}
    with Creator(str(path)).config_indexing(True, "eng") as made:
        for entry in entries:
            made.add_item(entry)
            counts[entry.get_mimetype()] = counts.get(entry.get_mimetype(), 0) + 1
    return str(path)


_TALKS = [
    *_talk(
        "carts",
        "Trash cart superheroes",
        "Mundano paints carts in Brazil.",
        "Our world has many superheroes.",
        "I painted my first cart with graffiti.",
        "The police stopped us twice.",
    ),
    *_talk(
        "yarn",
        "How yarn bombing grew",
        "Magda Sayeg covers street signs. Not graffiti, she says.",
        "I knitted a cosy for a door handle.",
        "The police took a photo and smiled.",
    ),
    *_talk("birds", "Birdsong", "Why birds sing.", "Listen to the dawn chorus."),
    _Entry("about", "About", "text/html", b"<p>About these talks.</p>", "About talks"),
]


@pytest.fixture(scope="module")
def talks(tmp_path_factory: pytest.TempPathFactory) -> str:
    return _make(tmp_path_factory.mktemp("talks") / "talks.zim", _TALKS)


@pytest.fixture(scope="module")
def manuals(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A library from before PDFs were indexed by the tools that build archives."""
    database = (
        "var DATABASE = [\n{'_id': '0', 'ti': 'Water in an Emergency', "
        "'dsc': 'A fact sheet', 'aut': 'Dept of Health', 'fp': ['w.pdf']},\n];"
    )
    pdf = make_pdf(["Store one gallon."], ["Add two drops of household bleach."])
    return _make(
        tmp_path_factory.mktemp("manuals") / "manuals.zim",
        [
            _Entry("home", "home", "text/html", b"<p>Library</p>", "Library"),
            _Entry("database.js", "", "text/javascript", database.encode(), None),
            _Entry("files/w.pdf", "", "application/pdf", pdf, None),
        ],
    )


def _search(zim: str, query: str, **how: Any) -> Any:
    return make_zim_ops(str(Path(zim).parent)).search_zim_file_data(zim, query, **how)


def _paths(page: Any) -> List[str]:
    return [row["path"] for row in page["results"]]


class TestWhatWasSaid:
    def test_a_talk_is_found_by_words_spoken_in_it(self, talks: str) -> None:
        page = _search(talks, "painted first cart")
        assert _paths(page) == ["carts"]
        row = page["results"][0]
        assert row["title"] == "Trash cart superheroes"
        assert row["snippet"].startswith("At 1:08: ")
        assert "I painted my first cart" in row["snippet"]
        assert page["total"] == 1 and page["done"]
        assert page["page_info"]["returned_count"] == 1
        assert "reason" not in page["_meta"]

    def test_words_from_different_minutes_count_together(self, talks: str) -> None:
        assert _paths(_search(talks, "superheroes police")) == ["carts"]

    def test_the_archives_own_results_come_first(self, talks: str) -> None:
        """``yarn`` has the word in its description, ``carts`` only says it."""
        page = _search(talks, "graffiti")
        assert _paths(page) == ["yarn", "carts"] and page["total"] == 2

    def test_a_talk_both_find_is_listed_once(self, talks: str) -> None:
        assert _paths(_search(talks, "carts")) == ["carts"]

    def test_the_better_passage_ranks_first(self, talks: str) -> None:
        assert _paths(_search(talks, "police took photo")) == ["yarn"]
        assert set(_paths(_search(talks, "police"))) == {"carts", "yarn"}

    def test_a_word_nobody_says_finds_nothing(self, talks: str) -> None:
        page = _search(talks, "submarine")
        assert _paths(page) == [] and page["_meta"]["reason"] == "0_hits"

    def test_small_words_need_not_be_said(self, talks: str) -> None:
        assert _paths(_search(talks, "chorus at the dawn")) == ["birds"]
        assert _paths(_search(talks, "Chorus At The Dawn")) == ["birds"]
        # Unless there is nothing else to look for.
        assert "birds" in _paths(_search(talks, "to the"))

    def test_any_form_of_a_word_is_found(self, talks: str) -> None:
        assert _paths(_search(talks, "knitting cosies")) == ["yarn"]

    def test_in_simple_mode(self, talks: str) -> None:
        ops = make_zim_ops(str(Path(talks).parent))
        answer = str(SimpleToolsHandler(ops).handle_zim_query("dawn chorus", talks, {}))
        assert "Birdsong" in answer and "birds" in answer


class TestPdfs:
    def test_a_pdf_is_found_by_its_text(self, manuals: str) -> None:
        page = _search(manuals, "purify with bleach drops".split("with ")[1])
        assert _paths(page) == ["files/w.pdf"]
        row = page["results"][0]
        assert row["title"] == "Water in an Emergency"
        assert row["snippet"].startswith("Page 2: ")

    def test_and_by_its_title_and_author(self, manuals: str) -> None:
        page = _search(manuals, "health emergency")
        assert _paths(page) == ["files/w.pdf"]
        assert not page["results"][0]["snippet"].startswith("Page")

    def test_pdfs_the_archive_indexed_are_left_to_it(self, tmp_path: Path) -> None:
        text = "Boiling removes bacteria. Filtering removes sediment."
        entries = [
            _Entry(f"{n}.pdf", f"Doc {n}", "application/pdf", make_pdf([text]), text)
            for n in range(3)
        ]
        zim = _make(tmp_path / "new.zim", entries)
        index = _built(zim)
        assert index is not None and index.read == 0


def _built(zim: str) -> Optional[PassageIndex]:
    return PassageIndexes().get(Archive(zim), Path(zim))


def _get(indexes: PassageIndexes, zim: str) -> Optional[PassageIndex]:
    return indexes.get(Archive(zim), Path(zim))


class TestPages:
    def test_a_full_page_is_left_alone(self, talks: str) -> None:
        page = _search(talks, "graffiti", limit=1)
        assert _paths(page) == ["yarn"]

    def test_what_does_not_fit_is_mentioned(self, talks: str) -> None:
        page = _search(talks, "police", limit=1)
        assert len(page["results"]) == 1 and page["total"] == 1
        assert page["page_info"]["total_is_lower_bound"] is True
        assert "1 more" in page["_meta"]["hint"]

    def test_a_later_page_has_none(self, talks: str) -> None:
        assert _paths(_search(talks, "graffiti", offset=1)) == []


class TestTheIndex:
    def test_an_ordinary_archive_is_not_read(self, tmp_path: Path) -> None:
        page = _Entry("a", "A", "text/html", b"<p>Text</p>", "Text")
        assert _built(_make(tmp_path / "plain.zim", [page])) is None

    def test_it_is_made_once(self, talks: str, monkeypatch: pytest.MonkeyPatch) -> None:
        made: List[object] = []
        real = passages.fill

        def fill(*args: Any) -> None:
            made.append(args)
            real(*args)

        monkeypatch.setattr(passages, "fill", fill)
        ops = make_zim_ops(str(Path(talks).parent))
        for query in ("police", "chorus", "handle"):
            assert ops.search_zim_file_data(talks, query)["total"] > 0
        assert len(made) == 1

    def test_a_search_of_every_archive_does_not_start_one(
        self, talks: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started: List[object] = []
        monkeypatch.setattr(passages, "fill", lambda *args: started.append(args))
        ops = make_zim_ops(str(Path(talks).parent))
        ops.search_all_data("chorus")
        assert started == []

    def test_but_it_uses_one_that_is_there(self, talks: str) -> None:
        ops = make_zim_ops(str(Path(talks).parent))
        ops.search_zim_file_data(talks, "chorus")
        assert '"birds"' in json.dumps(ops.search_all_data("dawn chorus"))

    def test_a_search_of_every_archive_is_not_kept_for_this_one(
        self, talks: str
    ) -> None:
        """It did not look at what is said, so it is no answer to a search here."""
        ops = make_zim_ops(str(Path(talks).parent))
        everywhere = ops.search_all_data("graffiti", limit_per_file=5)
        assert "yarn" in str(everywhere) and "carts" not in str(everywhere)
        assert "still being read" not in str(everywhere)
        page = ops.search_zim_file_data(talks, "graffiti", 5)
        assert _paths(page) == ["yarn", "carts"]

    def test_only_a_few_are_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_MOST_KEPT", 4)
        indexes = PassageIndexes()
        archives = [_make(tmp_path / f"{n}.zim", _TALKS) for n in range(5)]
        made = [_get(indexes, zim) for zim in archives[:4]]
        assert _get(indexes, archives[0]) is made[0]
        _get(indexes, archives[4])
        # The one used longest ago made room.
        assert _get(indexes, archives[0]) is made[0]
        assert _get(indexes, archives[1]) is not made[1]

    def test_large_ones_make_room_sooner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        indexes = PassageIndexes()
        first, second = (_make(tmp_path / f"{n}.zim", _TALKS) for n in range(2))
        made = _get(indexes, first)
        monkeypatch.setattr(passages, "_MOST_TEXT", 50)
        _get(indexes, second)
        assert _get(indexes, first) is not made

    def test_archives_that_need_none_take_no_room(self, tmp_path: Path) -> None:
        indexes = PassageIndexes()
        zim = _make(tmp_path / "talks.zim", _TALKS)
        made = _get(indexes, zim)
        for n in range(6):
            assert _get(indexes, _make(tmp_path / f"{n}.zim", _TALKS[-1:])) is None
        assert _get(indexes, zim) is made

    def test_one_still_being_read_is_not_thrown_away(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        go_on = threading.Event()
        monkeypatch.setattr(passages, "fill", lambda *_: go_on.wait(10))
        monkeypatch.setattr(passages, "MAX_WAIT_S", 0)
        indexes = PassageIndexes()
        archives = [_make(tmp_path / f"{n}.zim", _TALKS) for n in range(6)]
        made = [_get(indexes, zim) for zim in archives]
        assert [_get(indexes, zim) for zim in archives] == made
        go_on.set()

    def test_a_huge_archive_is_not_read(
        self, talks: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_MOST_ENTRIES", 3)
        assert _built(talks) is None

    def test_operators_and_quotes_are_only_words(self, talks: str) -> None:
        for query in ('"dawn" chorus', "dawn AND chorus*", "(dawn", "chorus NEAR dawn"):
            page = _search(talks, query)
            assert page["_meta"].get("reason") in {None, "0_hits"}
        assert _paths(_search(talks, '"dawn" chorus')) == ["birds"]
        assert _paths(_search(talks, "!?")) == []

    def test_a_damaged_file_does_not_stop_the_rest(
        self, talks: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = passages.inner_text

        def inner_text(archive: Any, path: str, mime: str, raw: bytes) -> Any:
            if path == "carts":
                raise ValueError("odd file")
            return real(archive, path, mime, raw)

        monkeypatch.setattr(passages, "inner_text", inner_text)
        assert _paths(_search(talks, "police")) == ["yarn"]


class _Listing:
    """An archive of ``(path, type)`` entries that notes which ones are opened."""

    def __init__(self, *entries: Tuple[str, str]) -> None:
        self._entries = entries
        self.all_entry_count = len(entries)
        self.opened: List[str] = []

    def has_entry_by_path(self, path: str) -> bool:
        return any(path == known for known, _ in self._entries)

    def _get_entry_by_id(self, number: int) -> Any:
        path, mime = self._entries[number]
        self.looked_at = number + 1
        # What a redirect leads to is met on its own.
        item = SimpleNamespace(mimetype=mime.replace("redirect", _HTML), content=b"")
        return SimpleNamespace(
            path=path, is_redirect=mime == "redirect", get_item=lambda: item
        )


_HTML, _PDF, _VTT = "text/html", "application/pdf", "text/vtt"


class TestWhatIsOpened:
    @pytest.fixture(autouse=True)
    def _note(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def inner_text(archive: _Listing, path: str, _mime: str, _raw: bytes) -> Any:
            archive.opened.append(path)
            return path, [("Page 1", "text")]

        monkeypatch.setattr(passages, "inner_text", inner_text)
        monkeypatch.setattr(passages, "_is_indexed", lambda *_: False)

    @staticmethod
    def _opened(*entries: Tuple[str, str], pages: int = 1) -> List[str]:
        archive = _Listing(*entries)
        kinds = [mime for _, mime in entries]
        counts = {_PDF: kinds.count(_PDF), _VTT: kinds.count(_VTT), _HTML: pages}
        passages.fill(PassageIndex(), archive, counts)
        return archive.opened

    def test_pages_and_pdfs(self) -> None:
        entries = [("a", _HTML), ("b", _PDF), ("c", _VTT), ("d", "image/png")]
        assert self._opened(*entries, ("e", "redirect")) == ["a", "b"]

    def test_no_page_when_there_are_no_subtitles(self) -> None:
        assert self._opened(("a", _HTML), ("b", _PDF)) == ["b"]

    def test_no_page_of_a_large_wiki_with_a_few_clips(self) -> None:
        entries = [("a", _HTML), ("b", _PDF), ("c", _VTT)]
        assert self._opened(*entries, pages=50_001) == ["b"]

    def test_nothing_after_it_is_full(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(passages, "_MOST_TEXT", 7)
        assert self._opened(*((str(n), _PDF) for n in range(5))) == ["0", "1"]

    def test_nothing_after_the_time_is_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ticks = iter(range(0, 10_000, 250))
        monkeypatch.setattr(passages, "monotonic", lambda: next(ticks))
        assert self._opened(*((str(n), _PDF) for n in range(9))) == ["0", "1"]

    def test_how_much_was_read_is_known(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def progress() -> float:
            index = PassageIndex()
            archive = _Listing(*((str(n), _PDF) for n in range(4)))
            passages.fill(index, archive, {_PDF: 4, _VTT: 0, _HTML: 0})
            return index.progress

        assert progress() == 1
        monkeypatch.setattr(passages, "_MOST_TEXT", 7)
        assert progress() == 0.5

    def test_no_other_pdf_once_one_is_known_to_be_indexed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: List[str] = []

        def is_indexed(_archive: Any, path: str, _said: Any) -> bool:
            asked.append(path)
            return path == "b"

        monkeypatch.setattr(passages, "_is_indexed", is_indexed)
        entries = [("page", _HTML), ("a", _PDF), ("b", _PDF), ("c", _PDF)]
        assert self._opened(*entries, ("v", _VTT), ("last", _HTML)) == [
            *("page", "a", "b", "last")
        ]
        assert asked == ["a", "b"]

    def test_it_stops_when_there_is_nothing_left_to_look_for(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_is_indexed", lambda *_: True)
        archive = _Listing(*((str(n), _PDF) for n in range(9)))
        index = PassageIndex()
        passages.fill(index, archive, {_PDF: 9, _VTT: 0, _HTML: 0})
        assert archive.looked_at == 1 and index.progress == 1

    def test_only_the_text_of_a_pdf_shows_that_it_is_indexed(self, talks: str) -> None:
        """Its title is in the index of any archive."""
        archive = Archive(talks)
        title = ("", "About these talks")
        assert not _is_indexed(archive, "about", [title, ("Page 1", "zebra")])
        assert _is_indexed(archive, "about", [title, ("Page 1", "About talks")])
        assert not _is_indexed(archive, "about", [title])


class TestWhileItIsMade:
    @pytest.fixture
    def slow(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
        """An index that stops after its first talk until it is told to go on."""
        go_on, real = threading.Event(), passages.PassageIndex.add

        def add(self: PassageIndex, *args: Any) -> None:
            real(self, *args)
            if self.read == 1:
                go_on.wait(10)

        monkeypatch.setattr(passages.PassageIndex, "add", add)
        monkeypatch.setattr(passages, "MAX_WAIT_S", 0.3)
        yield go_on
        go_on.set()

    def test_it_answers_with_what_it_has_and_says_so(
        self, talks: str, slow: threading.Event
    ) -> None:
        ops = make_zim_ops(str(Path(talks).parent))
        first = ops.search_zim_file_data(talks, "police")
        assert first["total"] < 2
        assert "still being read" in first["_meta"]["hint"]
        slow.set()
        for _ in range(100):
            page = ops.search_zim_file_data(talks, "police")
            if "hint" not in page["_meta"]:
                break
            threading.Event().wait(0.05)
        # The short answer was not kept.
        assert set(_paths(page)) == {"carts", "yarn"}

    def test_a_question_is_searched_by_its_subject(self, talks: str) -> None:
        ops = make_zim_ops(str(Path(talks).parent))
        plain = ops.search_zim_file_data(talks, "dawn chorus")["results"]
        asked = ops.search_zim_file_data(talks, "what is the dawn chorus?")["results"]
        assert plain and [r["path"] for r in asked] == [r["path"] for r in plain]

    def test_a_search_of_every_archive_does_not_wait(
        self, talks: str, slow: threading.Event, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops = make_zim_ops(str(Path(talks).parent))
        ops.search_zim_file_data(talks, "police")
        waited: List[object] = []
        monkeypatch.setattr(PassageIndex, "wait", lambda index: waited.append(index))
        ops.search_all_data("police")
        assert waited == []

    def test_simple_mode_says_so_too(self, talks: str, slow: threading.Event) -> None:
        ops = make_zim_ops(str(Path(talks).parent))
        handler = SimpleToolsHandler(ops)
        for query in ("search for submarine", "search for police"):
            answer = str(handler.handle_zim_query(query, talks, {}))
            assert "still being read" in answer


class TestWhenItIsCutShort:
    def test_the_answer_says_how_much_was_read(
        self, talks: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(passages, "_MOST_TEXT", 10)
        ops = make_zim_ops(str(Path(talks).parent))
        hints = [
            ops.search_zim_file_data(talks, "police")["_meta"]["hint"] for _ in "12"
        ]
        assert "Only the first" in hints[0] and "still being read" not in hints[0]
        assert hints[0] == hints[1]

    def test_so_does_one_that_failed(
        self, talks: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fill(*_: Any) -> None:
            raise OSError("disk")

        monkeypatch.setattr(passages, "fill", fill)
        page = _search(talks, "police")
        assert "Only the first 0%" in page["_meta"]["hint"]


def _index(*docs: Tuple[str, List[Tuple[str, str]]]) -> PassageIndex:
    index = PassageIndex()
    for path, said in docs:
        index.add(path, path.title(), said)
    return index


class TestFinding:
    def test_the_passage_with_the_most_of_the_words_is_shown(self) -> None:
        index = _index(
            ("a", [("0:00", "red"), ("1:00", "red and blue"), ("2:00", "blue")])
        )
        found, total = index.find("blue red", set(), 5)
        assert total == 1
        assert found[0].place == "1:00" and found[0].text == "red and blue"

    def test_a_page_with_only_some_of_the_words_is_passed_over(self) -> None:
        index = _index(
            ("only blue", [("0:00", "blue")]),
            ("only red", [("0:00", "red")]),
            ("all", [("0:00", "blue among others"), ("1:00", "red among others")]),
        )
        found, total = index.find("red blue", set(), 5)
        assert [passage.path for passage in found] == ["all"] and total == 1

    def test_nothing_is_found_without_a_word(self) -> None:
        index = _index(("a", [("", "text")]))
        assert index.find("?!", set(), 5) == ([], 0)
        assert index.find("", set(), 5) == ([], 0)

    def test_none_are_fetched_when_none_are_wanted(self) -> None:
        assert _index(("a", [("", "text")])).find("text", set(), 0) == ([], 1)

    def test_a_very_long_question_uses_its_first_words(self) -> None:
        index = _index(("a", [("", "one two three four five six seven")]))
        words = "one two three four five six seven " * 2
        assert index.find(words, set(), 5)[1] == 1
        said = " ".join(f"w{n}" for n in range(12))
        assert _index(("a", [("", said)])).find(f"{said} more", set(), 5)[1] == 1

    def test_a_title_is_one_line(self) -> None:
        index = PassageIndex()
        index.add("a", "\n Step 2\n", [("", "text")])
        assert index.find("text", set(), 5)[0][0].title == "Step 2"

    def test_a_long_passage_is_cut_around_the_words(self) -> None:
        text = " ".join(["filler"] * 300 + ["needle"] + ["filler"] * 300)
        found, _ = _index(("a", [("Page 1", text)])).find("needle", set(), 5)
        assert "needle" in found[0].text and len(found[0].text) < 600

    def test_it_stops_growing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(passages, "_MOST_TEXT", 10)
        index = _index(("a", [("", "eleven char")]))
        assert index.full

    @pytest.mark.parametrize(
        ("said", "found", "missing"),
        [
            ("农民用河水灌溉农田。", "灌溉", "灌水"),
            ("水を灌漑に使います。", "灌漑", "漑灌"),
            ("ดื่มน้ำสะอาดทุกวัน", "น้ำสะอาด", "น้ำทุก"),
            ("人工智能AI技术", "AI", "A"),
            ("साफ पानी पिएं", "पानी", "पान"),
            ("Pimp My Carroc\u0327a", "Carro\u00e7a", "Carro"),
        ],
    )
    def test_languages_that_write_words_differently(
        self, said: str, found: str, missing: str
    ) -> None:
        """Some put no space between words, others hang vowels on a letter."""
        index = _index(("a", [("0:01", said)]))
        assert index.find(missing, set(), 5) == ([], 0)
        passages_, total = index.find(found, set(), 5)
        assert total == 1 and passages_[0].text == normalize("NFC", said)

    def test_letters_alone_are_not_the_word(self) -> None:
        index = _index(("a", [("", "पे नी")]))
        assert index.find("पानी", set(), 5)[1] == 0

    def test_half_a_character_does_not_stop_it(self) -> None:
        index = _index(("a \ud83d", [("", "well \ud83d water")]))
        found, total = index.find("water \ud83d", set(), 5)
        assert total == 1 and "well ? water" == found[0].text

    def test_accents_do_not_matter(self) -> None:
        index = _index(("a", [("0:01", "Pimp My Carroça")]))
        assert index.find("carroca", set(), 5)[1] == 1
