"""Topics that look like commands, and which result comes first."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

from openzim_mcp.intent_parser import IntentParser
from openzim_mcp.library import subject_words
from openzim_mcp.simple_tools import SimpleToolsHandler
from openzim_mcp.zim.search import lead_with_a_title

from ._map_archive_helpers import write_zim
from .conftest_v2_fixtures import make_zim_ops

HTML = "text/html"


def _asked(query: str) -> str:
    """What is looked for, whichever way."""
    _, params, _ = IntentParser.parse_intent(query)
    return str(params.get("query") or params.get("topic") or params)


class TestATopicIsNotACommand:
    @pytest.mark.parametrize(
        "query",
        [
            "binary search tree",
            "google search engine",
            "search engine optimization",
            "search engine",
            "the search for extraterrestrial intelligence",
            "Man's Search for Meaning",
            "in search of lost time",
            "SQL query optimization",
            "strip search laws",
            "visual search in psychology",
            "search and rescue dogs",
            "search warrant requirements",
            "search tree",
            "search algorithms",
            "depth first search algorithm",
            "query language",
            "query optimization",
            "word search puzzles",
            "full text search in sqlite",
            "linear search vs binary search",
            "search party",
            "grid search hyperparameters",
            "job search advice",
            "hill climbing search",
            "guide to job search",
            "look and feel",
            "strategy: search trees",
            "section 8 housing",
            "section 8 housing in California",
            "Section 21 notice",
            "section 504 plan",
            "what is section 230",
        ],
    )
    def test_every_word_is_kept(self, query: str) -> None:
        kept = query.lower().removeprefix("what is ")
        assert _asked(query).lower() == kept


class TestACommandStillIs:
    @pytest.mark.parametrize(
        "query",
        [
            "search for cats",
            "search cats",
            "find cats",
            "please search for cats",
            "Can you please find cats?",
            "I want to find cats",
            "help me find cats",
            "look for cats",
            "could you please look for cats",
            "use the tool to search for cats",
            "let's search for cats",
            "let us search for cats",
            "now search for cats",
            "OK, search for cats",
            "query cats",
            "I need you to search for cats",
            "and then search for cats",
            "go search for cats",
            "just search cats",
            "try to find cats",
            "I'd like to search for cats",
            "we should look for cats",
            "do a search for cats",
            "run a quick search for cats",
            "perform a full text search for cats",
            "do a quick search on cats",
            "run a search about cats",
            "could you help find cats",
            "can u find cats",
            "who can find cats",
            "Claude, search for cats",
            "assistant: find cats",
            "hello, find cats",
            "hey there, search cats",
            "ok google search cats",
            "quickly search for cats",
            "quick search for cats",
            "thanks, now search for cats",
            "first, look for cats",
            "search: cats",
            "search for: cats",
            "- search for cats",
            "1. search for cats",
            "2) find cats",
            "* find cats",
            "(search for cats",
        ],
    )
    def test_only_what_is_wanted_is_kept(self, query: str) -> None:
        assert _asked(query).lower().rstrip("?") == "cats"

    @pytest.mark.parametrize(
        ("query", "intent", "params"),
        [
            ("list all zim files", "list_files", {}),
            ("show me all the archives", "list_files", {}),
            ("what archives are there?", "list_files", {}),
            ("which zim files are loaded", "list_files", {}),
            ("list the files available", "list_files", {}),
            ("what files do you have", "list_files", {}),
            ("which archives can I search?", "list_files", {}),
            ("which files are there", "list_files", {}),
            ("what archives do I have", "list_files", {}),
            ("list the namespaces", "list_namespaces", {}),
            ("show me all namespaces", "list_namespaces", {}),
            ("show homepage", "main_page", {}),
            ("show the front page", "main_page", {}),
            ("browse the A namespace", "browse", {"namespace": "A"}),
            ("list all articles in namespace C", "browse", {"namespace": "C"}),
            ("show contents of namespace C", "browse", {"namespace": "C"}),
            ("what articles are in namespace A", "browse", {"namespace": "A"}),
            ("walk the namespace A", "walk_namespace", {"namespace": "A"}),
            ("walk the A namespace", "walk_namespace", {"namespace": "A"}),
            ("show article Evolution", "get_article", {"entry_path": "evolution"}),
            ("show entry Evolution", "get_article", {"entry_path": "evolution"}),
        ],
    )
    def test_a_word_in_between(
        self, query: str, intent: str, params: Dict[str, str]
    ) -> None:
        assert IntentParser.parse_intent(query)[:2] == (intent, params)

    @pytest.mark.parametrize(
        "query",
        [
            "show articles about cats",
            "list all articles about cats",
            "find articles about cats",
            "find me information about cats",
            "find information on cats",
            "get me some info on cats",
            "list pages on cats",
        ],
    )
    def test_what_the_articles_are_about(self, query: str) -> None:
        assert _asked(query) == "cats"

    @pytest.mark.parametrize(
        "query",
        [
            "the archives of the Vatican",
            "show me the archive of Pontian Greek",
            "what is a front page",
            "contents of the stomach",
            "namespace collision",
            "information theory",
            "which files are ignored by git",
            "which files do I commit",
            "which files are needed for a python package",
            "what files are in a wheel",
            "what files do I need to commit",
            "which archives are kept in Rome",
        ],
    )
    def test_not_a_request_about_the_archive(self, query: str) -> None:
        intent = IntentParser.parse_intent(query)[0]
        assert intent not in {"list_files", "list_namespaces", "browse", "main_page"}

    def test_a_question_that_asks_to_find(self) -> None:
        assert _asked("how do I find the area of a circle") == "the area of a circle"
        assert _asked('find "World War II" articles') == "world war ii"

    @pytest.mark.parametrize(
        ("query", "intent", "params"),
        [
            ("section 3 of Berlin", "get_section", ("3", "berlin")),
            ("Berlin section 3", "get_section", ("3", "berlin")),
            ("section History of Berlin", "get_section", ("history", "berlin")),
            ("show section 3 in Berlin", "get_section", ("3", "berlin")),
        ],
    )
    def test_a_section_of_an_article(
        self, query: str, intent: str, params: tuple
    ) -> None:
        got, found, _ = IntentParser.parse_intent(query)
        assert (got, found["section_name"], found["entry_path"]) == (intent, *params)

    @pytest.mark.parametrize("query", ["structure Berlin", "sections of Berlin"])
    def test_the_sections_of_an_article(self, query: str) -> None:
        got, found, _ = IntentParser.parse_intent(query)
        assert (got, found["entry_path"]) == ("structure", "berlin")


class TestAskingAboutSomething:
    @pytest.mark.parametrize(
        "query",
        [
            "what do you know about cats",
            "what do you know about cats?",
            "do you have anything on cats",
            "Do you have any information about cats?",
            "any info on cats?",
            "I'd like to know about cats",
            "I would like to learn more about cats.",
            "i want to know everything about cats",
            "Please help me find information about cats.",
            "I need an article on cats",
            "get me the article on cats",
            "is there an article about cats",
            "do you have any articles about cats",
            "is there anything on cats",
            "can you tell me more about cats",
            "tell me something about cats",
            "give me some facts about cats",
            "I need to read up on cats",
            "hi, can u give me info on cats",
            "I'm curious about cats",
            "I am interested in cats",
            "find out about cats",
            "help me understand cats",
            "teach me about cats",
            "show me cats",
            "please show me cats",
        ],
    )
    def test_only_the_subject_is_looked_for(self, query: str) -> None:
        intent, params, _ = IntentParser.parse_intent(query)
        assert (intent, params.get("topic")) == ("tell_me_about", "cats")

    def test_the_subject_is_left_as_it_is(self) -> None:
        asked = _asked("any info on the war on drugs and what is known about it")
        assert asked == "the war on drugs and what is known about it"
        assert _asked("what do you know about how to read music") == "how to read music"

    @pytest.mark.parametrize(
        "query",
        [
            "what is on television",
            "the war on drugs",
            "how to get on Broadway",
            "all about Eve",
            "what about Bob",
            "much ado about nothing",
            "to have and have not",
            "information theory",
            "something wicked this way comes",
            "I know why the caged bird sings",
            "read only memory",
            "you only live twice",
        ],
    )
    def test_a_topic_that_begins_like_a_request(self, query: str) -> None:
        kept = query.lower().removeprefix("the ").removeprefix("what is ")
        assert _asked(query).lower().removeprefix("the ") == kept

    @pytest.mark.parametrize(
        ("query", "intent"),
        [
            ("find articles about cats", "search"),
            ("show me the links in cats", "links"),
            ("show me the table of contents of cats", "toc"),
            ("get me a summary of cats", "summary"),
            ("give me the structure of cats", "structure"),
            ("I want to search for cats", "search"),
        ],
    )
    def test_other_requests_are_still_those(self, query: str, intent: str) -> None:
        assert IntentParser.parse_intent(query)[0] == intent


def _write(folder: Path, name: str, pages: Dict[str, str]) -> None:
    rows = [
        (title.replace(" ", "_"), title, HTML, f"<h1>{title}</h1><p>{body}</p>")
        for title, body in pages.items()
    ]
    write_zim(folder / f"{name}.zim", rows, indexed=True)


class TestATitleIsATopic:
    PAGES = {
        "Brief Encounter": "A film of 1945.",
        "Contents insurance": "It covers what is in a home.",
        "Search and rescue": "Looking for people in distress.",
        "Section 230": "A law on what others post.",
        "Encounter": "A meeting.",
        "Berlin": "The capital of Germany.",
        "Life": "What plants and animals have.",
        "Meaning of life": "An old question of philosophy.",
        "The Meaning of Meaning": "A book of 1923.",
        "Meaning": "What a word stands for.",
        "Define the Great Line": "An album of 2006.",
        "Look": "To use the eyes.",
        "Tell Me About Tomorrow": "A play of 1954.",
        "Show Me Berlin": "A song.",
    }

    @pytest.mark.parametrize("several", [False, True])
    @pytest.mark.parametrize(
        ("query", "holds"),
        [
            ("brief encounter", "A film of 1945"),
            ("Contents insurance?", "what is in a home"),
            ("section 230", "what others post"),
            ("summary of Berlin", "The capital of Germany"),
            ("brief Berlin", "The capital of Germany"),
            ("what is the meaning of life", "An old question"),
            ("meaning of life?", "An old question"),
            ("The Meaning of Meaning", "A book of 1923"),
            ("Define the Great Line", "An album of 2006"),
            ("the meaning of encounter", "A meeting."),
            ("define look", "To use the eyes"),
            ("tell me about tomorrow", "A play of 1954"),
            ("Show me Berlin", "A song"),
            ("show me Encounter", "A meeting."),
            ("any info on Berlin?", "The capital of Germany"),
            ("look up Berlin", "The capital of Germany"),
            ("can you look up Berlin", "The capital of Germany"),
            ("Can you look up Berlin for me?", "The capital of Germany"),
            ("look into Berlin", "The capital of Germany"),
        ],
    )
    def test_the_page_is_shown(
        self, tmp_path: Path, query: str, holds: str, several: bool
    ) -> None:
        _write(tmp_path, "a", self.PAGES)
        if several:
            _write(tmp_path, "b", {"Other": "Nothing."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        answer = str(handler.handle_zim_query(query, None, {"compact": True}))
        assert holds in answer

    @pytest.mark.parametrize("query", ["search and rescue dogs", "search party news"])
    def test_every_word_is_searched_for(self, tmp_path: Path, query: str) -> None:
        _write(tmp_path, "a", {"Dogs": "And rescue dogs, a party, the news."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        answer = str(handler.handle_zim_query(query, None, {"compact": True}))
        assert f'"{query}"' in answer

    def test_a_dictionary_does_not_take_a_question_with_its_own_page(
        self, tmp_path: Path
    ) -> None:
        _write(tmp_path, "dictionary", {"life": "Noun. Being alive."})
        _write(tmp_path, "z", {"Meaning of life": "An old question."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        query = "what is the meaning of life?"
        answer = str(handler.handle_zim_query(query, None, {"compact": True}))
        assert "From `z.zim`" in answer and "An old question" in answer

    def test_only_the_archive_asked_counts(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"Encounter": "A meeting of two."})
        _write(tmp_path, "b", {"Brief Encounter": "A film."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        assert handler._names_a_page("brief encounter", str(tmp_path / "b.zim"))
        assert not handler._names_a_page("brief encounter", str(tmp_path / "a.zim"))

    def test_a_title_that_only_begins_so_is_not_it(self, tmp_path: Path) -> None:
        pages = {"Brief Encounter": "A film.", "Encounter": "A meeting of two."}
        _write(tmp_path, "a", pages)
        ops = make_zim_ops(str(tmp_path))
        handler = SimpleToolsHandler(ops)
        assert not handler._names_a_page("brief encount", None)
        assert handler._names_a_page("brief encounter", None)
        assert handler._names_a_page("brief encounter?", str(tmp_path / "a.zim"))
        assert not handler._names_a_page("encounter", None)
        assert not handler._names_a_page(" ".join(["brief"] * 9), None)

    def test_what_is_there_is_still_listed(self, tmp_path: Path) -> None:
        _write(tmp_path, "a", {"Main Page": "Welcome.", "List files": "ls."})
        handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
        answer = str(handler.handle_zim_query("list files", None, {"compact": True}))
        assert "`a.zim`" in answer


class TestTheFirstResult:
    @staticmethod
    def _order(query: str, *titles: str) -> List[str]:
        rows: List[Dict[str, Any]] = [{"path": t, "title": t} for t in titles]
        return [row["title"] for row in lead_with_a_title(rows, query)]

    def test_a_title_that_says_it_goes_first(self) -> None:
        assert self._order(
            "how do I renew my passport",
            "Renewable energy",
            "Renew a licence",
            "Renew a passport",
        ) == ["Renew a passport", "Renewable energy", "Renew a licence"]

    def test_the_first_stays_when_it_says_any_of_it(self) -> None:
        kept = ("Passport", "Renew a passport")
        assert self._order("renew my passport", *kept) == list(kept)

    def test_and_when_no_other_says_half_of_it(self) -> None:
        kept = ("Alexander Bell", "Telephone")
        assert self._order("inventor of the first telephone", *kept) == list(kept)

    def test_of_equals_the_archive_decides(self) -> None:
        assert self._order("beaches in Croatia", "Neum", "Croatia", "Croatia (east)")[
            :2
        ] == ["Croatia", "Neum"]

    def test_of_equals_the_one_that_says_little_else(self) -> None:
        titles = ("Digital divide", "Internet protocol suite", "Internet")
        assert self._order("history of the internet", *titles)[0] == "Internet"

    def test_a_numeral_is_a_number(self) -> None:
        assert subject_words("World War II") == subject_words("world war 2")
        assert (
            self._order("world war 2 end", "Enmity", "The world war", "World War II")[0]
            == "World War II"
        )

    def test_one_word_is_left_to_the_archive(self) -> None:
        kept = ("Ethnoepistemology", "Feminist epistemology")
        assert self._order("epistemology", *kept) == list(kept)

    def test_nothing_to_order(self) -> None:
        assert lead_with_a_title([], "brown cats") == []
        assert self._order("???", "One", "Two") == ["One", "Two"]

    def test_only_the_first_page_is_touched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path, "a", {f"Cat {n}": "Brown cats." for n in range(6)})
        asked: List[str] = []

        def lead(rows: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
            asked.append(query)
            return rows

        monkeypatch.setattr("openzim_mcp.zim.search.lead_with_a_title", lead)
        ops = make_zim_ops(str(tmp_path))
        ops.search_zim_file_data(str(tmp_path / "a.zim"), "brown cats", 2, 2)
        assert asked == []
        ops.search_zim_file_data(str(tmp_path / "a.zim"), "brown cats", 2, 0)
        assert asked == ["brown cats"]

    def test_in_an_archive(self, tmp_path: Path) -> None:
        text = "Renewable energy, renewable energy. Renew. Passport. " * 5
        _write(
            tmp_path,
            "a",
            {
                "Renewable energy": text,
                "How to renew a passport": "Renew a passport. " + "Words of it. " * 99,
            },
        )
        ops = make_zim_ops(str(tmp_path))
        path = str(tmp_path / "a.zim")
        found = ops.search_zim_file_data(path, "how do I renew my passport", 5, 0)
        assert [row["title"] for row in found["results"]] == [
            "How to renew a passport",
            "Renewable energy",
        ]
        text_form = ops.search_zim_file(path, "how do I renew my passport", 5, 0)
        assert text_form.index("## 1. How to renew") < text_form.index("Renewable")
