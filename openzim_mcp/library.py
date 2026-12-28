"""Which archive of a library a question is for.

A library holds an encyclopedia, a dictionary, a few manuals. A question rarely
says which it is for, and asking back costs a turn that a small model often
does not recover from. So each archive is asked for its best pages, and what it
calls them decides: a page named after what was asked nearly always answers it,
while one that only holds the words somewhere may be about anything.
"""

from __future__ import annotations

import math
import re
from pathlib import PurePath
from typing import (
    AbstractSet,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from openzim_mcp.question_words import names_in, search_words
from openzim_mcp.text_utils import strip_site_suffix

# On nearly every page, or about the asking: they do not say what it is about.
_SMALL = frozenset(
    "a about an and are around as at be been best by can could did do does for "
    "from get go had has have how i if in into is it its me my of on or our out "
    "over please s should so t tell than that the their them then there these "
    "they thing things this to under up us was way we were what when where which "
    "who whom whose why will with would you your".split()
)
_POLITE = r"(?:(?:please|kindly|(?:can|could|would|will)\s+you|(?:tell|give)\s+me)\s+)*"
_WHAT_IS = r"what(?:\s+(?:is|are)|['’]s)\s+"
_THE_WORD = r"(?:the\s+(?:word|term|phrase|expression)\s+)?"
_ASKS_MEANING = re.compile(
    rf"{_POLITE}(?:{_WHAT_IS})?(?:the\s+)?"
    r"(?:define|(?:definitions?|meanings?|synonyms?)\s+(?:of|for))\s+"
    rf"{_THE_WORD}(?P<word>\S.*)",
    re.IGNORECASE,
)
_ASKS_WHAT_IT_MEANS = re.compile(
    rf"what\s+(?:does|do|did)\s+{_THE_WORD}(?P<word>(?!it\s)\S.*?)\s+mean"
    rf"|{_WHAT_IS}meant\s+by\s+{_THE_WORD}(?P<by>\S.*)"
    # "Generous definition", as one types it into a search field. A television has
    # standard definition, and "Man's Search for Meaning" is a book.
    r"|(?!what\b|the\b|an?\b|by\b|(?:high|low|standard)\s+definition\b)"
    r"(?P<bare>\S.*?)(?:['\u2019]s)?(?<!\b(?:by|in|of))(?<!\bfor)"
    r"\s+(?:definition|meaning)",
    re.IGNORECASE,
)
_ASKS_WHAT_THERE_IS = re.compile(
    r"\W*(?:please\s+)?(?:(?:can|could)\s+you\s+)?"
    r"(?:list|show|browse|get|which|what)\s+"
    r"(?:(?:are|me|all|of|the|my|your|any|available|interactive)\s+)*"
    r"(?P<what>simulations|sims|courses|lessons)"
    r"(?:\s+(?:are\s+)?(?:there|here|available)"
    r"|\s+(?:(?:do|can)\s+)?(?:you|we|i)\s+(?:have|use|see|run|take))?"
    r"(?:\s*,?\s*please)?[\s?.!]*",
    re.IGNORECASE,
)
_COURSES = frozenset({"courses", "lessons"})
_TRAVELLING = re.compile(
    r"\b(?:things\s+to\s+(?:do|see)|(?:places|sights)\s+to\s+(?:go|see|visit)"
    r"|(?:what\s+to|what\s+can\s+i)\s+(?:do|see|visit)\s+in|where\s+to\s+(?:eat|go|stay)"
    r"|travel\s+guide|(?:trip|travel(?:l?ing)?|get(?:ting)?|day\s+trips?)\s+(?:from|to)"
    r"|get(?:ting)?\s+around|visit(?:ing)?|itinerary|sightseeing|nightlife|hotels?|hostels?|restaurants?)\b",
    re.IGNORECASE,
)
# A saying can be looked up too, a sentence cannot.
_MOST_WORDS_IN_A_TERM = 4
# "World War II" is asked for as "world war 2".
_NUMERALS = {"ii": "2", "iii": "3"}
_QUOTES = " \t\"'“”‘’«»„?.!"

# From this score on, an archive is worth asking unseen. A lower one will do
# when it is twice that of the next, and a lower one still when no other archive
# has anything to speak of. Of 110 questions to 15 archives, what was below that
# was as often wrong as right.
_CLEAR = 0.9
_CLEAR_ALONE = 0.67
_CLEAR_FAR_AHEAD = 0.35
_FAR_AHEAD = 8
# One whose own name is in the question, as in "search wikipedia for tides".
_CLEAR_BY_NAME = 0.3
_WORTH_NAMING = 0.6
# What a dictionary is worth less, where not the meaning of a word was asked.
DICTIONARY_LAST = 0.3
# Too little to matter but between equals.
_FOR_ITS_SIZE = 0.02
_PAGES_SHOWN = 3
_OTHERS_SHOWN = 3
_MOST_PATH = 100
_MOST_TITLE = 100
_MOST_DESCRIPTION = 120
_LANGUAGES_SHOWN = 3


class Page(NamedTuple):
    """A page of an archive."""

    path: str
    title: str
    # Whether ``title`` is another name for it, and not its own.
    other: bool = False


class Fit(NamedTuple):
    """How well one archive fits a question, and its best pages for it."""

    archive: str
    score: float
    pages: Tuple[Page, ...] = ()
    # Whether a title says all that was asked.
    whole: bool = False
    # What to look for in it, when that is not what was typed.
    instead: str = ""
    # The title of its best page, when that is only about a part of what was asked.
    part: str = ""


class Fits(List[Fit]):
    """The archives that fit, the best first, and whether all were looked at."""

    def __init__(self, fits: Iterable[Fit] = (), looked_at: int = 0) -> None:
        super().__init__(fits)
        # How many, where time ran out before the last one, and otherwise 0.
        self.looked_at = looked_at

    def of(self, fits: Iterable[Fit]) -> Fits:
        """``fits`` instead, from the same look."""
        return Fits(fits, self.looked_at)

    def searched(self, count: int) -> str:
        """The archives this speaks for, of ``count``."""
        if not self.looked_at:
            return f"the {count} archives"
        return (
            f"the first {self.looked_at} of the {count} archives, which is all "
            "there was time for (name another with `zim_file_path`),"
        )


class About(NamedTuple):
    """What an archive is, as far as its own description tells."""

    words: AbstractSet[str]
    articles: int
    dictionary: bool = False
    is_map: bool = False
    title: str = ""
    description: str = ""
    language: str = ""
    # Those of ``words`` that are in its name or title.
    called: AbstractSet[str] = frozenset()

    @property
    def line(self) -> str:
        """What it is, on one line."""
        said = _shown(self.title)[:_MOST_TITLE]
        more = _shown(self.description)[:_MOST_DESCRIPTION].rstrip(". ")
        if more and more.casefold() != said.casefold():
            said = f"{said}. {more}" if said else more
        size = "map" if self.is_map else f"{self.articles:,} pages"
        spoken = [code for code in _shown(self.language).split(",") if code]
        if len(spoken) > _LANGUAGES_SHOWN + 1:
            rest = f" and {len(spoken) - _LANGUAGES_SHOWN} more"
            spoken = [", ".join(spoken[:_LANGUAGES_SHOWN]) + rest]
        told = [] if spoken == ["eng"] else spoken
        return f"{said or 'No title'} ({', '.join([*told, size])})"


# "Smith" has all the words of "Will Smith" that count, and is not the same name.
_CALLED_LESS = 0.8
_CALLED_MORE = 0.9
_LEADING_ARTICLE = re.compile(r"^\W*(?:an?|the)\s+", re.IGNORECASE)


def _stem(word: str) -> str:
    """``word`` without its ending, so that "recipes" and "recipe" are one.

    English only, and rough: it only compares titles with questions. "Renew"
    and "renewable" stay apart, which the archive's own index does not do.
    """
    if len(word) <= 3 or not word.isascii():
        return word
    for ending, instead in (("sses", "ss"), ("ies", ""), ("ing", ""), ("ed", "")):
        stem = word[: len(word) - len(ending)] + instead
        if word.endswith(ending) and len(stem) >= 3:
            if ending in {"ing", "ed"} and stem[-1] == stem[-2] not in "lsz":
                return stem[:-1]
            return stem
    if word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 3 and word[-1] in "ey":
        word = word[:-1]
    return word


def _words(text: str) -> List[str]:
    words = re.split(r"[\W_]+", text.casefold())
    return [_NUMERALS.get(word, word) for word in words if word]


def share_said(query_words: Sequence[str], title: str) -> float:
    """How much of ``query_words``, from ``subject_words``, a title says."""
    said = {_stem(word) for word in _words(title)}
    return sum(word in said for word in query_words) / (len(query_words) or 1)


def is_called(title: str, name: str) -> bool:
    """Whether a page is called ``name``: "Let It Be (song)" is "Let It Be"."""
    title = re.sub(r"\s\([^()]*\)$", "", title)
    said, wanted = (_words(_LEADING_ARTICLE.sub("", text)) for text in (title, name))
    return said == wanted


def term_asked(query: str) -> Optional[str]:
    """The word or saying whose meaning ``query`` asks for, if it does."""
    text = " ".join(query.split()).strip(_QUOTES)
    asked = _ASKS_WHAT_IT_MEANS.fullmatch(text) or _ASKS_MEANING.fullmatch(text)
    said = next(filter(None, asked.groupdict().values()), "") if asked else ""
    term = said.strip(_QUOTES)
    return term if 0 < len(term.split()) <= _MOST_WORDS_IN_A_TERM else None


def listing_asked(query: str) -> Optional[str]:
    """What ``query`` wants a list of: "simulations", "courses", or nothing.

    Only when it wants all of them: "simulations about waves" is a search.
    """
    asked = _ASKS_WHAT_THERE_IS.fullmatch(" ".join(query.split()))
    if not asked:
        return None
    return "courses" if asked["what"].lower() in _COURSES else "simulations"


def meaning_asked(query: str) -> bool:
    """Whether ``query`` asks what a word means, as one asks a dictionary."""
    return term_asked(query) is not None


def on_a_journey(query: str) -> bool:
    """Whether ``query`` is what a traveller asks, whatever the place."""
    return bool(_TRAVELLING.search(query))


def subject(query: str) -> str:
    """The words of ``query`` that a page about it would hold."""
    said = term_asked(query) or search_words(query)
    names = _names(query)
    kept = [word for word in said.split() if set(_words(word)) - (_SMALL - names)]
    return " ".join(kept) or said


def _names(query: str) -> AbstractSet[str]:
    """The words of ``query`` that belong to a name, as titles are read."""
    words = query.split()
    named = (word for word, name in zip(words, names_in(words)) if name)
    return frozenset(part for word in named for part in _words(word))


def without_its_name(text: str, about: About) -> str:
    """``text`` without the words the archive is called by.

    "Berlin travel guide" asks a travel guide for Berlin. Its pages do not say
    that they are in a travel guide.
    """
    kept = [word for word in text.split() if not described([word]) <= about.called]
    return " ".join(kept)


def subject_words(query: str) -> List[str]:
    """What ``query`` is about, each word once and without its ending."""
    words = _words(subject(query))
    small = _SMALL - _names(query)
    telling = [word for word in words if word not in small] or words
    return list(dict.fromkeys(map(_stem, telling)))


def described(texts: Iterable[str]) -> AbstractSet[str]:
    """The words an archive uses for itself."""
    return frozenset(_stem(word) for text in texts for word in _words(text))


def fit(
    archive: str,
    query: str,
    about: About,
    pages: Sequence[Page],
    matches: int,
    *,
    meaning: bool = False,
) -> Optional[Fit]:
    """How well an archive fits, or ``None`` when it has nothing.

    ``query`` is what to look for, without the words that ask for it.
    ``pages`` are the archive's best, in its own order, and ``matches`` is how
    many there are. ``meaning`` says that the meaning of a word was asked for.
    """
    asked = subject_words(query)
    if not (asked and pages):
        return None
    titles = [{_stem(word) for word in _words(page.title)} for page in pages]
    # " | Based Cooking", on every page there is, says nothing about this one.
    on_all = set.intersection(*titles) - set(asked) if len(titles) > 3 else set()
    name = search_words(query)
    says_the = _LEADING_ARTICLE.match(query)
    has_small_words = len(_words(_LEADING_ARTICLE.sub("", name))) > len(asked)
    ranked = []
    exact = False
    for at, title in enumerate(titles):
        held = sum(word in title for word in asked)
        share = held / len(asked)
        # Of two titles that say it, the one that says little else is closer.
        spare = min(held / (len(title - on_all) or 1), 1.0)
        called = pages[at].title
        if is_called(called, name) or is_called(called, query):
            # "Hives" are a rash, and "The Hives" a band.
            its_own = _LEADING_ARTICLE.match(called) and not says_the
            spare = max(spare, _CALLED_MORE) if its_own else 1.0
        elif is_called(strip_site_suffix(called), name):
            # "Diabetes | Type 1 Diabetes | Type 2 Diabetes | MedlinePlus"
            spare = max(spare, _CALLED_MORE)
        elif has_small_words and share >= 1:
            spare = min(spare, _CALLED_LESS)
        exact = exact or (share >= 1 and spare >= 1)
        worth = share * (0.7 + 0.3 * spare)
        ranked.append((worth * (0.85 if pages[at].other else 1), -at, share))
    ranked.sort(reverse=True)
    best = ranked[0][0]
    named = sum(word in about.words for word in asked) / len(asked)
    common = min(math.log1p(matches) / math.log1p(max(about.articles, 1)), 1.0)
    score = 2 * best + named + 0.4 * common
    whole = any(share >= 1 for _, _, share in ranked)
    if exact:
        # Of two that have a page of that name, the larger archive says more.
        score += _FOR_ITS_SIZE * math.log1p(about.articles)
    if about.dictionary:
        # It has a page for nearly every word, and says least about each.
        score += 1.2 if meaning else -DICTIONARY_LAST
    if about.is_map:
        # The question was not one for a map, which has only names to offer.
        score -= 0.5
    # One page may have been found under several names. Its best one counts.
    shown: Dict[str, Page] = {}
    for _, at, _ in ranked:
        shown.setdefault(pages[-at].path, pages[-at])
    return Fit(
        archive,
        score,
        tuple(shown.values())[:_PAGES_SHOWN],
        whole=whole,
    )


def clear_winner(fits: Sequence[Fit]) -> bool:
    """Whether to answer from the first, rather than show what there is."""
    if not fits:
        return False
    first = fits[0]
    if first.whole or first.score >= _CLEAR:
        return True
    next_best = fits[1].score if len(fits) > 1 else 0.0
    least = _CLEAR_ALONE
    if first.score >= _FAR_AHEAD * next_best:
        least = _CLEAR_FAR_AHEAD
    if first.instead:
        least = _CLEAR_BY_NAME
    return first.score >= max(least, 2 * next_best)


def _shown(text: str) -> str:
    """``text`` from an archive, safe between backticks and on one line."""
    return " ".join(text.replace("`", "'").split())


def archive_names(archives: Sequence[str]) -> List[str]:
    """What to call each archive: its file name, unless two share it."""
    names = [PurePath(archive).name for archive in archives]
    return [
        archive if names.count(name) > 1 else name
        for archive, name in zip(archives, names)
    ]


def _name_of(archive: str, archives: Sequence[str]) -> str:
    """What to call one archive of a library."""
    return dict(zip(archives, archive_names(archives))).get(archive, archive)


def no_page_called(name: str, searched: str) -> str:
    """That none of the archives ``searched`` has a page of that name."""
    return f"None of {searched} has a page called `{_shown(name)[:_MOST_TITLE]}`."


_ALSO_IN = " Also in "


def introduction(chosen: str, fits: Fits, archives: Sequence[str]) -> str:
    """Which archive an answer is from, and where else there is something.

    ``archives`` are all there are: two of them may have the same name.
    """
    first = next((found for found in fits if found.archive == chosen), None)
    sure = first is not None and (first.whole or first.score >= _CLEAR)
    others = [
        found
        for found in fits
        if found.archive != chosen
        and (found.whole or found.score >= _WORTH_NAMING or not sure)
    ][:_OTHERS_SHOWN]
    name = _name_of(chosen, archives)
    looked = f"the first {fits.looked_at} of " if fits.looked_at else ""
    text = f"From `{name}`, the best match of {looked}{len(archives)} archives."
    if first and first.part:
        text = (
            f"No page in {looked or 'the '}{len(archives)} archives is plainly about "
            f"all of this. `{name}` has one on a part: {_shown(first.part)}."
        )
    if others:
        also = [
            f"`{_name_of(found.archive, archives)}`"
            + (
                f" (`{_shown(found.pages[0].path)}`)"
                if found.pages and len(found.pages[0].path) <= _MOST_PATH
                else ""
            )
            for found in others
        ]
        text += (
            f"{_ALSO_IN}{', '.join(also)}: ask again with `zim_file_path` set to "
            "one of these names."
        )
    return text + "\n\n"


def shortened(lead: str) -> str:
    """What ``introduction`` says without the other archives."""
    return lead.split(_ALSO_IN, 1)[0].rstrip() + "\n\n" if lead else ""


def closest(fits: Fits, archives: Sequence[str], name: str = "") -> str:
    """What there is when no page is plainly about the question, or has ``name``."""
    shown = [found for found in fits if found.pages][: _OTHERS_SHOWN + 1]
    searched = fits.searched(len(archives))
    lead = f"No page in {searched} is plainly about this."
    if name:
        lead = no_page_called(name, searched)
    lines = [f"{lead} These hold the words:", ""]
    for found in shown:
        lines.append(f"**`{_name_of(found.archive, archives)}`**")
        for page in found.pages:
            lines.append(f"- `{_shown(page.path)}`: {_shown(page.title)[:_MOST_TITLE]}")
        lines.append("")
    lines.append(
        "To read one, ask `get article <path>`. To search one archive, ask again "
        "with `zim_file_path` set to its name."
    )
    return "\n".join(lines)
