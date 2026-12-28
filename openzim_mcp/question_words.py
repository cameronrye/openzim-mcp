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

import re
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
# What a letter may follow: "vitamin a deficiency", "group a streptococcus".
_LETTERED = frozenset(
    "appendix category class exhibit grade group hepatitis influenza plan schedule "
    "section type vitamin".split()
)
# 'who sang "Let It Be"', "who wrote 'As You Like It'".
_QUOTED_RE = re.compile(
    r"[\"“„«][^\"“”„«»]+[\"”“»]|(?<!\w)['‘]\w(?:[^'’‘]|(?<=\w)['’](?=\w))*['’](?!\w)"
)
_PUNCTUATION = "?!.,;:\"'()[]“”‘’"

# What a request begins with, once a greeting and a name are out of the way.
_REQUEST = (
    r"(?:(?:please|kindly)\s+)?"
    r"(?:(?:can|could|would|will)\s+(?:you|we|i)\b|(?:i\s+(?:want|need)|i['’]d\s+like)\b"
    r"|(?:tell|show|give|get|find|search|look|explain|describe|define|list|read|open"
    r"|summari[sz]e|do\s+you|is\s+there|are\s+there)\b"
    r"|(?:who|what|when|where|why|how|which)(?:['’]s|\s+(?:is|are|was|were|do|does|did"
    r"|can|could|should|would|will|has|have|to|much|many|long|far|big|old|tall|about))\b)"
)
# "Hi, ", "Thanks! Now ", "Hello there. ", "hey Siri, ". Only before a request:
# "Hello, Dolly!" and "Hey, Soul Sister" are what they are.
_GREETING_RE = re.compile(
    r"^\W*(?:(?:hi|hello|hey|thanks|thank\s+you|ok|okay|great|good\s+(?:morning"
    r"|afternoon|evening|day)|cool|perfect|sorry|excuse\s+me|yes|no|well|so|right)\b"
    r"(?:\s+\w+){0,3}?\s*[,.!;:\u2013\u2014-]+\s*){1,4}"
    rf"(?:(?:now|and|so|then|next)\b[\s,]*){{0,3}}(?={_REQUEST})",
    re.IGNORECASE,
)
# The same without a comma: "ok so what is a comet".
_SPOKEN_LEAD_RE = re.compile(
    rf"^\W*(?:(?:hi|hello|hey|ok|okay|so|well|now|right|and)\s+){{1,3}}(?={_REQUEST})",
    re.IGNORECASE,
)
# "Tell me what a volcano is" asks what is a volcano.
_ASKED_BACKWARDS_RE = re.compile(
    r"^\W*(?:(?:please|kindly|(?:can|could|would|will)\s+you)\s+){0,3}"
    r"(?:(?:tell|show)\s+(?:me|us)|explain(?:\s+to\s+(?:me|us))?|do\s+you\s+know"
    r"|i\s+(?:want|need)\s+to\s+know|i['\u2019]d\s+like\s+to\s+know)"
    r"\s+(who|where|what(?:\s+(?:city|colou?r|country|element|family|form|group|kind"
    r"|language|part|size|sort|species|type|year)(?:\s+of\s+(?:(?:an?|the)\s+)?\w+)?"
    r"(?=\s+\S+\s+(?:is|are|was|were)\b|\s+(?:an?|the)\s))?)"
    r"\s+(\S.{0,200}?)\s+(is|are|was|were)[\s?.!]*$",
    re.IGNORECASE,
)
# "I Want To Know What Love Is" and "What About Us" are songs.
_IS_A_TITLE = re.compile(r"\W*\w+(?:['\u2019]\w+)?\s+[A-Z]")
# "And what about Neptune?"
_WHAT_ABOUT_RE = re.compile(
    r"^\W*(?:(?:and|so)\s+)?(?:what|how)\s+about\s+(?!(?:how|if|it|me|that|them|this"
    r"|us|what|when|where|who|why|you)\b)(?=\w)",
    re.IGNORECASE,
)
# "Claude, tell me about whales". Any other name is what it is about: "Saturn,
# tell me about it", and "Paris, tell me about the museums".
_CALLED_BY_NAME_RE = re.compile(
    r"^\W*(?:alexa|assistant|bard|bot|buddy|chat\s?gpt|claude|computer|copilot|cortana"
    r"|dude|folks|gemini|google|gpt|grok|guys|jarvis|llama|mate|mistral|robot|siri)"
    r"\s*,\s*(?=(?:(?:please|can\s+you|could\s+you|would\s+you|will\s+you)\s+){0,3}"
    r"(?:tell|show|give|get|find|explain|describe|define|summari[sz]e)\s+\w)"
    r"(?!.*\b(?:it|them|this|that)\W*$)",
    re.IGNORECASE,
)
# What a question may be made of that only opens the talk: "Can you help me?"
_OPENS_THE_TALK = _SMALL | frozenset(
    "ask busy hello help here hey hi know listening ok okay please question questions "
    "quick ready really right something there this today us wait with".split()
)
# "I'm doing a school project. Tell me about volcanoes." And "User: ", "Answer
# this question: ", "According to Wikipedia, ". What is said first may be what
# "there" and "it" stand for, and then it stays.
_SAID_BEFORE_RE = re.compile(
    r"^(?:\W*(?:i|i['’]m|i['’]ve|my|we|we['’]re|our)\s[^.!?]{1,200}[.!]\s+"
    r"|\W*(?:user|human|question|q|task)\s*:\s*"
    r"|\W*(?:find|use|answer|please|using|based|according)\b[^.!?:]{0,120}:\s+"
    r"|\W*according\s+to\s+[^.!?,]{1,60},\s+)"
    rf"(?={_REQUEST})(?!.*\b(?:there|its?|they|them|their|this|that"
    r"|these|those|we|i|our|my|he|him|his|she|hers?)\b)",
    re.IGNORECASE | re.DOTALL,
)
_TELL_ME_WHO_RE = re.compile(
    r"^\W*(?:(?:please|kindly|(?:can|could|would|will)\s+you)\s+){0,3}"
    r"(?:tell|show)\s+(?:me|us)\s+(?=(?:who|what|when|where|why|how|which)\s)",
    re.IGNORECASE,
)


_ASKS_NOW_RE = re.compile(rf"\s+(?={_REQUEST})", re.IGNORECASE)


def without_a_greeting(query: str) -> str:
    """``query`` from where the request begins.

    "Thanks! Now tell me about Saturn" is about Saturn, as is "Can you help me?
    What is Saturn?", and "tell me who invented the telephone" asks who did.
    """
    first, _, rest = query.partition("?")
    said = {_plain(word) for word in first.split()}
    if said <= _OPENS_THE_TALK and _ASKS_NOW_RE.match(rest):
        query = rest.strip()
    leads = (_GREETING_RE, _SPOKEN_LEAD_RE, _SAID_BEFORE_RE, _CALLED_BY_NAME_RE)
    for lead in leads:
        query = lead.sub("", query, count=1)
    if not _IS_A_TITLE.match(query):
        query = _ASKED_BACKWARDS_RE.sub(r"\1 \3 \2", query)
        query = _WHAT_ABOUT_RE.sub("tell me about ", query)
    return _TELL_ME_WHO_RE.sub("", query, count=1)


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


def names_in(words: Sequence[str]) -> List[bool]:
    """Which of ``words`` belong to a name, however small they are.

    Capitals mark one: "US", "vitamin A", "Will Rogers". So do quotation marks,
    and so does what stands before it: "vitamin a", "doctor who".
    """
    bare = [word.strip(_PUNCTUATION) for word in words]
    # Where every word has a capital, it says nothing about any of them.
    mixed = any(word[:1].islower() for word in bare)
    marked = [
        word.isupper() and word != "I" and (mixed or word != "A") for word in bare
    ]
    if mixed:
        for at in range(1, len(words)):
            if bare[at][:1].isupper() and words[at - 1][-1] not in ".?!:":
                marked[at] = marked[at] or bare[at] != "I"
    text = " ".join(words)
    for quoted in _QUOTED_RE.finditer(text):
        first = text.count(" ", 0, quoted.start())
        last = text.count(" ", 0, quoted.end())
        marked[first : last + 1] = [True] * (last + 1 - first)
    plain = [word.lower() for word in bare]
    for at in range(1, len(plain)):
        if plain[at] == "a" and (
            plain[at - 1] in _LETTERED
            or (at == len(plain) - 1 and plain[at - 1] not in _SMALL)
        ):
            marked[at] = True
    if len(plain) > 2 and plain[-1] == "who" and plain[-2] not in _BEFORE_I:
        marked[-1] = True
    return marked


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


def _only_asks(at: int, named: Sequence[bool], plain: Sequence[str]) -> bool:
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
    if word not in _SMALL or named[at]:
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
    named = names_in(as_read)
    end = _without_closing_verb(plain)
    return [words[at] for at in range(end) if not _only_asks(at, named, plain)]
