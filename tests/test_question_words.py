"""A question must find the page it asks about.

The full-text index wants every word of a search on the page. Ask "how do I
read a csv file" and a page has to contain "how", "do" and "I" as well as
"csv": on the Python documentation that dropped the ``csv`` page and led with
the table of contents, while "read csv file" put it first. So the words that
only make the sentence a question are left out before the index sees them.
"""

from __future__ import annotations

from itertools import product
from pathlib import Path
from typing import Any, Dict, List

import pytest
from libzim.writer import Creator

from openzim_mcp.library import subject_words
from openzim_mcp.question_words import names_in, search_words
from openzim_mcp.zim_operations import zim_archive
from tests.conftest_v2_fixtures import _HtmlItem, make_zim_ops

_QUESTION = "how do I read a csv file"

# The page that answers never says "how", "do" or "I"; two others say it all.
_PAGES = {
    "library/csv": ("csv", "Read and write csv files. " * 12),
    "library/json": ("json", "Encode and decode json files. " * 12),
    "contents": ("Contents", "How do I read this? A csv file, any file. " + "x " * 90),
    "faq": ("Questions", "What do I do? How is a csv file read? " + "y " * 90),
    # A name that reads like a question, among pages that share its one noun.
    "song": ("What Is Love", "What is love? A song. " + "z " * 120),
    "love/1": ("Love", "Love. " * 40),
    "love/2": ("Courtly love", "Love in the courts, love. " * 30),
}


@pytest.fixture(scope="module")
def docs_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("question-words") / "docs.zim"
    with Creator(out).config_indexing(True, "eng") as creator:
        for path, (title, text) in _PAGES.items():
            html = f"<html><body><h1>{title}</h1><p>{text}</p></body></html>"
            creator.add_item(_HtmlItem(path, title, html))
        creator.set_mainpath("contents")
    return out


def _paths(page: Dict[str, Any]) -> List[str]:
    return [row["path"] for row in page["results"]]


@pytest.mark.parametrize(
    ("asked", "words"),
    [
        ("how do I read a csv file", "read csv file"),
        ("How do I read a CSV file?", "read CSV file?"),
        ("HOW DO I READ A CSV FILE", "READ CSV FILE"),
        ("what is diabetes", "diabetes"),
        ("who invented the telephone", "invented telephone"),
        ("why did the dinosaurs die out", "dinosaurs die out"),
        ("is it safe to drink the water", "it safe to drink water"),
        ("does god exist", "god exist"),
        ("is there a talk about coral", "talk about coral"),
        ("Are there any fish in it?", "any fish in it?"),
        ("there there", "there there"),
        ("where there is smoke", "there smoke"),
        ("can I freeze bread", "freeze bread"),
        ("what's the best time to visit", "best time to visit"),
        ("why doesn’t my bread rise", "bread rise"),
        ("how do I make my own pizza dough", "make pizza dough"),
        ("why can't I sleep", "sleep"),
        ("won't bread go stale", "bread go stale"),
        ("what's photosynthesis", "photosynthesis"),
    ],
)
def test_a_question_is_searched_by_what_it_is_about(asked: str, words: str) -> None:
    assert search_words(asked) == words


@pytest.mark.parametrize(
    ("asked", "words"),
    [
        ("how does the heart work", "heart"),
        ("how do magnets work?", "magnets"),
        ("what does the spread operator do", "spread operator"),
        ("what does ubiquitous mean", "ubiquitous"),
        ("what does the treaty say", "treaty"),
        # Only the closing verb of that kind of question.
        ("how do I find work", "find work"),
        ("what is a mean", "mean"),
    ],
)
def test_the_verb_that_closes_a_question_is_left_out(asked: str, words: str) -> None:
    assert search_words(asked) == words


@pytest.mark.parametrize(
    ("asked", "words"),
    [
        # The page gives a figure. It seldom says "tall", "far" or "many".
        ("how tall is mount everest", "mount everest"),
        ("how far can a flea jump", "flea jump"),
        ("how many legs does a spider have", "legs spider"),
        ("how much sleep do I need", "sleep need"),
        # Not a measure here, but part of what is asked about.
        ("how deep learning finds patterns", "deep learning finds patterns"),
        ("why is the hot spring blue", "hot spring blue"),
        ("why are there so many beetles", "there so many beetles"),
    ],
)
def test_the_measure_in_how_much_is_left_out(asked: str, words: str) -> None:
    assert search_words(asked) == words


@pytest.mark.parametrize(
    "query",
    [
        "read csv file",
        "history of the Roman Empire",
        "symptoms of a heart attack",
        "the who",
        "to be or not to be",
        "my chemical romance",
        "a beautiful mind",
        # First words that are also names.
        "will smith movies",
        "can opener designs",
        "WHO guidelines on malaria",
        "IS attacks in Europe",
        # Too short to hold a question and something to look up.
        "how to",
        "who",
        "",
        "   ",
    ],
)
def test_anything_else_is_searched_as_written(query: str) -> None:
    assert search_words(query) == query


@pytest.mark.parametrize(
    ("asked", "words"),
    [
        # A small word straight after an article is being named, not used.
        ("who are the who", "who"),
        ("what does the is operator do", "is operator"),
        ("what is a will", "will"),
        # Words that carry the question in code are kept.
        ("how do I use a for loop", "use for loop"),
        ("what does the with statement do", "with statement"),
        ("how do I use this in a callback", "use this in callback"),
        # Capitals mark a name: the country, the health body.
        ("what does the US export", "US export"),
        ("what does WHO recommend", "WHO recommend"),
        ("what does vitamin A do", "vitamin A"),
        # "I" is a numeral here, and "own" the thing being asked.
        ("when did world war I start", "world war I start"),
        ("who would own a zoo", "own zoo"),
    ],
)
def test_a_small_word_that_is_the_subject_stays(asked: str, words: str) -> None:
    assert search_words(asked) == words


@pytest.mark.parametrize("query", ["what is it", "who am i", "how are you", "why me"])
def test_a_question_never_becomes_an_empty_search(query: str) -> None:
    assert search_words(query).strip()


def test_no_mix_of_small_words_breaks_it() -> None:
    """Every short text made of the words the rules look at gives a search."""
    parts = "what's how can't do work I the own much big ? ' csv".split()
    for size in (1, 2, 3, 4):
        for mix in product(parts, repeat=size):
            assert search_words(" ".join(mix)).strip()


def test_a_long_run_of_small_words_is_quick() -> None:
    """Whatever a client sends is read once, not once per word."""
    query = "how do " + "the a my own " * 20_000
    assert search_words(query)


class TestSearchingARealIndex:
    def test_full_text_search_finds_the_page(self, docs_zim: Path) -> None:
        ops = make_zim_ops(str(docs_zim.parent))
        page = ops.search_zim_file_data(str(docs_zim), _QUESTION, limit=5)
        assert _paths(page)[0] == "library/csv"
        assert page["query"] == _QUESTION, "the caller sees their own question"

    def test_filtered_search_finds_the_page(self, docs_zim: Path) -> None:
        ops = make_zim_ops(str(docs_zim.parent))
        page = ops.search_with_filters_data(
            str(docs_zim), _QUESTION, content_type="text/html", limit=5
        )
        assert _paths(page)[0] == "library/csv"

    def test_filtered_search_as_text_finds_the_page(self, docs_zim: Path) -> None:
        ops = make_zim_ops(str(docs_zim.parent))
        text = ops.search_with_filters(
            str(docs_zim), _QUESTION, content_type="text/html", limit=5
        )
        assert "library/csv" in text
        assert f'"{_QUESTION}"' in text

    def test_an_answer_with_citations_draws_on_the_page(self, docs_zim: Path) -> None:
        ops = make_zim_ops(str(docs_zim.parent))
        with zim_archive(docs_zim) as archive:
            hits = ops.search_top_k(archive, _QUESTION, k=3)
        assert hits[0]["path"] == "library/csv"

    @pytest.mark.parametrize("asked", ["What Is Love", "what is love?"])
    def test_a_title_that_reads_like_a_question_is_found_as_written(
        self, docs_zim: Path, asked: str
    ) -> None:
        """Songs and films are named like this. "love" alone finds others first."""
        ops = make_zim_ops(str(docs_zim.parent))
        assert _paths(ops.search_zim_file_data(str(docs_zim), "love"))[0] != "song"
        page = ops.search_zim_file_data(str(docs_zim), asked, limit=5)
        assert _paths(page)[0] == "song"

    def test_a_title_index_that_cannot_be_read_does_not_stop_the_search(
        self, docs_zim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_archive: Any) -> None:
            raise RuntimeError("no title index")

        monkeypatch.setattr("openzim_mcp.zim_operations.SuggestionSearcher", broken)
        ops = make_zim_ops(str(docs_zim.parent))
        page = ops.search_zim_file_data(str(docs_zim), _QUESTION, limit=5)
        assert _paths(page)[0] == "library/csv"

    def test_paging_a_question_repeats_and_skips_nothing(self, docs_zim: Path) -> None:
        ops = make_zim_ops(str(docs_zim.parent))
        whole = _paths(ops.search_zim_file_data(str(docs_zim), _QUESTION, limit=5))
        one_by_one = [
            path
            for offset in range(len(whole))
            for path in _paths(
                ops.search_zim_file_data(
                    str(docs_zim), _QUESTION, limit=1, offset=offset
                )
            )
        ]
        assert len(whole) == 3
        assert one_by_one == whole

    def test_a_question_that_misses_is_not_called_relevant(
        self, docs_zim: Path
    ) -> None:
        """``how`` in a page's name says nothing about the subject."""
        from openzim_mcp.zim.search import _all_results_weakly_match

        rows = [{"path": "howto/logging", "title": "How to log"}]
        assert _all_results_weakly_match(rows, "how do I read a csv file")
        assert not _all_results_weakly_match(rows, "how do I start logging")


class TestSmallWordsThatAreNames:
    @pytest.mark.parametrize(
        ("query", "words"),
        [
            ("when was Will Rogers born", "Will Rogers born"),
            ("who played Doctor Who", "played Doctor Who"),
            ("who played doctor who", "played doctor who"),
            ('who sang "Let It Be"', 'sang "Let It Be"'),
            ("who sang “What Is Love”?", "sang “What Is Love”?"),
            ("who wrote 'As You Like It'", "wrote 'As You Like It'"),
            ("what is vitamin a", "vitamin a"),
            ("what is hepatitis a?", "hepatitis a?"),
            ("what causes vitamin a deficiency", "causes vitamin a deficiency"),
            ("what is a group a streptococcus", "group a streptococcus"),
            ("who are The Guess Who", "The Guess Who"),
        ],
    )
    def test_stay(self, query: str, words: str) -> None:
        assert search_words(query) == words

    @pytest.mark.parametrize(
        ("query", "words"),
        [
            # Every word has a capital, so none of them says anything.
            ("Who Was The First President", "First President"),
            ("What Is A Black Hole", "Black Hole"),
            ("Where is it? What does The museum cost", None),
            ("what's a cat's 'purr' and why do they do it", None),
            ('what is a "', None),
        ],
    )
    def test_a_capital_or_a_mark_may_mean_nothing(self, query: str, words: Any) -> None:
        found = search_words(query)
        assert found == words if words else found

    @pytest.mark.parametrize(
        ("query", "names"),
        [
            ("black holes. What are they", ""),
            ("it was you and I who", ""),
            ("A", ""),
            ("WHAT IS A NOUN", "WHAT IS NOUN"),
            ("who has the a", ""),
            ("what is type a", "a"),
            ("is it Will or I", "Will"),
            ("they said I WILL", "WILL"),
        ],
    )
    def test_which_words_are_names(self, query: str, names: str) -> None:
        words = query.split()
        marked = zip(words, names_in(words))
        assert " ".join(word for word, is_name in marked if is_name) == names

    @pytest.mark.parametrize(
        ("query", "words"),
        [
            ("members of The Who", ["member", "the", "who"]),
            ('who sang "Let It Be"', ["sang", "let", "it", "be"]),
            ("when was Will Rogers born", ["will", "roger", "born"]),
            ("what is vitamin a", ["vitamin", "a"]),
            ("what is a cat", ["cat"]),
            ("the history of a town", ["histor", "town"]),
        ],
    )
    def test_what_it_is_about(self, query: str, words: List[str]) -> None:
        assert subject_words(query) == words
