"""Turn a question into the words worth searching for.

The full-text index only returns pages that hold every word of the search.
"how do I read a csv file" therefore needs a page saying "how", "do" and "I",
which a reference page about csv files rarely does, so the best page is not
ranked low but missing. libzim skips some small words by itself, but which
ones differs from archive to archive.

The rule here is deliberately narrow. It acts only on text that starts the way
an English question does, and leaves out only the words that make it a
question. Prepositions and words like "if" and "this" stay: they are on nearly
every page, so they cost little, and "for loop" needs them. Every page that
matched before still matches.
"""

from __future__ import annotations

from typing import List, Sequence

_ASKING = frozenset("how what where when why who whom whose which".split())
_VERBS = frozenset(
    "do does did is are was were am be been has have had could should would".split()
)
# Also names ("will smith", "can opener"), so they open a question only when a
# pronoun or an article follows.
_VERBS_AND_NAMES = frozenset({"will", "can"})
_ARTICLES = frozenset({"a", "an", "the"})
_PRONOUNS = frozenset("i you we they he she me my your our".split())
_POSSESSIVES = frozenset({"my", "your", "our"})

_SMALL = _ASKING | _VERBS | _VERBS_AND_NAMES | _ARTICLES | _PRONOUNS

# "is there a talk about it"
_THERE = frozenset({"is", "are", "was", "were"})

# "how big is", "how long does": the page gives a figure, not the word.
_MEASURES = frozenset(
    "big deep far fast heavy high hot large long often old small tall wide".split()
)
# "I" after one of these is the person asking; after anything else it may be a
# numeral ("world war I").
_BEFORE_I = _SMALL | frozenset(
    "after and as because before but if once or since so than that until while".split()
)
# "how does it work", "what does it do": the verb that closes the question.
_CLOSING = {
    "how": frozenset({"work", "works"}),
    "what": frozenset({"do", "mean", "say"}),
}
_PUNCTUATION = "?!.,;:\"'()[]“”‘’"


def _plain(word: str) -> str:
    """``word`` in lower case, without punctuation, a contraction undone.

    "What's" and "don't" come back as "what" and "do".
    """
    plain = word.strip(_PUNCTUATION).lower().replace("’", "'")
    if plain in {"can't", "won't"}:
        return "will"
    if plain.endswith("n't"):
        return plain[:-3]
    return plain.partition("'")[0]


def _is_name(word: str) -> bool:
    """Whether capitals mark ``word`` as a name: "US", "WHO", "vitamin A"."""
    bare = word.strip(_PUNCTUATION)
    return bare.isupper() and bare != "I"


def _is_question(words: Sequence[str], plain: Sequence[str]) -> bool:
    if len(words) < 3 and not (len(words) == 2 and _is_contraction(words[0])):
        return False
    if plain[0] in _VERBS_AND_NAMES:
        return plain[1] in _PRONOUNS | _ARTICLES or _is_contraction(words[0])
    return plain[0] in _ASKING | _VERBS


def _is_contraction(word: str) -> bool:
    return "'" in word.strip(_PUNCTUATION).replace("’", "'")


def _without_closing_verb(plain: Sequence[str]) -> int:
    """How many words to read: one fewer when the last only closes the question.

    "how do I find work" keeps it. With a person as the subject, the verb is
    what they want to do.
    """
    closes = (
        len(plain) > 2
        and plain[1] in {"do", "does", "did"}
        and plain[2] not in _PRONOUNS
        and plain[-1] in _CLOSING.get(plain[0], ())
    )
    return len(plain) - 1 if closes else len(plain)


def _only_asks(at: int, words: Sequence[str], plain: Sequence[str]) -> bool:
    """Whether the word at ``at`` is there for the question, not the subject."""
    word = plain[at]
    before = plain[at - 1] if at else ""
    if word == "there" and at == 1 and before in _THERE:
        return True
    if before == "how" and at == 1:
        if word in {"much", "many"}:
            return True
        if word in _MEASURES:
            return at + 1 < len(plain) and plain[at + 1] in _VERBS | _VERBS_AND_NAMES
    if word == "own":
        return before in _POSSESSIVES
    if word not in _SMALL or _is_name(words[at]):
        return False
    if before in _ARTICLES:
        # "the who", "a will": straight after an article it is a thing.
        return False
    return word != "i" or before in _BEFORE_I


def search_words(query: str) -> str:
    """``query`` without the words that only make it a question.

    Anything that is not a question comes back exactly as it was, and so does
    a question with nothing else in it.
    """
    words = query.split()
    if words and query.isupper():
        # All in capitals, so capitals mark nothing. Compare it in lower case.
        kept = _subject(words, [word.lower() for word in words])
    else:
        kept = _subject(words, words)
    return " ".join(kept) if kept else query


def _subject(words: Sequence[str], as_read: Sequence[str]) -> List[str]:
    plain = [_plain(word) for word in as_read]
    if not _is_question(as_read, plain):
        return []
    end = _without_closing_verb(plain)
    return [words[at] for at in range(end) if not _only_asks(at, as_read, plain)]
