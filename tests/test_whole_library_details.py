"""The parts of choosing an archive, one at a time."""

from __future__ import annotations

import math
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from libzim.writer import Creator, Hint

from openzim_mcp.library import (
    About,
    Fit,
    Fits,
    Page,
    clear_winner,
    closest,
    fit,
    introduction,
    meaning_asked,
    subject_words,
    term_asked,
)
from openzim_mcp.library_routing import (
    Choice,
    _within,
    ask_for_the_term,
    ask_instead,
)
from openzim_mcp.map_questions import NamedPlace
from openzim_mcp.passages import Passage
from openzim_mcp.simple_tools import SimpleToolsHandler, _server_advice
from openzim_mcp.zim.maps import _Bounds, _is_surely
from openzim_mcp.zim_operations import ZimOperations

from ._map_archive_helpers import _Item, write_zim
from .conftest_v2_fixtures import make_zim_ops
from .test_map_view import HTML, _town

PLAIN = About(frozenset(), 1000)


def _pages(*titles: str) -> List[Page]:
    return [Page(title.replace(" ", "_"), title) for title in titles]


def _score(query: str, *titles: str, about: About = PLAIN, matches: int = 1) -> float:
    meaning = meaning_asked(query)
    found = fit("a", query, about, _pages(*titles), matches, meaning=meaning)
    assert found
    return found.score


def _write(folder: Path, name: str, pages: Dict[str, str], **titles: str) -> str:
    rows = [
        (path, titles.get(path, path.replace("_", " ")), HTML, f"<p>{body}</p>")
        for path, body in pages.items()
    ]
    return str(write_zim(folder / f"{name}.zim", rows, indexed=True))


class TestTheScore:
    def test_a_title_that_says_more_of_it_wins(self) -> None:
        assert _score("red wine stain", "Red wine stain") > _score(
            "red wine stain", "Red wine"
        )
        assert _score("red wine", "Red wine") > _score(
            "red wine", "Red wine, white wine and other drinks of old"
        )

    def test_what_is_in_every_title_does_not_count_against_one(self) -> None:
        names = ("Pizza | Based", "Soup | Based", "Bread | Based", "Cake | Based")
        assert _score("pizza", *names) == _score("pizza", "Pizza")
        # With three pages, that they share a word may be chance.
        assert _score("pizza", *names[:3]) < _score("pizza", "Pizza")

    def test_more_pages_on_it_count_a_little(self) -> None:
        few, many = _score("asthma", "Asthma"), _score("asthma", "Asthma", matches=500)
        assert few < many < few + 0.5

    def test_what_the_archive_is_about_counts(self) -> None:
        about = About(frozenset({"python", "doc"}), 1000)
        assert _score("python loops", "For", about=about) > 0.4
        assert _score("python loops", "For") < 0.1

    def test_a_dictionary_is_for_meanings(self) -> None:
        words = About(frozenset(), 1000, dictionary=True)
        assert _score("define red", "red", about=words) > _score("define red", "red")
        assert _score("red", "red", about=words) < _score("red", "red")

    def test_a_map_has_only_names(self) -> None:
        atlas = About(frozenset(), 1000, is_map=True)
        assert _score("Sliema", "Sliema", about=atlas) < _score("Sliema", "Sliema")

    def test_nothing_asked_or_nothing_found(self) -> None:
        assert fit("a", "???", PLAIN, _pages("One"), 1) is None
        assert fit("a", "one", PLAIN, [], 0) is None

    def test_the_pages_shown(self) -> None:
        pages = _pages("Red", "Red one", "Red two", "Red three")
        found = fit("a", "red", PLAIN, [Page("Red", "red", True), *pages], 1)
        assert found and [page.title for page in found.pages] == [
            "Red",
            "Red one",
            "Red two",
        ]


class TestTheWords:
    @pytest.mark.parametrize(
        ("one", "other", "same"),
        [
            ("running", "run", True),
            ("telling", "tell", True),
            ("stopped", "stop", True),
            ("cafés", "café", False),
            ("glass", "glas", False),
        ],
    )
    def test_endings(self, one: str, other: str, same: bool) -> None:
        assert (subject_words(one) == subject_words(other)) is same

    @pytest.mark.parametrize(
        ("query", "term"),
        [
            ('define "red herring"', "red herring"),
            ("What is the meaning of “herring”?", "herring"),
            ("definition of the best way to cook rice at home", None),
            ("synonyms", None),
        ],
    )
    def test_the_term(self, query: str, term: Optional[str]) -> None:
        assert term_asked(query) == term

    def test_a_term_is_looked_up_as_it_is(self) -> None:
        params: Dict[str, Any] = {"topic": "red meaning", "decomposition_hint": {}}
        ask_for_the_term("meaning of red", "tell_me_about", params)
        assert params == {"topic": "red"}
        params = {"entry_path": "red"}
        ask_for_the_term("define red", "summary", params)
        assert params == {"entry_path": "red"}

    def test_only_its_name_is_left_out(self, tmp_path: Path) -> None:
        """A forum on invented languages has nothing on who invented radio."""
        rows = [("p", "Radio plays", HTML, "<p>Radio.</p>")]
        about = {"Title": "Forum", "Description": "Invented languages"}
        write_zim(tmp_path / "a.zim", rows, indexed=True, metadata=about)
        ops = make_zim_ops(str(tmp_path))
        assert ops.fitting_archives("invented radio") == []
        found = ops.fitting_archives("forum radio")
        assert found[0].instead == "radio"

    def test_what_the_archive_has_it_under(self) -> None:
        params: Dict[str, Any] = {"topic": "Berlin guide", "decomposition_hint": {}}
        ask_instead(Choice("a"), "tell_me_about", params)
        assert params["topic"] == "Berlin guide" and "decomposition_hint" in params
        ask_instead(Choice("a", instead="Berlin"), "tell_me_about", params)
        assert params == {"topic": "Berlin"}


class TestTheWording:
    def test_no_more_than_three_others(self) -> None:
        fits = Fits(Fit(f"/z/{name}.zim", 2.0, whole=True) for name in "abcdef")
        text = introduction("/z/a.zim", fits, [found.archive for found in fits])
        assert "`d.zim`" in text and "e.zim" not in text

    def test_a_very_long_address_is_left_out(self) -> None:
        page = Page("x" * 101, "Long")
        fits = Fits([Fit("/z/a.zim", 2.0), Fit("/z/b.zim", 2.0, (page,))])
        text = introduction("/z/a.zim", fits, ["/z/a.zim", "/z/b.zim"])
        assert "`b.zim`:" in text and "xxx" not in text

    def test_what_has_no_page_is_not_among_the_closest(self) -> None:
        fits = Fits([Fit("/z/a.zim", 0.2, (Page("P", "P"),)), Fit("/z/map.zim", 0.1)])
        text = closest(fits, ["/z/a.zim", "/z/map.zim"])
        assert "a.zim" in text and "map.zim" not in text


class TestTheMap:
    @pytest.fixture
    def asked(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        """A library with one map, and the calls that ask whether it knows."""
        _town(tmp_path)
        _write(tmp_path, "talk", {"Elsewhere": "Elsewhere is a town. Cafes near it."})
        ops = make_zim_ops(str(tmp_path))
        calls: List[bool] = []

        def knows(*_: Any, wait: bool) -> Optional[List[str]]:
            calls.append(wait)
            return [] if wait else None

        monkeypatch.setattr(ops, "map_knows", knows)
        return ops, calls

    def test_it_is_waited_for_when_only_it_can_tell(self, asked: Any) -> None:
        ops, calls = asked
        fits = ops.fitting_archives("cafes near Elsewhere")
        assert calls == [False, True]
        assert [Path(found.archive).stem for found in fits][0] == "maps_en_town"

    @pytest.mark.parametrize("query", ["where is Elsewhere", "way to Elsewhere"])
    def test_and_not_otherwise(self, asked: Any, query: str) -> None:
        ops, calls = asked
        ops.fitting_archives(query)
        assert calls == [False]

    def test_and_when_nothing_else_has_anything(self, asked: Any) -> None:
        ops, calls = asked
        assert ops.fitting_archives("stories near Elsewhere")
        assert calls == [False, True]

    @pytest.mark.parametrize("name", ["europe_travel", "wikivoyage_en_europe"])
    def test_a_travel_guide_tells_the_way_before_others(
        self, tmp_path: Path, name: str
    ) -> None:
        many = {f"Page_{n}": "Filler." for n in range(30)}
        big = _write(tmp_path, "encyclopedia", {"Rome": "A city.", **many})
        guide = _write(tmp_path, name, {"Rome": "Take the train."})
        ops = make_zim_ops(str(tmp_path))
        assert [f.archive for f in ops.archives_with("Rome")] == [big, guide]
        found = ops.archives_with("Rome", travel=True)
        assert [f.archive for f in found] == [guide, big]

    def test_each_place_and_coordinates_have_to_be_on_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _town(tmp_path)
        around = _Bounds(14.0, 46.0, 16.0, 47.0)
        monkeypatch.setattr("openzim_mcp.zim.maps._map_bounds", lambda _: around)
        ops = make_zim_ops(str(tmp_path))
        for query, there in (
            ("directions from West to North", True),
            ("directions from Atlantis to North", False),
            ("directions from North to Atlantis", False),
            ("cafes near 46.5, 15.0", True),
            ("cafes near 10.0, 15.0", False),
        ):
            assert bool(ops.fitting_archives(query)) is there, query

    @pytest.mark.parametrize(
        ("query", "first"),
        [
            # A butcher called London is not the London that was meant.
            ("how to get from London to North", "guide"),
            ("cafes near London", "guide"),
            ("hotels in the london", "guide"),
            ("how far is London from West", "guide"),
            # Nothing else has a page called that.
            ("cafes near Paris", "maps_en_town"),
            # Its own towns, a name of several words, and a kind of place.
            ("cafes near West", "maps_en_town"),
            ("cafes near Golden Lion", "maps_en_town"),
            ("cafes near the airport", "maps_en_town"),
        ],
    )
    @pytest.mark.parametrize("ready", [True, False])
    def test_a_page_goes_before_a_label_that_only_sounds_like_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        query: str,
        first: str,
        ready: bool,
    ) -> None:
        _town(tmp_path)
        titles = ("London", "West", "Golden Lion", "Airport", "North")
        _write(tmp_path, "guide", {title: f"{title}. A cafe." for title in titles})
        kinds = {"West": "town", "North": "town"}
        labels = ["London", "Paris Street", "Golden Lion", "Airport Inn", *kinds]

        def places(_: Any, __: Any, name: str, lookup: Any) -> List[NamedPlace]:
            if not (ready or lookup.wait()):
                return []
            name = name.removeprefix("the ").casefold()
            return [
                NamedPlace(label, kinds.get(label, "butcher"), 46.0, 15.0)
                for label in labels
                if label.casefold().startswith(name)
            ]

        monkeypatch.setattr("openzim_mcp.zim.maps._find_places", places)
        fits = make_zim_ops(str(tmp_path)).fitting_archives(query)
        names = [Path(found.archive).stem for found in fits]
        assert names[0] == first
        assert clear_winner(fits) or first == "guide"
        if ready or "near" in query:
            assert "maps_en_town" in names

    def test_who_has_the_place_the_map_only_has_a_shop_for(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _town(tmp_path, indexed=True)
        many = {f"Page_{n}": "Filler." for n in range(30)}
        _write(tmp_path, "encyclopedia", {"London": "Cafes near a river.", **many})
        _write(tmp_path, "wikivoyage_en_europe", {"London": "Take the train."})
        ops = make_zim_ops(str(tmp_path))
        monkeypatch.setattr(ops, "map_knows", lambda *_, **__: ["London"])
        first, second, last = ops.fitting_archives("cafes near London")
        assert Path(first.archive).stem == "wikivoyage_en_europe"
        assert Path(second.archive).stem == "encyclopedia"
        assert Path(last.archive).stem == "maps_en_town" and not last.whole
        # Its own page of that name is no reason to look elsewhere.
        monkeypatch.setattr(ops, "map_knows", lambda *_, **__: ["West"])
        (found,) = ops.fitting_archives("cafes near West")
        assert Path(found.archive).stem == "maps_en_town" and found.whole
        assert not found.instead

    def test_a_map_across_the_date_line(self) -> None:
        fiji = _Bounds(175.0, -21.0, 184.0, -12.0)
        assert fiji.cover(-17.0, 178.0) and fiji.cover(-17.0, -179.0)
        assert not fiji.cover(-17.0, 170.0) and not fiji.cover(5.0, 178.0)


def test_what_somebody_who_names_a_place_has_in_mind() -> None:
    aquarium = [NamedPlace("National Aquarium", "aquarium", 46.0, 15.0)]
    assert _is_surely("the aquarium", aquarium)
    assert not _is_surely("aquarium", aquarium)
    butcher = [NamedPlace("London", "butcher shop", 46.0, 15.0)]
    assert not _is_surely("London", butcher)
    assert not _is_surely("the london", butcher)


class TestTheSearch:
    def test_talks_and_documents_count_once_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path, "a", {"One": "Nothing."})
        ops = make_zim_ops(str(tmp_path))
        assert ops.fitting_archives("sand filter") == []

        class Read:
            def find(self, *_: Any) -> Tuple[List[Passage], int]:
                return [Passage("doc.pdf", "Sand filter", "page 2", "…")], 40

        def get(*_: Any, start: bool = True) -> Any:
            assert not start
            return Read()

        monkeypatch.setattr(ops._passage_indexes, "get", get)
        found = ops.fitting_archives("sand filter")[0]
        assert found.pages[0].path == "doc.pdf" and found.whole
        # 40 matches in an archive of one article: as common as can be.
        size = 0.02 * math.log1p(1)
        assert found.score == pytest.approx(2.4 + size)

    def test_another_name_leads_to_the_page(self, tmp_path: Path) -> None:
        source = tmp_path / "source"
        source.mkdir()
        _write(source, "a", {"United_States": "A country."})
        with Creator(tmp_path / "b.zim").config_indexing(True, "eng") as creator:
            creator.add_item(
                _Item("United_States", "United States", HTML, "<p>A country.</p>")
            )
            creator.add_redirection(
                "USA", "USA", "United_States", {Hint.FRONT_ARTICLE: True}
            )
            creator.set_mainpath("United_States")
        ops = make_zim_ops(str(tmp_path))
        found = [f for f in ops.archives_with("usa") if f.archive.endswith("b.zim")]
        assert found and found[0].pages[0] == Page("United_States", "USA", True)

    def test_by_name(self, tmp_path: Path) -> None:
        small = _write(tmp_path, "small", {"Berlin": "Small."})
        many = {f"Page_{n}": "Filler." for n in range(30)}
        large = _write(tmp_path, "large", {"Berlin": "Large.", **many})
        other = _write(
            tmp_path, "other", {"b1": "By title.", "w_x": "x"}, b1="Berlin", w_x="Y"
        )
        ops = make_zim_ops(str(tmp_path))
        # At that address first, then the larger archive.
        assert [f.archive for f in ops.archives_with("Berlin")] == [large, small, other]
        assert [f.archive for f in ops.archives_with("w x")] == [other]
        assert ops.archives_with("Berl") == []
        assert len(ops.archives_with("Berl", begins=True)) == 3

    def test_a_dictionary_comes_last_for_a_page(self, tmp_path: Path) -> None:
        """It has its words in small letters, as people type them."""
        many = {f"word_{n}": "Filler." for n in range(30)}
        words = _write(tmp_path, "dictionary_en", {"diabetes": "Noun.", **many})
        pages = _write(tmp_path, "medicine", {"Diabetes": "A disease."})
        ops = make_zim_ops(str(tmp_path))
        for name in ("diabetes", "Diabetes"):
            assert [f.archive for f in ops.archives_with(name)] == [pages, words]
        assert [f.archive for f in ops.archives_with("word_3")] == [words]

    def test_a_path_leads_to_where_it_is_from(self, tmp_path: Path) -> None:
        """Even when another archive has a page with that title."""
        pages = {"Berlin_Wall": "A wall.", **{f"p{n}": "Filler." for n in range(9)}}
        words = _write(tmp_path, "dictionary", {"Berlin_Wall": "Noun."})
        source = tmp_path / "titled"
        source.mkdir()
        wall = [("x/1", "Berlin Wall", HTML, "<p>It fell.</p>")]
        filler = [(path, path, HTML, "<p>Filler.</p>") for path in list(pages)[1:]]
        titled = str(write_zim(source / "b.zim", wall + filler, indexed=True))
        ops = make_zim_ops(str(tmp_path))
        by_path = [found.archive for found in ops.archives_with("Berlin_Wall")]
        assert by_path == [words, titled]
        assert [f.archive for f in ops.archives_with("Berlin Wall")] == [titled, words]

    def test_a_name_without_letters(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"!!!": "A band."})
        assert make_zim_ops(str(tmp_path)).archives_with("!!!") == []

    def test_an_archive_is_described_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import openzim_mcp.zim.library as library

        path = _write(tmp_path, "a", {"One": "One."})
        ops, read = make_zim_ops(str(tmp_path)), []
        real = library._about
        monkeypatch.setattr(
            library, "_about", lambda *args: read.append(1) or real(*args)
        )
        assert "1 pages" in ops.describe_library()
        ops.fitting_archives("one")
        assert len(read) == 1
        # And again when the file is another one.
        source = tmp_path / "new"
        source.mkdir()
        new = _write(source, "a", {"One": "One.", "Two": "Two."})
        shutil.move(new, path)
        assert "2 pages" in ops.describe_library()


class TestTheListOfArchives:
    LINES = "\n".join(f"- `archive_{n}.zim`: Talks on many things" for n in range(12))

    @pytest.mark.parametrize("room", range(40, 400, 7))
    def test_it_keeps_to_its_room(self, room: int) -> None:
        shown = _within(self.LINES, room)
        assert len(shown) <= room
        left = re.search(r"- and (\d+) more$", shown)
        assert shown.count(".zim`") + (int(left[1]) if left else 0) == 12

    def test_all_of_it_when_there_is_room(self) -> None:
        assert _within(self.LINES, len(self.LINES)) == self.LINES
        names = self.LINES.replace(": Talks on many things", "")
        assert _within(self.LINES, len(names)) == names


class TestTheHandler:
    def test_underscores_in_a_search_are_spaces(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"Berlin_Wall": "The wall fell in November 1989."})
        _write(tmp_path, "b", {"Other": "Nothing."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        query = "search for Berlin_Wall November"
        answer = str(handler.handle_zim_query(query, None, {"compact": True}))
        assert "From `a.zim`" in answer and 'for "Berlin Wall November"' in answer

    def test_a_page_is_found_by_the_path_an_answer_gave(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"ch_7": "What they do."}, ch_7="Kidneys")
        _write(tmp_path, "b", {"Other": "Nothing."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        query = "tell me about ch_7"
        answer = str(handler.handle_zim_query(query, None, {"compact": True}))
        assert "From `a.zim`" in answer

    def test_a_long_name_is_not_repeated_in_full(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"One": "Nothing."})
        _write(tmp_path, "b", {"Other": "Nothing."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        query = f"get article {'zorbo ' * 60}"
        answer = str(handler.handle_zim_query(query, None, {"compact": True}))
        assert "has a page called" in answer and answer.count("zorbo") < 40

    @staticmethod
    def _handler(folder: Path) -> Tuple[SimpleToolsHandler, ZimOperations]:
        ops = make_zim_ops(str(folder))
        return SimpleToolsHandler(ops), ops

    @staticmethod
    def _ask(handler: SimpleToolsHandler, query: str, **options: Any) -> str:
        path = options.pop("zim_file_path", None)
        return str(handler.handle_zim_query(query, path, {"compact": True, **options}))

    def test_no_archive_at_all(self, tmp_path: Path) -> None:
        handler, _ = self._handler(tmp_path)
        assert "No ZIM archives are loaded" in self._ask(handler, "Berlin")

    def test_a_single_one(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"Red_herring": "A false trail."})
        handler, _ = self._handler(tmp_path)
        assert self._ask(handler, "list available ZIM files").startswith("1 archive:")
        answer = self._ask(handler, "define red herring")
        assert "A false trail" in answer and "best match" not in answer

    def test_a_cursor_from_an_archive_that_is_gone(self, tmp_path: Path) -> None:
        for name in "ab":
            _write(tmp_path, name, {"One": "One."})
        handler, _ = self._handler(tmp_path)
        gone = {"_cursor_ai": "gone"}
        assert handler._choose_archive("one", "search", {"query": "one"}, gone) is None

    def test_a_name_has_to_be_that_of_a_page(self, tmp_path: Path) -> None:
        for name in "ab":
            _write(tmp_path, name, {"Berlin": "The capital of Germany."})
        handler, _ = self._handler(tmp_path)
        asked = self._ask(handler, "summary of capital Germany")
        assert "None of the 2 archives has a page called" in asked

    def test_only_what_an_archive_says_is_fenced(self, tmp_path: Path) -> None:
        for name in "ab":
            _write(tmp_path, name, {"Berlin": "The capital of Germany."})
        handler, _ = self._handler(tmp_path)
        fence = "<retrieved_archive_content>"
        assert fence not in self._ask(handler, "xylophone quartet")

    def test_a_page_named_before_advice_is_fenced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in "ab":
            _write(tmp_path, name, {"Berlin": "The capital of Germany."})
        handler, _ = self._handler(tmp_path)
        advice = {"tell_me_about": lambda *_: _server_advice("Try again.")}
        monkeypatch.setattr(handler, "_INTENT_HANDLERS", advice)
        answer = self._ask(handler, "Berlin")
        assert "Try again." in answer and "(`Berlin`)" in answer
        assert answer.startswith("<retrieved_archive_content>")
        path = str(tmp_path / "a.zim")
        assert self._ask(handler, "Berlin", zim_file_path=path)[:4] == "Try "

    @pytest.mark.parametrize("budget", [900, 2000])
    def test_the_whole_answer_keeps_to_its_size(
        self, tmp_path: Path, budget: int
    ) -> None:
        body = "The capital of Germany is a large city. " * 200
        for name in "abc":
            _write(tmp_path, name, {"Berlin": body})
        handler, _ = self._handler(tmp_path)
        answer = self._ask(handler, "Berlin", compact_budget=budget)
        assert "From `" in answer and len(answer) <= budget
