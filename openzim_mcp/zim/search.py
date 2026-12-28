"""Search-related methods for ``ZimOperations``.

This mixin holds the search/suggestion/title-resolution surface — the
methods that read the ZIM archive's full-text and title indexes. Methods
here run as instance methods of ``ZimOperations`` via the mixin pattern,
so ``self`` exposes the full ``ZimOperations`` API (cache, validator,
content processor, plus other mixins' methods).

The only subtle point is ``zim_archive`` access: tests monkey-patch
``openzim_mcp.zim_operations.zim_archive``, so call sites resolve it via
the ``zim_operations`` module at call time rather than capturing a
reference at import time.
"""

import logging
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from time import monotonic as _monotonic
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Tuple,
    cast,
)

from libzim.reader import Archive  # type: ignore[import-untyped]

import openzim_mcp.zim_operations as _zim_ops_mod
from openzim_mcp.constants import CANONICAL_TITLE_MATCH_SNIPPET
from openzim_mcp.defaults import SEARCH as _SEARCH_DEFAULTS
from openzim_mcp.exceptions import (
    OpenZimMcpArchiveError,
    OpenZimMcpValidationError,
)
from openzim_mcp.library import share_said, subject_words
from openzim_mcp.map_questions import fold_name
from openzim_mcp.meta import attach_meta
from openzim_mcp.question_words import search_words
from openzim_mcp.text_utils import strip_site_suffix, tokenize_for_relevance
from openzim_mcp.title_promotion import find_title_match
from openzim_mcp.zim._ops_base import _json
from openzim_mcp.zim.maps import MapMatches
from openzim_mcp.zim.redirects import best_effort_redirect_chain

if TYPE_CHECKING:
    from openzim_mcp.cache import OpenZimMcpCache
    from openzim_mcp.config import OpenZimMcpConfig
    from openzim_mcp.content_processor import ContentProcessor
    from openzim_mcp.passages import PassageIndexes
    from openzim_mcp.preset_data import ArchivePreset
    from openzim_mcp.security import PathValidator
    from openzim_mcp.tool_schemas import (
        FindEntryResponse,
        SearchAllResponse,
        SearchResponse,
        SearchSuggestionsResponse,
        SearchWithFiltersResponse,
    )

logger = logging.getLogger(__name__)


# Streaming knobs for ``_perform_filtered_search``: bound memory and CPU
# for pathological queries while keeping the page-fill loop predictable.
_FILTERED_BATCH_SIZE = 500
_FILTERED_MAX_SCAN = 10000

# Fixed rank-decay window for suggestion scores. Dividing by the
# returned-row count made a suggestion's score depend on the caller's
# ``limit``; a fixed window keeps the same (query, article, rank) at the
# same score whatever was requested.
_SUGGESTION_SCORE_DECAY_WINDOW = 10

# Suggestion rows a title lookup reads before it scores, sorts and trims,
# whatever ``limit`` is. A row is only known to be an exact title match once
# it has been read, and the index does not rank exact matches first:
# MedlinePlus files ``stroke.html`` ninth for ``stroke``, behind four "Stroke -
# series" slideshow frames. Reading ``limit + 1`` rows made the answer depend
# on the page size — ``limit=3`` led with a frame, ``limit=10`` with the
# article — and the promotion probes, which ask for ``limit=3``, hoisted the
# frame over the article. Pages larger than this still read one row past
# themselves (R2-4).
_TITLE_SUGGESTION_WINDOW = 25

# How many ranked rows before a page ``_collect_distinct_hits`` re-reads to
# seed its canonical set. Within-page dedup alone lets a duplicate pair leak
# whenever it straddles a page boundary; a lookbehind makes the rule
# "suppress a row whose canonical appeared within the previous K rows",
# which does not depend on where the boundary falls. Deliberately a module
# constant rather than a config knob: no caller can reason about it, and the
# right value is a property of how ZIM writers emit variants, not of the
# request. Measured on the shipped warc2zim shape (MedlinePlus, 4251 ranked
# rows over five queries) the gap between two rows sharing a canonical never
# exceeded 2 — 78 pairs at gap 1, 7 at gap 2 — so 8 is margin at the cost of
# one extra ``getResults`` of path strings per paged request.
_CANONICAL_LOOKBEHIND = 8


def canonical_result_path(path: str) -> str:
    """Strip the query string and fragment from a result path.

    warc2zim stores query-string URL variants as distinct entries, so a
    full-text search surfaces e.g. ``ency/quiz/001214_3.htm`` and
    ``ency/quiz/001214_3.htm?quiz=1`` as two hits for the same page.
    Collapsing on the canonical (query/fragment-free) path lets the
    filtered-search scanner emit each page once.
    """
    return path.split("?", 1)[0].split("#", 1)[0]


# What a page of title matches cannot tell its reader on its own.
_TITLES_ONLY_HINT = "This archive has no full-text index, so only titles were searched."

# "where is Valletta" names a title behind words no title contains.
_WHERE_IS_RE = re.compile(r"^\s*where(?:\s+(?:is|are)|['\u2019]s)\s+", re.IGNORECASE)


def _no_fulltext_index_payload(
    query: str,
    *,
    offset: int,
    limit: int,
    namespace: Optional[str] = None,
    content_type: Optional[str] = None,
    filtered: bool = False,
) -> Dict[str, Any]:
    """Build the empty search payload for an archive with no fulltext index.

    Shared by ``search_zim_file_data`` and ``search_with_filters_data`` so
    both degrade to the same ``reason="no_xapian_index"`` contract instead
    of diverging (the filtered path previously raised a hard error).
    """
    payload: Dict[str, Any] = {
        "query": query,
        "results": [],
        "next_cursor": None,
        "total": 0,
        "done": True,
        "page_info": {
            "offset": offset,
            "limit": limit,
            "returned_count": 0,
        },
    }
    if filtered:
        payload["namespace_filter"] = namespace
        payload["content_type_filter"] = content_type
    return payload


@dataclass(frozen=True)
class _FilteredScanState:
    """Aggregate state captured during one filtered-search scan pass."""

    filtered_count: int
    scanned: int
    scan_cap_hit: bool
    total_filtered_is_lower_bound: bool
    unfiltered_total: int = 0  # pre-filter Xapian hit count, for reason classification


def _format_filter_text(namespace: Optional[str], content_type: Optional[str]) -> str:
    """Render the ``(filters: ...)`` annotation used in result headers."""
    parts: List[str] = []
    if namespace:
        parts.append(f"namespace={namespace}")
    if content_type:
        parts.append(f"content_type={content_type}")
    return f" (filters: {', '.join(parts)})" if parts else ""


# Wikipedia / MediaWiki pseudo-namespaces excluded from suggestion + title
# probe results. These live in the C namespace (not separate ZIM
# namespaces) but use a colon-prefixed title convention to mark
# administrative/templating content. Used in three places — Strategy 1,
# Strategy 2, and the canonical-prefix probe — kept here so the lists
# stay in sync.
_PSEUDO_NAMESPACE_PATH_PREFIXES = ("M/", "X/", "-/")
_PSEUDO_NAMESPACE_TITLE_PREFIXES_STRICT = (
    "File:",
    "Category:",
    "Template:",
)
_PSEUDO_NAMESPACE_TITLE_PREFIXES_EXTENDED = (
    *_PSEUDO_NAMESPACE_TITLE_PREFIXES_STRICT,
    "User:",
    "Wikipedia:",
    "Help:",
)


# ``suggest`` / ``find_entry_by_title`` take no offset or cursor; ``limit``
# is their only knob, and both validators cap it at 50.
_UNPAGED_LIMIT_CAP = 50


def _unpaged_overflow_hint(*, subject: str, limit: int, narrow: str) -> str:
    """The continuation for an unpaged lookup whose pool exceeded ``limit``.

    R2-4: ``done=False`` with ``next_cursor=None`` used to be the whole
    signal, which reads as "page with offset" — the one thing these
    lookups do not honour. Spell out the only step that works instead:
    a larger ``limit``, or a narrower query once the cap is reached.
    """
    if limit < _UNPAGED_LIMIT_CAP:
        return (
            f"More {subject} exist than limit={limit} returned. This lookup "
            "cannot be paged (offset and cursor are not honoured); re-run "
            f"with a larger limit (max {_UNPAGED_LIMIT_CAP})."
        )
    return (
        f"More {subject} exist than the limit={_UNPAGED_LIMIT_CAP} cap can "
        "return. This lookup cannot be paged (offset and cursor are not "
        f"honoured); {narrow} to narrow the set."
    )


# Separators a ZIM builder uses to append site branding (and often a
# synonym list) to an article's own name. Only these two: a bare " - " is
# ordinary title punctuation — "Diabetes - Multiple Languages" is a
# distinct article, not the ``Diabetes`` page with a suffix.
_TITLE_SEGMENT_SEPARATORS = (" | ", ": ")


def _leading_title_segment(title: str) -> str:
    """The article's own name from a site-suffixed title.

    ``diabetes | type 1 diabetes | medlineplus`` -> ``diabetes``;
    ``epistemology | internet encyclopedia of philosophy`` ->
    ``epistemology``. A title carrying no separator comes back unchanged.
    """
    earliest = title
    for sep in _TITLE_SEGMENT_SEPARATORS:
        head, found, _tail = title.partition(sep)
        if found and len(head) < len(earliest):
            earliest = head
    return earliest.strip()


def _is_pseudo_namespace_entry(
    path: str, title: str, *, extended: bool = False
) -> bool:
    """Return True iff ``path``/``title`` looks like a pseudo-namespace
    entry that should be excluded from suggestion / canonical-probe
    output.

    ``extended=True`` adds ``User:`` / ``Wikipedia:`` / ``Help:`` to the
    excluded-title-prefix set; the canonical-probe path uses the
    extended set, the suggest-from-search path uses the strict set.
    """
    if any(path.startswith(p) for p in _PSEUDO_NAMESPACE_PATH_PREFIXES):
        return True
    prefixes = (
        _PSEUDO_NAMESPACE_TITLE_PREFIXES_EXTENDED
        if extended
        else _PSEUDO_NAMESPACE_TITLE_PREFIXES_STRICT
    )
    return any(title.startswith(p) for p in prefixes)


def _suggestion_display_title(archive: Archive, path: str) -> str:
    """Resolve a SuggestionSearcher candidate path to a re-issuable label.

    Entry paths are only title-shaped on mwoffliner-style archives
    (``C/Berlin``). zimit / warc2zim archives file entries under their
    source URL, whose last segment is either empty
    (``iep.utm.edu/plato/``) or an opaque filename (``a682878.html``) —
    neither of which a model can feed back as a query. The entry's own
    title is authoritative, so prefer it and fall back to the last
    non-empty path segment only when the entry can't be resolved.

    Returns ``""`` when no usable label exists; callers skip those
    candidates rather than emit an empty suggestion.
    """
    try:
        title = archive.get_entry_by_path(path).title
    except Exception:
        title = ""
    if isinstance(title, str) and title.strip():
        return title.strip()
    segment = next((seg for seg in reversed(path.split("/")) if seg), "")
    stem, dot, ext = segment.rpartition(".")
    if dot and stem and 1 < len(ext) <= 5 and ext.isalnum():
        # A bare filename is an identifier, not a query — better to drop
        # the candidate than to hand back ``a682878.html``.
        return ""
    return segment


def _starts_with_whole_word(text: str, prefix: str) -> bool:
    """Whether ``text`` starts with ``prefix`` ending on a word boundary.

    ``Diabetes | MedlinePlus`` starts with the whole word ``diabetes``
    but not with ``diabete``; ``Kant, Immanuel`` starts with ``kant``.
    Both arguments are expected pre-folded (lowercased, stripped).
    """
    if not prefix or not text.startswith(prefix):
        return False
    return len(text) == len(prefix) or not text[len(prefix)].isalnum()


def _query_title_already_on_page(results: List[Dict[str, Any]], query: str) -> bool:
    """Whether a filtered hit already carries the queried title verbatim.

    Site-scraped archives suffix every title with the site name
    (``Plato | Internet Encyclopedia of Philosophy``), so the one entry
    whose title matches a query *exactly* is whichever page happens to
    carry a stripped title — a side page, not the article. Prepending
    that canonical above a hit whose own title is the query under a site
    suffix demotes the right answer. When such a hit is already on the
    page the splice's goal is met, and the relevance order is the better
    tiebreak between two entries claiming one name.

    Only the prepend branch consults this: when the canonical is already
    among the results, it and any exact-title hit are the same entry.
    """
    wanted = query.strip().lower()
    if not wanted:
        return False
    for result in results:
        if not isinstance(result, dict):
            continue
        title = str(result.get("title", ""))
        if strip_site_suffix(title).lower() == wanted:
            return True
    return False


# Xapian query-syntax operator words. They are handed to libzim as they are
# (operators are not parsed, and the tool description says so);
# these only have to stay out of the *snippet* terms, where ``and``/``not``
# otherwise anchored the extract on nav junk (``* Diagnosis **and** Tests``)
# and got bolded as if they were content.
_QUERY_OPERATOR_WORDS = frozenset({"and", "or", "not", "xor", "near", "adj"})

# Xapian field prefixes libzim actually indexes. ``title:diabetes`` is one
# term to the searcher, but the snippet builder saw two words and bolded the
# FIELD NAME wherever "title" appeared in the article body. An allowlist
# rather than a generic ``^\w+:`` strip, so a prose query like ``3:1 ratio``
# survives intact.
_QUERY_FIELD_PREFIXES = frozenset({"title", "path"})


def _paging_span(*, offset: int, shown: int, next_offset: int, total_text: str) -> str:
    """The "Showing …" clause, in ONE coordinate system.

    v3.3.1 field report (fid 50). ``offset`` is a position in the ranked
    stream; the range counts RENDERED rows. They differ exactly when the
    canonical dedup collapsed query-string twins inside the page — on the
    shipped MedlinePlus archive, ``asthma`` renders 10 rows out of 12
    consumed and then recommends ``offset=12``. A caller who reads
    "Showing 1-10" and pages by ``offset=10`` — the only arithmetic that
    sentence supports — gets two rows it has already seen.

    fid 67 made the recommendation correct. This makes the sentence around
    it explain the number, by naming the scan span and the collapse
    alongside the rendered range. When nothing collapsed the two systems
    coincide and the wording is byte-identical to what it always was: a
    clause reconciling a discrepancy that does not exist is its own kind of
    noise.
    """
    shown_range = f"{offset + 1}-{offset + shown}"
    collapsed = (next_offset - offset) - shown
    if collapsed <= 0:
        return f"Showing {shown_range} of {total_text}"
    plural = "" if collapsed == 1 else "s"
    return (
        f"Showing {shown_range} of {total_text} "
        f"(scanned through {next_offset}; {collapsed} duplicate path{plural} "
        f"collapsed)"
    )


# Scraper output that a crawl files as an entry but a reader would never ask
# for: image-caption stubs, translation hubs and subtitle sidecars. v3.3.1
# field report (fid 71). Measured on the shipped MedlinePlus archive, 40 topic
# queries at limit=5, rate limiter and cache off so the sweep does not read its
# own throttling as clean pages: 26.1% of title-mode and 26.6% of suggest-mode
# rows are one of these, and 12.0% of fulltext rows, which a later change
# sinks too — see ``_perform_search``.
#
# ``/category/`` is deliberately ABSENT. On the IEP archive those pages are the
# encyclopedia's own topic index and the correct #1, at score 1.0, for
# "metaphysics", "philosophy of science", "feminist philosophy" and
# "continental philosophy" — the demote the finding proposed would have turned
# four right answers into wrong ones.
_CRAWL_ARTEFACT_RE = re.compile(
    r"(?:/imagepages/)"  # ency image-caption stubs
    r"|(?:/languages/)"  # per-language translation hubs
    r"|(?:\.srt$)",  # subtitle sidecars filed as entries
    re.IGNORECASE,
)
# ``/page/N/`` was in this set and has been REMOVED. It matched nothing on
# MedlinePlus and exactly two entries on the IEP archive, and both were false
# positives: ``category/m-and-e/metaphysics/page/2/`` is the continuation of
# the very topic index ``/category/`` is kept for — page 1 lists 50 articles,
# page 2 lists 19 more with zero overlap, and both score 1.0. "Index
# pagination is scraper output wherever it lives" was a reasonable-sounding
# rule that, measured, only ever threw away real content.


# A caller who ASKS for a translation wants the hub the demote above sinks.
# Review of the fulltext demote measured it on the shipped MedlinePlus archive:
# 700 "<topic> <language>" and "<topic> in <language>" queries over 50 hub
# topics, and the requested hub led 332 pages before the demote and 106 after,
# with an unrelated page taking #1 on most of the 226 it lost ("asthma in
# children chinese" -> Dong Quai), because fulltext matches the language word
# inside product names and citations. Title, suggest and ``tell me about``
# never surfaced the hub for that phrasing, so fulltext was the only answer.
#
# The words are MedlinePlus's languages plus the qualifiers and aliases people
# type next to them. "english" is deliberately absent: the archive IS English,
# so "<topic> english" asks for the article.
_TRANSLATION_LANGUAGES = (
    "albanian",
    "amharic",
    "arabic",
    "armenian",
    "bengali",
    "bosnian",
    "burmese",
    "cape verdean creole",
    "chinese",
    "chuukese",
    "dari",
    "farsi",
    "french",
    "german",
    "haitian creole",
    "hindi",
    "hmong",
    "ilocano",
    "indonesian",
    "italian",
    "japanese",
    "karen",
    "khmer",
    "kinyarwanda",
    "kirundi",
    "korean",
    "lao",
    "malay",
    "marshallese",
    "nepali",
    "oromo",
    "pashto",
    "pohnpeian",
    "polish",
    "portuguese",
    "punjabi",
    "russian",
    "samoan",
    "serbo-croatian",
    "somali",
    "spanish",
    "swahili",
    "tagalog",
    "thai",
    "tibetan",
    "tigrinya",
    "tongan",
    "turkish",
    "ukrainian",
    "urdu",
    "vietnamese",
    "yiddish",
    # Qualifiers and aliases: "chinese simplified", "traditional chinese",
    # "persian" for Farsi, "filipino" for Tagalog.
    "simplified",
    "traditional",
    "mandarin",
    "cantonese",
    "persian",
    "filipino",
)
# Hyphens split words as whitespace does, so "serbo-croatian" and "serbo
# croatian" are the same two-word phrase.
_QUERY_WORD_SPLIT_RE = re.compile(r"[\s-]+")
# Quotes a caller wraps a term in are not part of the word. Stripped at each
# word's EDGES, so "alzheimer's" keeps its apostrophe: without this, only the
# last word of the query lost its punctuation, and '"asthma" chinese' parsed
# while 'asthma "spanish"' did not.
_WORD_EDGE_QUOTES = "\"'`‘’“”«»"
# "in chinese language" asks what "in chinese" asks. The noun is dropped
# BEFORE the language scan and is never itself a language word, so "sign
# language" and "american sign language" still name a topic and ask for no
# translation: something must match the language list for anything to be
# exempt.
_TRANSLATION_LANGUAGE_NOUNS = ("language", "languages")
_TRANSLATION_REQUEST_FILLERS = ("in", "the")
_TRANSLATION_PHRASES = tuple(
    tuple(_QUERY_WORD_SPLIT_RE.split(name)) for name in _TRANSLATION_LANGUAGES
)
_NON_SLUG_CHARS_RE = re.compile(r"[^a-z0-9]")
# A topic hub is ``<host>/languages/<slug>.html``, and its slug is the topic
# lowercased with every non-alphanumeric character removed — "Alzheimer's
# Disease" -> ``alzheimersdisease``. Matched on the PATH: some stored titles
# are cut at the apostrophe ("Alzheimer"), the slug never is.
_TRANSLATION_HUB_RE = re.compile(r"/languages/([a-z0-9]+)\.html$", re.IGNORECASE)
# Pages under ``/languages/`` that are not a topic's hub: one portal per
# language ("Health Information in French"), the index of every language and
# two help pages. No query exempts these — "french in spanish" names a topic
# whose key is ``french``, and that is still not a request for the portal.
_LANGUAGES_NAVIGATION_SLUGS = frozenset(
    {
        *(_NON_SLUG_CHARS_RE.sub("", name) for name in _TRANSLATION_LANGUAGES),
        "chinesesimplifiedmandarindialect",
        "chinesetraditionalcantonesedialect",
        "languages",
        "display",
        "criteria",
    }
)


def requested_translation_topic(query: Optional[str]) -> Optional[str]:
    """The topic key of a query that asks for a translation, else ``None``.

    A query asks for one when, lowercased and stripped of surrounding
    whitespace, of trailing punctuation and of quotes at each word's edges,
    it ENDS with one or more language words — after an optional trailing
    "language" or "languages" — optionally preceded by "in" and "the", and a
    topic remains before them: "asthma in children chinese" ->
    ``asthmainchildren``, "Alzheimer's disease in Chinese?" ->
    ``alzheimersdisease``, "anemia in the chinese language" -> ``anemia``.
    The key is that topic with every non-alphanumeric character removed,
    which is how MedlinePlus spells a hub's slug.

    Suffix only, deliberately. "japanese encephalitis" and "german measles"
    lead with the language word and are asking about the disease; "chinese"
    and "in chinese" name no topic, so they ask for no topic's hub. The
    trailing noun is dropped, never matched: "sign language" and "american
    sign language" name a topic and ask for no translation.

    Words only, no query syntax. Xapian's operators are read as topic text,
    so "asthma AND chinese" asks for the hub of ``asthmaand``, which no
    archive has, and every artefact on that page is demoted as it was before
    this exemption existed. The cost of the limit is a demote that still
    fires, never a wrong row promoted.
    """
    if not query:
        return None
    text = query.strip().lower()
    cut = len(text)
    while cut and not text[cut - 1].isalnum():
        cut -= 1
    words = [
        word
        for word in (
            w.strip(_WORD_EDGE_QUOTES) for w in _QUERY_WORD_SPLIT_RE.split(text[:cut])
        )
        if word
    ]
    end = len(words)
    if end and words[end - 1] in _TRANSLATION_LANGUAGE_NOUNS:
        end -= 1
    language_scan_start = end
    while True:
        phrase = next(
            (
                p
                for p in _TRANSLATION_PHRASES
                if len(p) <= end and tuple(words[end - len(p) : end]) == p
            ),
            None,
        )
        if phrase is None:
            break
        end -= len(phrase)
    if end == language_scan_start:
        return None
    while end and words[end - 1] in _TRANSLATION_REQUEST_FILLERS:
        end -= 1
    return _NON_SLUG_CHARS_RE.sub("", "".join(words[:end])) or None


def _is_requested_translation_hub(path: str, topic: str) -> bool:
    """Whether ``path`` is the hub of ``topic`` (a key from
    ``requested_translation_topic``) — never a language portal."""
    match = _TRANSLATION_HUB_RE.search(path)
    if match is None:
        return False
    slug = match.group(1).lower()
    return slug == topic and slug not in _LANGUAGES_NAVIGATION_SLUGS


def crawl_artefact_classifier(
    query: Optional[str] = None,
) -> Callable[[str], bool]:
    """``is_crawl_artefact`` for one query, parsed once: the predicate a
    demote applies to every row of a page."""
    topic = requested_translation_topic(query)

    def sinks(path: str) -> bool:
        if not path or not _CRAWL_ARTEFACT_RE.search(path):
            return False
        return topic is None or not _is_requested_translation_hub(path, topic)

    return sinks


def is_crawl_artefact(path: str, query: Optional[str] = None) -> bool:
    """Whether ``path`` is scraper output rather than an article.

    Shape only: no archive access, so this is safe to call inside a ranking
    loop. See ``_CRAWL_ARTEFACT_RE`` for what is deliberately excluded.

    ``query`` is the search the row answers. When it asks for a translation
    of a topic (``requested_translation_topic``), that topic's hub is not an
    artefact for this query; every other artefact — image stubs, subtitle
    sidecars, other topics' hubs, the language portals — still is. ``None``
    classifies on the path alone. A loop over rows should build
    ``crawl_artefact_classifier(query)`` once instead of calling this.
    """
    return crawl_artefact_classifier(query)(path)


def demote_crawl_artefacts(
    rows: List[Dict[str, Any]], query: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Sink crawl artefacts below real articles, stably, dropping nothing.

    A DEMOTE, not a filter: every row the caller would have had is still
    there, and relative order inside each group is the archive's own ranking,
    which this has no opinion about.

    ``query`` is the search the page answers — at every call site, the string
    that site's cache key is built from, so a cached page cannot disagree with
    a cold one. A hub the query asks for (see ``is_crawl_artefact``) is simply
    not demoted: it keeps the place the archive ranked it at, and is never
    promoted past an article that ranked above it.

    Never apply it upstream of a consumer that reads the list as
    score-descending. The title surface's promotion probes read
    ``results[0]`` under a score gate, and demoting before them blanks the
    probe and lets a weaker fallback pass be hoisted to rank 1 at a
    fabricated score of 1.0 — so title mode demotes at its response edge.
    Fulltext rows carry no score and no consumer reads their order as one,
    so fulltext demotes where the page is assembled, before it is cached;
    anything that reorders such a page afterwards (a splice, a rerank) has
    to apply it again.

    A page whose rows are ALL artefacts therefore comes back in its original
    order — not by a special case, but because partitioning a list and
    concatenating the halves in order reproduces it. An explicit
    "all artefacts" guard here would be unreachable: it was written, and the
    mutation that deleted it changed no behaviour at all.
    """
    if not rows:
        return rows
    sinks = crawl_artefact_classifier(query)
    flags = [sinks(str(r.get("path", ""))) for r in rows]
    if not any(flags):
        return rows
    return [r for r, f in zip(rows, flags) if not f] + [
        r for r, f in zip(rows, flags) if f
    ]


def lead_with_a_title(rows: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    """Put the page whose title says most of ``query`` first, if none of it leads.

    The index takes "renew" and "renewable" for one word, so "how do I renew my
    passport" led with "Renewable energy". The archive's order stands whenever
    its first title says anything of what was asked: it knows more than titles.
    """
    asked = subject_words(query)
    if len(asked) < 2 or not rows:
        return rows
    titles = [str(row.get("title") or "") for row in rows]
    said = [share_said(asked, title) for title in titles]
    if said[0] or max(said) < 0.5:
        return rows
    # Of two that say as much, the one that says little else.
    at = max(range(len(rows)), key=lambda n: (said[n], -len(titles[n].split()), -n))
    return [rows[at], *rows[:at], *rows[at + 1 :]]


def _a_title_holds(archive: Archive, query: str) -> bool:
    """Whether some title has every word of ``query``, small ones included."""
    try:
        titles = _zim_ops_mod.SuggestionSearcher(archive).suggest(query)
        return bool(titles.getEstimatedMatches() > 0)
    except Exception as e:
        logger.debug(f"title check failed for {query!r}: {e}")
        return False


def _index_query(archive: Archive, query: str) -> Any:
    """The full-text query for what the caller typed.

    A question is searched by its subject (``search_words``), unless a title
    holds the whole of it: "What Is Love" and "How Do I Live" are songs, and
    Stack Exchange titles are questions themselves. Those are found by all of
    their words, and lost among other pages without the small ones.
    """
    words = search_words(query)
    if words != query and _a_title_holds(archive, query):
        words = query
    return _zim_ops_mod.Query().set_query(words)


def _snippet_query(query: str) -> Optional[str]:
    """``query`` without Boolean-operator words, for snippet selection.

    ``(insulin) AND (NOT glucose)`` -> ``insulin glucose``: operator words
    go, grouping/quoting punctuation is peeled off the words that stay
    (inner hyphens as in ``insulin-like`` survive), and a known field prefix
    is dropped (``title:diabetes`` -> ``diabetes``). Returns ``None`` when
    nothing remains, so the caller falls back to the lead paragraph.

    A TRAILING ``*`` is deliberately kept: it tells the highlighter to bold
    the whole word the stemmer actually matched (``climat*`` -> **climate**)
    instead of hunting a literal "climat" that never occurs in prose.
    """
    kept = []
    for word in query.split():
        bare = word.strip("()\"'+-*")
        # ``rstrip`` the closing grouping/quoting characters first, so the
        # marker is still seen in ``(climat*)``.
        if bare and word.rstrip("()\"'").endswith("*"):
            bare += "*"
        head, sep, tail = bare.partition(":")
        if sep and tail and head.lower() in _QUERY_FIELD_PREFIXES:
            bare = tail
        # ``rstrip("*")`` on the operator test, or ``and*`` slips past the
        # filter and gets bolded as content.
        if bare and bare.rstrip("*").lower() not in _QUERY_OPERATOR_WORDS:
            kept.append(bare)
    return " ".join(kept) or None


# Shortest shared prefix that counts as a common stem in the relevance
# proxy: ``diabet``/``diabetes`` and ``symptom``/``symptoms`` share one,
# ``cat``/``catalogue`` do not.
_RELEVANCE_STEM_MIN_LEN = 4


def _fold_for_relevance(text: str) -> str:
    """NFKD-fold ``text`` so ``Gödel`` tokenises as ``godel``, not ``del``."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _tokens_share_a_stem(query_tokens: set, result_tokens: set) -> bool:
    """Whether any query token matches a result token modulo inflection.

    Xapian's English stemmer and ``*`` wildcards both match on a stem,
    so ``diabet*`` and ``symptoms`` legitimately retrieve ``Diabetes`` and
    ``Symptom``. Accept an exact token or a shared prefix at least
    ``_RELEVANCE_STEM_MIN_LEN`` long where one token extends the other.
    """
    if query_tokens & result_tokens:
        return True
    for q in query_tokens:
        for r in result_tokens:
            short, long_ = (q, r) if len(q) <= len(r) else (r, q)
            if len(short) >= _RELEVANCE_STEM_MIN_LEN and long_.startswith(short):
                return True
    return False


def _all_results_weakly_match(results: List[Dict[str, Any]], query: str) -> bool:
    """Return True iff NONE of the search results carry any query token.

    libzim's Python binding doesn't expose per-result BM25 scores, so we
    use a cheap proxy: when no result's path or title shares a meaningful
    token with the query, every hit is contextually weak even though
    Xapian found *something*. The signal feeds ``reason=low_relevance``
    on the response so the model can pivot (try alt spellings, broaden
    the query) rather than treat noisy results as authoritative.

    Both sides are diacritic-folded and compared modulo a shared stem,
    matching what Xapian itself did to produce the hits: ``diabet*`` and
    ``Godel`` used to flag the very Diabetes / Gödel articles they asked
    for, telling the model to distrust the best possible results.

    Returns False when ``results`` is empty (callers gate on
    ``total_results > 0`` so empty lists never reach this path; defensive).
    """
    if not results:
        return False
    query_tokens = tokenize_for_relevance(_fold_for_relevance(search_words(query)))
    if not query_tokens:
        return False
    for r in results:
        haystack = f"{r.get('path', '')} {r.get('title', '')}"
        r_tokens = tokenize_for_relevance(_fold_for_relevance(haystack))
        if _tokens_share_a_stem(query_tokens, r_tokens):
            return False
    return True


def _format_filtered_response(
    query: str,
    filter_text: str,
    results: List[Dict[str, Any]],
    scan: _FilteredScanState,
    total_results: int,
    offset: int,
    limit: int,
    *,
    display_query: Optional[str] = None,
    resume_offset: Optional[int] = None,
) -> str:
    """Render the human-readable response body, header, and pagination footer.

    Post-b1 P3-D1: ``display_query`` overrides ``query`` in the user-
    facing echo string. ``query`` is the matched form (lowercased by
    Sub-D-2 Rule 1); ``display_query`` is the original-case form so
    the caller sees the casing they typed.

    ``resume_offset`` overrides the next-page offset hint for callers
    whose ``scan`` is synthesised (the canonical-splice path, where the
    synthetic ``filtered_count`` also counts the spliced row); when
    ``None`` the hint is ``scan.filtered_count`` — the consumed-slot
    resume point the JSON cursor encodes.
    """
    capped_note = (
        f" (filtered from first {scan.scanned} of " f"~{total_results} unfiltered hits)"
        if scan.scan_cap_hit
        else ""
    )
    # When ``filtered_count`` is a lower bound, surface that with a ``+``
    # suffix so callers don't mistake it for the final count.
    total_filtered_text = (
        f"{scan.filtered_count}+"
        if scan.total_filtered_is_lower_bound
        else str(scan.filtered_count)
    )
    echo_query = display_query if display_query else query

    parts: List[str] = [
        f'Found {total_filtered_text} filtered matches for "{echo_query}"'
        f"{filter_text}, "
        f"showing {offset + 1}-{offset + len(results)}{capped_note}:\n\n",
    ]
    # P3-D1 contract defence: callers may pass an active namespace /
    # content_type filter so per-result rows without those keys still
    # render meaningful labels. The data builder now populates these
    # fields (P3-D1 fix), but defensive .get() guards historical /
    # synthetic paths that surface namespace-less rows.
    filter_namespace_fallback = ""
    filter_content_type_fallback = ""
    if "namespace=" in filter_text:
        # ``filter_text`` is " (filters: namespace=C, content_type=text/html)"
        # — extract the namespace token for the fallback label.
        ns_seg = filter_text.split("namespace=", 1)[1]
        filter_namespace_fallback = ns_seg.split(",", 1)[0].rstrip(")").strip()
    if "content_type=" in filter_text:
        ct_seg = filter_text.split("content_type=", 1)[1]
        filter_content_type_fallback = ct_seg.split(",", 1)[0].rstrip(")").strip()
    for i, result in enumerate(results):
        parts.append(f"## {offset + i + 1}. {result['title']}\n")
        parts.append(f"Path: {result['path']}\n")
        ns_label = result.get("namespace") or filter_namespace_fallback or "?"
        ct_label = result.get("content_type") or filter_content_type_fallback or "?"
        parts.append(f"Namespace: {ns_label}\n")
        parts.append(f"Content Type: {ct_label}\n")
        # A11 post-a11 L3: same canonical-title-match badge handling as
        # ``_format_search_text`` so filtered-search results that pick
        # up the splice (post-a11 H2) use the same shape as plain search.
        snippet = result.get("snippet", "")
        if snippet == CANONICAL_TITLE_MATCH_SNIPPET:
            parts.append("Match type: canonical title match\n\n")
        else:
            parts.append(f"Snippet: {snippet}\n\n")

    parts.append("---\n")
    # More pages exist exactly when the scan stopped early — the same
    # ``done`` semantics ``search_with_filters_data`` encodes, including
    # the capped-scan-with-no-rows terminator. Display-space arithmetic
    # (``offset + len(results) < filtered_count``) miscounts when failed
    # candidates consumed slots inside the window: it advertised phantom
    # next pages on exhausted scans.
    has_more = scan.total_filtered_is_lower_bound and not (
        scan.scan_cap_hit and not results
    )
    # Compact one-liner footer (v1.2.0+). The previous 3-4 line block (with a
    # base64 cursor blob spelled out alongside the offset hint) added ~50
    # tokens to every search response that the agentic loop then re-prompt-
    # eval'd on every subsequent turn. The cursor parameter is still an
    # accepted input — it's just no longer advertised in the response, since
    # an LLM keeping the conversation context can pass ``offset`` and re-
    # supply the original query without losing any information.
    if has_more:
        # Resume after the last slot the scan consumed (mirrors the ``o``
        # the JSON cursor encodes); ``offset + limit`` lands inside the
        # previous page's window when failed candidates consumed slots.
        next_offset = (
            resume_offset if resume_offset is not None else scan.filtered_count
        )
        parts.append(
            _paging_span(
                offset=offset,
                shown=len(results),
                next_offset=next_offset,
                total_text=total_filtered_text,
            )
            + f" — pass `offset={next_offset}` for the next page\n"
        )
        # A14: when the result set is much larger than a small model can
        # productively page through, nudge toward refining the query
        # instead. Mid-tier hit counts otherwise get no guidance — the O2
        # saturation warning only fires at ≥1M hits (stop-word collisions).
        if _is_large_result_set(scan.filtered_count, len(results)):
            parts.append(_refinement_nudge() + "\n")
    else:
        parts.append(
            f"Showing {offset + 1}-{offset + len(results)} "
            f"of {total_filtered_text} (end of results)\n"
        )
    return "".join(parts)


# A14: threshold above which the response surfaces a refinement nudge
# alongside the next-page hint. Picked so that a 3-result page facing
# >65× more results triggers the nudge — well below the 1M stop-word
# saturation O2 threshold but high enough to avoid nagging on normal
# topical searches (10-100 hits).
_REFINEMENT_NUDGE_TOTAL_THRESHOLD = 200
_REFINEMENT_NUDGE_PAGE_RATIO = 20  # total ≥ page_size × ratio


def _is_large_result_set(total: int, page_size: int) -> bool:
    """Return True when the unpaged total is large enough that mechanical
    paging is unlikely to be productive for a small model. Used to decide
    whether to attach the refinement nudge to the pagination footer.
    """
    if page_size <= 0:
        return False
    return (
        total >= _REFINEMENT_NUDGE_TOTAL_THRESHOLD
        and total >= page_size * _REFINEMENT_NUDGE_PAGE_RATIO
    )


def _refinement_nudge() -> str:
    """One-line nudge appended to large-result-set pagination footers.

    Keep this terse — every byte costs the agentic loop on each turn.
    """
    return (
        "Tip: result set is large — try refining with a quoted phrase or a "
        "more specific term instead of paging through all hits."
    )


class _Added(NamedTuple):
    """What ``_add_passages`` did to a page of results."""

    rows: int = 0
    hint: str = ""
    # Unset while the archive is still being read, so the page is not kept.
    complete: bool = True
    # Whether there is more text than the archive's index has, and it was read.
    searched: bool = False


class _SearchMixin:
    """Search, suggestion, and title-resolution methods for ZimOperations.

    Attributes below are provided by the concrete ``ZimOperations`` class
    that mixes this in; they're declared at the type-checker level so the
    mixin's method bodies type-check against the same surface.
    """

    # Attributes contributed by ZimOperations.__init__.
    if TYPE_CHECKING:
        config: "OpenZimMcpConfig"
        path_validator: "PathValidator"
        cache: "OpenZimMcpCache"
        content_processor: "ContentProcessor"
        _passage_indexes: "PassageIndexes"

        def _validate_zim_path(self, zim_file_path: str) -> Path:
            """Resolve via ``_ArchiveAccessMixin`` on the concrete coordinator."""

        def list_zim_files_data(
            self, name_filter: Optional[str] = None
        ) -> List[Dict[str, Any]]:
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

        # Resolve via the content mixin; declared here for type checking.
        def _get_entry_snippet(
            self,
            entry: Any,
            query: Optional[str] = None,
            *,
            snippet_length: Optional[int] = None,
            max_paragraphs: Optional[int] = None,
            validated_path: Optional[str] = None,
            archive: Optional[Archive] = None,
        ) -> str:
            """Resolve via ``_ContentMixin`` on the concrete coordinator."""

        def _resolve_preset_for_open_archive(
            self, archive: Archive, validated_path: Optional[str] = None
        ) -> "Tuple[Optional[ArchivePreset], Optional[str]]":
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

        # Resolve via the namespace mixin; declared here for type checking.
        def _search_the_map(
            self,
            archive: Archive,
            path: Path,
            query: str,
            *,
            most: int,
            start_index: bool,
            only_near: bool = False,
        ) -> Optional[MapMatches]: ...

        def _map_row(
            self, archive: Archive, path: Path, found: Any, origin: Any
        ) -> Dict[str, Any]: ...

        def _canonicalise_namespace(self, namespace: str) -> str:
            """Resolve via ``_NamespaceMixin`` on the concrete coordinator."""

    def search_zim_file(
        self,
        zim_file_path: str,
        query: str,
        limit: Optional[int] = None,
        offset: int = 0,
        *,
        display_query: Optional[str] = None,
    ) -> str:
        """Markdown-rendered search result (legacy surface).

        See ``search_zim_file_data`` for the structured variant. This wrapper
        is retained so existing callers (and tests) that consume the rendered
        text keep working unchanged.

        Args:
            zim_file_path: Path to the ZIM file
            query: Search query term (lowercased upstream by Sub-D-2 Rule 1)
            limit: Maximum number of results to return
            offset: Result starting offset (for pagination)
            display_query: Optional original-case form of ``query`` for
                user-facing echo strings (post-b1 P3-D1). The search
                backend matches case-insensitively, so this only
                affects the rendered ``Found N matches for "X"`` /
                ``No results found for "X"`` strings.

        Returns:
            Search result text

        Raises:
            OpenZimMcpArchivePathError: If the ZIM file is missing or not an archive
            OpenZimMcpArchiveError: If search operation fails
        """
        payload = self.search_zim_file_data(zim_file_path, query, limit, offset)
        return self._format_search_text(payload, display_query=display_query)

    def search_zim_file_data(
        self,
        zim_file_path: str,
        query: str,
        limit: Optional[int] = None,
        offset: int = 0,
        *,
        cursor_archive_identity: Optional[str] = None,
        start_index: bool = True,
    ) -> "SearchResponse":
        """Structured variant of ``search_zim_file``.

        Returns the raw search payload as a Python dict so MCP tool functions
        and aggregators (``search_all``) can hand it straight to the SDK's
        structured-output path without the json.dumps + re-parse round trip
        the legacy string variant required.

        ``cursor_archive_identity`` is the ``s.ai`` value decoded from a
        resumed cursor. When supplied, it must match the current archive's
        identity or the call is rejected — same anti-cross-archive guard
        as ``walk_namespace`` / ``extract_article_links``.

        ``start_index`` unset keeps a search of every archive from indexing the
        maps and reading the subtitles among them.

        Raises:
            OpenZimMcpArchivePathError: If the ZIM file is missing or not an archive
            OpenZimMcpArchiveError: If search operation fails
            OpenZimMcpValidationError: If a cursor was issued for a different archive
        """
        if limit is None:
            limit = self.config.content.default_search_limit

        # Validate and resolve file path
        validated_path = self._validate_zim_path(zim_file_path)

        # Cursor integrity: reject cursors issued against a different archive
        # (cf. pagination.py module docstring — search_zim_file is in the list
        # of tools that must verify ``s.ai`` on resume).
        if cursor_archive_identity is not None:
            from openzim_mcp.pagination import Cursor as _CursorClass
            from openzim_mcp.pagination import (
                CursorMismatchError,
                archive_identity,
            )

            try:
                _CursorClass.verify_archive_identity(
                    cast("Any", {"ai": cursor_archive_identity}),
                    expected=archive_identity(validated_path),
                    tool="search_zim_file",
                )
            except CursorMismatchError as e:
                raise OpenZimMcpValidationError(str(e)) from e

        # Empty / whitespace-only query: surface a structured reason so the
        # model can self-correct without parsing an error envelope.
        if not query or not query.strip():
            empty_payload: Dict[str, Any] = {
                "query": query,
                "results": [],
                "next_cursor": None,
                "total": 0,
                "done": True,
                "page_info": {
                    "offset": offset,
                    "limit": limit,
                    "returned_count": 0,
                },
            }
            return cast(
                "SearchResponse", attach_meta(empty_payload, reason="bad_query")
            )

        # Cache key bumped to v2b (Phase B) so v1.x cached responses (old shape)
        # don't leak through after the upgrade, then to v2c when the page
        # gained canonical-path dedup, ``page_info.source_consumed`` and
        # ``_snippet_query`` anchoring — a persisted v2b payload would keep
        # re-serving the duplicate-laden page for its TTL. v2d: a question is
        # searched by its subject (``search_words``). The stat token
        # (mtime_ns:size) invalidates results when the archive is replaced in
        # place (archive_stat_token contract).
        from openzim_mcp.bundle import archive_stat_token

        cache_key = (
            f"search_v2e:{validated_path}:"
            f"{archive_stat_token(validated_path)}:{query}:{limit}:{offset}"
        )
        cached_result = self.cache.get(cache_key)
        if cached_result is not None:
            logger.debug(f"Returning cached search dict for query: {query}")
            return cast("SearchResponse", cached_result)

        try:
            with _zim_ops_mod.zim_archive(validated_path) as archive:
                # Explicit precheck: an archive with no full-text (Xapian)
                # index can't be searched — surface the structured reason
                # rather than constructing a Searcher just to catch the
                # resulting RuntimeError. Authoritative and message-format
                # independent (the old string-match on the exception text
                # didn't even match libzim's current wording).
                on_map = self._search_the_map(
                    archive,
                    validated_path,
                    query,
                    most=offset + limit + 1,
                    start_index=start_index,
                    only_near=bool(archive.has_fulltext_index),
                )
                if on_map is not None:
                    return self._map_search_response(
                        archive,
                        validated_path,
                        query,
                        on_map,
                        limit=limit,
                        offset=offset,
                    )
                if not archive.has_fulltext_index:
                    return self._search_titles_only(
                        archive,
                        validated_path,
                        query,
                        limit=limit,
                        offset=offset,
                        start_index=start_index,
                    )
                # Resolve the archive-type preset once using the already-open
                # archive handle (avoids a second archive open for metadata).
                # Synthesize uses a different passage path, so it is unaffected.
                # Defensive fallback is inside _resolve_preset_for_open_archive.
                preset, applied_type = self._resolve_preset_for_open_archive(
                    archive, str(validated_path)
                )
                payload, total_results = self._perform_search(
                    archive,
                    query,
                    limit,
                    offset,
                    validated_path=validated_path,
                    snippet_length=(
                        preset.snippet_length if preset is not None else None
                    ),
                    max_paragraphs=(
                        preset.max_paragraphs if preset is not None else None
                    ),
                )
                if total_results == 0:
                    # No article has it, but it may be the name of a shop.
                    on_map = self._search_the_map(
                        archive,
                        validated_path,
                        query,
                        most=offset + limit + 1,
                        start_index=start_index,
                    )
                    if on_map is not None and on_map.found:
                        return self._map_search_response(
                            archive,
                            validated_path,
                            query,
                            on_map,
                            limit=limit,
                            offset=offset,
                        )
                added = self._add_passages(
                    archive, validated_path, query, payload, start=start_index
                )
            total_results += added.rows
            logger.debug(f"Search completed: query='{query}', results found")
            reason: Optional[str] = "0_hits" if total_results == 0 else None

            # H9: when Xapian returned hits but NONE of them carry the
            # query terms in title or path, flag the response as
            # ``low_relevance`` so callers can act (the snippet was
            # built from the lead paragraph and the user almost
            # certainly wanted something else). libzim's Python binding
            # doesn't surface per-result BM25 scores, so we use a
            # cheap proxy: if no result token-matches the query, all
            # hits are weak. The same alt_spelling / alt_archive
            # suggestion pool that powers ``0_hits`` is surfaced.
            if reason is None and total_results > 0 and not added.rows:
                if _all_results_weakly_match(payload.get("results", []), query):
                    reason = "low_relevance"

            # Zero-hit and low-relevance suggestions (Phase A item #4).
            # Sourced in priority order:
            # 1. ``alt_spelling`` from SuggestionSearcher partial matches —
            #    typo correction on the query against the title index.
            # 2. ``alt_archive`` — other open ZIM files whose basename matches a
            #    query token. Last-resort hint when the term itself is correct
            #    but the article lives in a different archive.
            suggestions: List[Dict[str, str]] = []
            if reason in ("0_hits", "low_relevance"):
                limit_n = self.config.search.structured_suggestions_limit
                # alt_spelling first (priority 1 per spec). Gate the
                # archive re-open to ``0_hits`` only — when the user
                # already has some hits (low_relevance), an extra
                # archive open per query doubles the cost for an
                # informational signal. low_relevance still gets the
                # cheap alt_archive path below.
                if reason == "0_hits":
                    try:
                        with _zim_ops_mod.zim_archive(validated_path) as archive:
                            sugg_searcher = _zim_ops_mod.SuggestionSearcher(archive)
                            sugg = sugg_searcher.suggest(query)
                            # Cap at 2x the structured limit to give room for de-dup
                            # against the query itself; SuggestionSearcher results
                            # include exact matches that we don't want to surface.
                            candidates = [
                                _suggestion_display_title(archive, str(p))
                                for p in sugg.getResults(0, max(limit_n * 2, 5))
                            ]
                        q_lower = query.lower()
                        seen: set[str] = set()
                        for candidate in candidates:
                            if not candidate:
                                continue
                            # M32: paths preserve title underscores
                            # (``Photosynthesis_(biology)``); humanize back
                            # to spaces so the rendered footer
                            # (`` `suggestions for Photosynthesis (biology)` ``)
                            # is something a model can reuse verbatim as a
                            # query. The lowercase de-dup key uses the
                            # humanized form so ``Foo_Bar`` and ``Foo Bar``
                            # collapse.
                            title = candidate.replace("_", " ")
                            title_lower = title.lower()
                            if title_lower == q_lower or title_lower in seen:
                                continue
                            seen.add(title_lower)
                            suggestions.append({"type": "alt_spelling", "value": title})
                            if len(suggestions) >= limit_n:
                                break
                    except Exception as e:
                        logger.debug(f"alt_spelling suggestion build failed: {e}")

                    # v3.3.1 field report (fid 60): ``SuggestionSearcher`` is
                    # a title-PREFIX matcher, so it structurally cannot
                    # correct a typo — ``diabetis`` and ``asprin`` came back
                    # with no ``suggestions`` key at all, while
                    # ``mode='title'`` recovered the identical query through
                    # its case-ladder + Levenshtein-1 sweep. Reuse that sweep
                    # rather than leaving the miss unrecoverable. Gated to
                    # the branch that already pays an archive re-open, and
                    # only when the prefix pass found nothing.
                    if not suggestions:
                        suggestions.extend(
                            self._alt_spellings_from_title_index(
                                validated_path, query, limit=limit_n
                            )
                        )

                # alt_archive (priority 3) — fill remaining slots.
                if len(suggestions) < limit_n:
                    try:
                        files = self.list_zim_files_data()
                        q_lower = query.lower()
                        # Tokens of length >= 4 only (avoids matching "in", "the").
                        q_tokens = [tok for tok in q_lower.split() if len(tok) >= 4]
                        for f in files:
                            file_path_str = str(f.get("path", ""))
                            if file_path_str == str(validated_path):
                                continue  # skip current archive
                            stem = Path(file_path_str).stem
                            if any(tok in stem.lower() for tok in q_tokens):
                                suggestions.append(
                                    {"type": "alt_archive", "value": stem}
                                )
                                if len(suggestions) >= limit_n:
                                    break
                    except Exception as e:
                        logger.debug(f"alt_archive suggestion build failed: {e}")

            # ``truncated`` on a budget-capped page: the caller asked for
            # ``limit`` rows and is getting fewer, with more available. The
            # sweep found the opposite reported — ``truncated: false`` on a
            # 247,856-token body — which actively tells a client nothing was
            # cut. There is no ``content_chars`` continuation here: search
            # resumes by ``offset``, not by byte offset, so ``more_at_offset``
            # stays absent and the resume point rides ``page_info``.
            with_meta = attach_meta(
                payload,
                reason=reason,
                suggestions=suggestions if suggestions else None,
                preset_applied=applied_type,
                truncated=bool(payload["page_info"].get("budget_truncated")),
            )
            # Cache the meta-attached payload so cold vs warm reads are
            # bit-identical. Skip the cache for zero-hit responses
            # because libzim's lazy index warm-up can return 0 matches
            # transiently — TTL-caching "no results" would mask the
            # index becoming ready (also, the suggestions block depends
            # on freshly-enumerated alt_archive candidates).
            if added.hint:
                with_meta["_meta"]["hint"] = added.hint
            if total_results > 0 and added.complete:
                self.cache.set(cache_key, with_meta)
            return cast("SearchResponse", with_meta)

        except OpenZimMcpArchiveError:
            # Missing-fulltext-index is now handled by the explicit precheck
            # above; any OpenZimMcpArchiveError here is a genuine failure.
            # Inner helper already raised a typed archive error with full
            # context — don't re-wrap and double the message prefix.
            raise
        except Exception as e:
            logger.error(f"Search failed for {validated_path}: {e}")
            raise OpenZimMcpArchiveError(f"Search operation failed: {e}") from e

    def _search_titles_only(
        self,
        archive: Archive,
        validated_path: Path,
        query: str,
        *,
        limit: int,
        offset: int,
        start_index: bool = True,
    ) -> "SearchResponse":
        """Answer a search from titles when the archive has no full-text index.

        Map archives (#524) name their towns in the title index and ship no
        other, so an empty page here told a caller the town was not there. The
        ``no_xapian_index`` reason stays on every page, hits or not: titles are
        all that was searched, and a miss says nothing about the text. Unless
        what the pages say is beside them, as with the simulations of PhET, and
        all of that was searched too.

        Not cached here: ``find_entry_by_title_data`` caches the lookup.
        """
        window = min(offset + limit, _UNPAGED_LIMIT_CAP)
        found = self._titles_for(validated_path, query, window)
        matches = found["results"]
        if not matches:
            nothing: Dict[str, Any] = _no_fulltext_index_payload(
                query, offset=offset, limit=limit
            )
            added = self._add_passages(
                archive, validated_path, query, nothing, start=start_index
            )
            if added.searched:
                return self._with_passages(nothing, added)
            empty = attach_meta(
                _no_fulltext_index_payload(query, offset=offset, limit=limit),
                reason="no_xapian_index",
            )
            return cast("SearchResponse", empty)
        rows = [
            self._search_result_row(
                archive,
                match["path"],
                rank=rank,
                query=query,
                snippet_length=None,
                max_paragraphs=None,
                validated_path=validated_path,
            )
            for rank, match in enumerate(matches[offset:], start=offset + 1)
        ]
        done = found["done"]
        page_info: Dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "returned_count": len(rows),
        }
        next_cursor: Optional[str] = None
        if not done:
            page_info["total_is_lower_bound"] = True
            if window < _UNPAGED_LIMIT_CAP:
                page_info["next_offset"] = window
                next_cursor = self._search_page_cursor(
                    query, limit=limit, last_index=window, validated_path=validated_path
                )
        page: Dict[str, Any] = {
            "query": query,
            "results": rows,
            "next_cursor": next_cursor,
            "total": len(matches),
            "done": done,
            "page_info": page_info,
        }
        added = self._add_passages(
            archive, validated_path, query, page, start=start_index
        )
        if added.searched:
            return self._with_passages(page, added)
        payload = attach_meta(
            page,
            reason="no_xapian_index",
            suggestions=found["_meta"].get("suggestions"),
        )
        payload["_meta"]["hint"] = _TITLES_ONLY_HINT
        return cast("SearchResponse", payload)

    @staticmethod
    def _with_passages(page: Dict[str, Any], added: "_Added") -> "SearchResponse":
        """A page of titles once what the pages say was searched as well."""
        payload = attach_meta(page, reason=None if page["results"] else "0_hits")
        if added.hint:
            payload["_meta"]["hint"] = added.hint
        return cast("SearchResponse", payload)

    def _titles_for(
        self, validated_path: Path, query: str, limit: int
    ) -> "FindEntryResponse":
        """Entries by title, with "where is" taken off when that finds none."""
        found = self.find_entry_by_title_data(str(validated_path), query, limit=limit)
        if not found["results"]:
            subject = _WHERE_IS_RE.sub("", query).rstrip(" ?")
            if subject and subject != query:
                found = self.find_entry_by_title_data(
                    str(validated_path), subject, limit=limit
                )
        return found

    def _map_search_response(
        self,
        archive: Archive,
        validated_path: Path,
        query: str,
        on_map: MapMatches,
        *,
        limit: int,
        offset: int,
    ) -> "SearchResponse":
        """A page of what a map has: pages of its towns, then the rest by name.

        Not cached here: the title lookup and the index of the map are.
        """
        window = offset + limit
        pages: List[Any] = []
        pages_done, suggestions = True, None
        if on_map.origin is None:
            titles = self._titles_for(
                validated_path, query, min(window, _UNPAGED_LIMIT_CAP)
            )
            pages, pages_done = titles["results"], titles["done"]
            suggestions = titles["_meta"].get("suggestions")
            if on_map.found:
                pages = [p for p in pages if p.get("match_type") != "typo_corrected"]
        # A title search has no second page. Past its limit the towns come from
        # the map like everything else.
        capped = not pages_done and window >= _UNPAGED_LIMIT_CAP
        # The page of a town stands for its label.
        have_pages = {fold_name(page["title"]) for page in pages}

        def without_pages(matches: MapMatches) -> List[Any]:
            return [
                item
                for item in matches.found
                if item.layer != "place"
                or have_pages.isdisjoint(map(fold_name, item.label.split(" / ")))
            ]

        named = without_pages(on_map)
        # What was left out may have taken the place of others.
        while (
            not on_map.complete
            and len(named) < len(on_map.found)
            and len(pages) + len(named) <= window
        ):
            more = self._search_the_map(
                archive,
                validated_path,
                query,
                most=2 * len(on_map.found),
                start_index=False,
            )
            if more is None or len(more.found) <= len(on_map.found):
                break
            on_map, named = more, without_pages(more)
        rows = [
            self._search_result_row(
                archive,
                page["path"],
                rank=rank,
                query=query,
                snippet_length=None,
                max_paragraphs=None,
                validated_path=validated_path,
            )
            for rank, page in enumerate(pages[offset:window], start=offset + 1)
        ]
        if pages_done or capped:
            first = max(0, offset - len(pages))
            rows += [
                self._map_row(archive, validated_path, item, on_map.origin)
                for item in named[first : max(0, window - len(pages))]
            ]
        total = len(pages) + len(named)
        done = pages_done and total <= window
        page_info: Dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "returned_count": len(rows),
        }
        next_cursor: Optional[str] = None
        if not done or not on_map.complete:
            page_info["total_is_lower_bound"] = True
        if rows and not done and (total > window or not capped):
            page_info["next_offset"] = window
            next_cursor = self._search_page_cursor(
                query, limit=limit, last_index=window, validated_path=validated_path
            )
        reason: Optional[str] = None if total else "0_hits"
        hint = on_map.hint
        if not on_map.indexed and on_map.origin is None:
            reason = "no_xapian_index"
        elif not total and not hint:
            hint = (
                "Nothing on this map has that name. Search for a kind of place, such "
                "as `cafes near <place>`, or ask `zim_query` what is near a place."
            )
        payload = attach_meta(
            {
                "query": query,
                "results": rows,
                "next_cursor": next_cursor,
                "total": total,
                "done": done,
                "page_info": page_info,
            },
            reason=reason,
            suggestions=suggestions,
        )
        if hint:
            payload["_meta"]["hint"] = hint
        return cast("SearchResponse", payload)

    def _add_passages(
        self,
        archive: Archive,
        validated_path: Path,
        query: str,
        payload: Dict[str, Any],
        *,
        start: bool,
    ) -> "_Added":
        """Fill up a page of results with other pages that hold the words.

        Talks, PDFs, lessons: what ``passages`` reads and the archive's index lacks.

        The archive's own results stay first. A page they fill is not touched,
        and neither is any page after the first, so paging works as before.
        """
        rows, page_info = payload["results"], payload["page_info"]
        room = page_info["limit"] - len(rows)
        if page_info["offset"] or not payload["done"] or room <= 0:
            return _Added()
        try:
            index = self._passage_indexes.get(archive, validated_path, start=start)
            if index is None:
                return _Added()
            # Whether it is all there, as of before it was searched.
            complete = index.finished.is_set()
            known = {row["path"] for row in rows}
            found, count = index.find(search_words(query), known, room)
        except Exception as e:
            logger.warning(f"could not search the passages of {validated_path}: {e}")
            return _Added()
        rows += [
            {
                "path": passage.path,
                "title": passage.title,
                "snippet": ": ".join(filter(None, (passage.place, passage.text))),
            }
            for passage in found
        ]
        payload["total"] += len(found)
        page_info["returned_count"] = len(rows)
        hints = []
        if count > len(found):
            page_info["total_is_lower_bound"] = True
            hints.append(
                f"{count - len(found)} more pages hold these words. "
                "Add a word, or ask for more results."
            )
        if complete and index.progress < 1:
            hints.append(
                f"Only the first {index.progress:.0%} of this archive could be read, "
                "so other pages may hold these words too."
            )
        elif not complete and start:
            hints.append(
                f"This archive is still being read ({index.progress:.0%} done). "
                "Search again shortly for more."
            )
        searched = start or complete
        return _Added(len(found), " ".join(hints), complete, searched)

    def _alt_spellings_from_title_index(
        self, validated_path: Path, query: str, *, limit: int
    ) -> List[Dict[str, str]]:
        """Typo corrections for a zero-hit fulltext query, via title mode.

        ``find_entry_by_title_data`` already owns the case-ladder plus the
        Levenshtein-1 sweep verified against the title index — the machinery
        that turns ``diabetis`` into ``medlineplus.gov/diabetes.html``. This
        borrows its answer instead of duplicating it (and its per-archive
        result is cached, so a caller who then runs the title lookup pays
        nothing twice).

        The emitted value is the article's OWN name, not its site-suffixed
        title: the footer renders each suggestion as ``suggestions for
        <value>``, and ``suggestions for Diabetes | Type 1 Diabetes | Type 2
        Diabetes | MedlinePlus`` is not a query anyone can re-issue.
        """
        try:
            page = self.find_entry_by_title_data(
                str(validated_path), query, limit=max(1, min(limit, 50))
            )
        except Exception as e:
            logger.debug(f"title-index alt_spelling recovery failed: {e}")
            return []
        out: List[Dict[str, str]] = []
        seen: set[str] = set()
        q_lower = query.strip().lower()
        for row in page.get("results") or []:
            label = _leading_title_segment(str(row.get("title") or ""))
            key = label.lower()
            if not label or key == q_lower or key in seen:
                continue
            seen.add(key)
            out.append({"type": "alt_spelling", "value": label})
            if len(out) >= limit:
                break
        return out

    def _perform_search(
        self,
        archive: Archive,
        query: str,
        limit: int,
        offset: int,
        *,
        validated_path: Optional[Path] = None,
        snippet_length: Optional[int] = None,
        max_paragraphs: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """Perform the actual search operation.

        ``validated_path`` is the resolved archive path used to derive the
        cursor's ``s.ai`` archive identity. Optional for test-only callers
        that don't paginate; production callers always supply it.

        Returns:
            (structured_payload, total_results) — caller uses total_results
            to decide whether the response is safe to cache. The payload
            shape is documented on ``search_zim_file_data``.
        """
        query_obj = _index_query(archive, query)
        searcher = _zim_ops_mod.Searcher(archive)
        search = searcher.search(query_obj)

        total_results = search.getEstimatedMatches()

        if total_results == 0 or offset >= total_results:
            return self._empty_search_page(
                query, limit=limit, offset=offset, total_results=total_results
            )

        results, consumed, exhausted, budget_truncated = self._collect_distinct_hits(
            search,
            archive,
            query,
            limit=limit,
            offset=offset,
            total_results=total_results,
            snippet_length=snippet_length,
            max_paragraphs=max_paragraphs,
            validated_path=validated_path,
        )
        # v3.3.1 field report (fid 71), fulltext half: here, where the page is
        # assembled and before ``search_zim_file_data`` caches it, rather than
        # at a response edge as title mode must. Title rows carry a score that
        # the canonical promotion probe reads in order; these carry none, and
        # every consumer of this page — both tools, ``tell me about``, the
        # cross-archive fan-out and the markdown renderer — wants an article
        # ahead of a translation hub. ``zim_query 'search for hepatitis b'``
        # led with ``languages/hepatitisb.html``. A reorder within the page:
        # ``consumed`` and every offset derived from it are untouched. A hub
        # the query asks for ("hepatitis b in spanish") is not demoted, and
        # ``query`` is the string ``search_zim_file_data`` keys this page on.
        if not offset:
            results = lead_with_a_title(results, query)
        results = demote_crawl_artefacts(results, query=query)

        returned_count = len(results)
        last_index = offset + consumed
        done = last_index >= total_results or exhausted
        page_info: Dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "returned_count": returned_count,
        }
        # v3.3.1 field report (fid 73): ``total`` is ``getEstimatedMatches()``
        # and is known to over-report — "high blood pressure" claimed 2000,
        # "type 2 diabetes" 900, and a superset query returned a SMALLER
        # count than its subset. The renderer has always hedged it as ``~N``;
        # the structured payload shipped the round number bare, while the
        # filtered path flags ``total_is_lower_bound`` and suggest sets its
        # own reason. Say it in the envelope too, so a structured consumer
        # sees what a prose reader has been shown all along. Only when there
        # is something to estimate: a zero total is exact.
        if total_results > 0:
            page_info["total_is_estimate"] = True
        if consumed != returned_count:
            page_info["source_consumed"] = consumed
        # v3.3.1 field report (fid 67): the resume point used to be a RULE
        # ("advance by ``source_consumed`` if present, else by ``limit``")
        # documented in prose only, and ``source_consumed`` rides only the
        # pages where the canonical dedup actually collapsed something. A
        # caller doing the obvious ``offset += limit`` re-served three of
        # fifty rows on the shipped MedlinePlus corpus. ``next_offset`` is
        # the same number as a VALUE: the offset that continues this page,
        # present exactly when there is a next page to continue to.
        # ``source_consumed`` stays as it was — it reports how far into the
        # ranked stream the page walked, which is a different question.
        if not done:
            page_info["next_offset"] = last_index
        # A page that ran out of budget stopped short of ``limit`` with rows
        # still to serve. Say so in the machine-readable envelope — the
        # ranked stream resumes at ``offset + source_consumed`` exactly as it
        # does after a dedup collapse, so no separate continuation handle is
        # needed. Suppressed when the budget bound on the very last row:
        # nothing was withheld, so nothing was truncated.
        if budget_truncated and not done:
            page_info["budget_truncated"] = True
        next_cursor: Optional[str] = None
        if not done:
            next_cursor = self._search_page_cursor(
                query, limit=limit, last_index=last_index, validated_path=validated_path
            )

        return (
            {
                "query": query,
                "results": results,
                "next_cursor": next_cursor,
                "total": total_results,
                "done": done,
                "page_info": page_info,
            },
            total_results,
        )

    @staticmethod
    def _empty_search_page(
        query: str, *, limit: int, offset: int, total_results: int
    ) -> Tuple[Dict[str, Any], int]:
        """The ``_perform_search`` page when there is nothing to return —
        no matches at all, or an ``offset`` past the last one: empty
        results, no cursor, ``done``."""
        return (
            {
                "query": query,
                "results": [],
                "next_cursor": None,
                "total": total_results,
                "done": True,
                "page_info": {
                    "offset": offset,
                    "limit": limit,
                    "returned_count": 0,
                },
            },
            total_results,
        )

    def _collect_distinct_hits(
        self,
        search: Any,
        archive: Archive,
        query: str,
        *,
        limit: int,
        offset: int,
        total_results: int,
        snippet_length: Optional[int],
        max_paragraphs: Optional[int],
        validated_path: Optional[Path],
    ) -> Tuple[List[Dict[str, Any]], int, bool, bool]:
        """Pull ranked rows from ``search`` until the page holds ``limit``
        distinct pages, the stream ends, or the response budget binds.

        warc2zim stores query-string variants of a page as separate entries
        (``quiz.htm`` and ``quiz.htm?quiz=1``), and Xapian ranks them side
        by side — a MedlinePlus page of 40 carried 19 duplicates. Collapse
        on the canonical path, as the filtered scanner does. Not scan-scoped
        (the filtered scanner's answer) so ``offset`` stays a plain ranked-row
        offset and a high offset never triggers a scan from zero; the rows
        actually consumed are reported in ``page_info.source_consumed`` so a
        client resumes at ``offset + source_consumed``.

        Purely page-scoped dedup still leaked whenever a duplicate pair
        straddled the boundary — the last row of one page and the first row
        of the next were the same article, because the next page started
        with an empty set. So the set is seeded from the
        ``_CANONICAL_LOOKBEHIND`` rows immediately BEFORE the page, making
        the rule "suppress a row whose canonical appeared within the
        previous K rows" — independent of where the boundary falls, and
        stateless (no cursor payload, no contract change). RESIDUAL: this is
        correct only for duplicate chains whose links are ≤K apart. An
        archive that ranked a variant hundreds of rows from its canonical
        would still leak; only the filtered path's scan-from-zero is fully
        general, and that costs O(offset) per page.

        RESPONSE BUDGET (v3.3.1 field report, fids 28/63/125): ``limit`` is
        a row count, and nothing bounded ``limit x snippet_length``. At the
        documented maximum of 1000 the loop below rendered a megabyte of
        compact HTML over 43-53 s — past a typical MCP client timeout, with
        no cancellation, for a payload larger than most context windows.
        Two stop conditions bound it: ``SEARCH.MAX_RESULT_CHARS`` on the
        assembled rows and ``SEARCH.RESULT_BUDGET_SECONDS`` on the render
        loop's wall clock. Both are checked AFTER a row is appended so a
        page is never empty while hits remain (an empty non-done page is
        the livelock the ``exhausted`` flag below exists to prevent), and
        both leave ``consumed`` pointing at the exact resume position.

        Returns ``(rows, consumed, exhausted, budget_truncated)``.
        ``total_results`` is Xapian's ESTIMATE and can exceed the real hit
        count; when ``getResults`` hands back fewer entries than requested
        the real stream is exhausted, and the caller must treat the page as
        done — trusting the estimate here re-minted the same cursor forever
        (empty page, done=False, offset unchanged: a livelock for
        contract-following clients).
        """
        results: List[Dict[str, Any]] = []
        seen_canonical: set[str] = set()
        consumed = 0
        exhausted = False
        budget_truncated = False
        assembled_chars = 0
        deadline = _monotonic() + _SEARCH_DEFAULTS.RESULT_BUDGET_SECONDS
        # Seed the lookbehind window. Clamped at 0 — ``getResults`` takes an
        # absolute start index, and a negative one reads from the tail of the
        # stream rather than the head. This fetch is deliberately kept out of
        # the ``len(batch) < want -> exhausted`` test below: it is short
        # whenever the window runs off the front, and treating that as the
        # end of the stream would make every early page claim to be the last.
        lookbehind_start = max(0, offset - _CANONICAL_LOOKBEHIND)
        if offset > lookbehind_start:
            seen_canonical.update(
                canonical_result_path(entry_id)
                for entry_id in search.getResults(
                    lookbehind_start, offset - lookbehind_start
                )
            )
        while len(results) < limit and not exhausted and not budget_truncated:
            want = min(limit - len(results), total_results - offset - consumed)
            if want <= 0:
                break
            batch = list(search.getResults(offset + consumed, want))
            if len(batch) < want:
                exhausted = True
            # v3.3.1 field report: ``exhausted`` is decided at FETCH time for
            # the whole batch, but the budget below can break out part-way
            # through RENDERING it. Both flags then read true, ``done``
            # follows ``exhausted``, and the ``budget_truncated and not done``
            # gate suppresses the truncation notice for a page that really did
            # withhold rows — reported as complete, with no ``next_offset`` and
            # no cursor. Track how much of the batch was actually walked so a
            # mid-batch break cannot masquerade as the end of the stream.
            batch_consumed = 0
            for entry_id in batch:
                consumed += 1
                batch_consumed += 1
                canonical = canonical_result_path(entry_id)
                if canonical in seen_canonical:
                    continue
                seen_canonical.add(canonical)
                row = self._search_result_row(
                    archive,
                    entry_id,
                    rank=offset + consumed,
                    query=query,
                    snippet_length=snippet_length,
                    max_paragraphs=max_paragraphs,
                    validated_path=validated_path,
                )
                results.append(row)
                assembled_chars += (
                    len(row["path"]) + len(row["title"]) + len(row["snippet"])
                )
                if (
                    assembled_chars >= _SEARCH_DEFAULTS.MAX_RESULT_CHARS
                    or _monotonic() >= deadline
                ):
                    budget_truncated = True
                    break
            if batch_consumed < len(batch):
                # Rows from this batch were never rendered, so the stream is
                # not finished from the caller's point of view even though the
                # fetch came up short.
                exhausted = False
        return results, consumed, exhausted, budget_truncated

    @staticmethod
    def _search_page_cursor(
        query: str, *, limit: int, last_index: int, validated_path: Optional[Path]
    ) -> str:
        """Mint the continuation cursor for a not-yet-done search page.

        Post-a20 P1-D1 / post-a21 P1-D5 contract: any tool whose cursor
        state carries ``"q"`` must also appear in
        ``simple_tools.SimpleToolsHandler._Q_EMITTING_CURSOR_TOOLS`` so the
        dispatcher's q-overlap guard knows to run for legitimate pagination
        AND to skip when a cursor's ``t`` claims a non-q-emitting tool. Add
        a new ``Cursor.encode`` callsite here? Update that set in lockstep —
        the post-a21 ``TestP1D5QEmittingCursorToolsDrift`` regression pins
        the contract via a parametric scan of these encode sites.
        """
        from openzim_mcp.pagination import Cursor, archive_identity

        cursor_state: Dict[str, Any] = {
            "o": last_index,
            "l": limit,
            "q": query,
        }
        if validated_path is not None:
            cursor_state["ai"] = archive_identity(validated_path)
        return Cursor.encode(
            tool="search_zim_file",
            state=cast("Any", cursor_state),
        )

    def _search_result_row(
        self,
        archive: Archive,
        entry_id: str,
        *,
        rank: int,
        query: str,
        snippet_length: Optional[int],
        max_paragraphs: Optional[int],
        validated_path: Optional[Path],
    ) -> Dict[str, Any]:
        """Project one ranked hit onto a SearchHit row; never raises.

        ``rank`` is the 1-based position in the ranked stream, used only to
        label a row whose entry could not be read.
        """
        try:
            entry = archive.get_entry_by_path(entry_id)
            title = entry.title or "Untitled"
            snippet = self._get_entry_snippet(
                entry,
                query=_snippet_query(query),
                snippet_length=snippet_length,
                max_paragraphs=max_paragraphs,
                validated_path=str(validated_path) if validated_path else None,
                archive=archive,
            )
            # v3.3.1 field report (fid 70): warc2zim truncates a scraped
            # <title> at a curly apostrophe, so MedlinePlus stores
            # "Alzheimer" for a page whose own <h1> says "Alzheimer's
            # Disease" — and four unrelated pages then share one
            # indistinguishable title on a result page. The snippet above
            # has just rendered (and cached) this entry's markdown, whose
            # first line IS that heading, so completing the title costs a
            # cache read rather than the second body read that kept this
            # open. A miss simply leaves the stored title alone.
            return {
                "path": entry_id,
                "title": self._completed_row_title(title, entry_id, validated_path),
                "snippet": snippet,
            }
        except Exception as e:
            logger.warning(f"Error processing search result {entry_id}: {e}")
            return {
                "path": entry_id,
                "title": f"Entry {rank}",
                "snippet": f"(Error getting entry details: {e})",
            }

    def _completed_row_title(
        self, title: str, entry_id: str, validated_path: Optional[Path]
    ) -> str:
        """``title``, completed from the entry's rendered leading heading.

        Reads the ``snippet_render:v1:`` entry the snippet build just wrote,
        so this is an ancillary cache hit and never a render. Best-effort
        throughout: any miss, any failure, and the archive's own title
        stands — a result row must not be lost to a cosmetic upgrade.
        """
        from openzim_mcp.zim.content import (
            completed_title,
            leading_h1,
            snippet_render_key,
        )

        key = snippet_render_key(
            str(validated_path) if validated_path else "", entry_id
        )
        if not key:
            return title
        try:
            rendered = self.cache.get(key, ancillary=True)
        except Exception:  # pragma: no cover — cache is best-effort
            return title
        if not isinstance(rendered, str):
            return title
        return completed_title(title, leading_h1(rendered))

    def _format_search_text(
        self,
        payload: "SearchResponse",
        *,
        display_query: Optional[str] = None,
        filter_text: Optional[str] = None,
    ) -> str:
        """Render a structured search payload as the legacy markdown text.

        Mirrors the original ``_perform_search`` output exactly so callers
        (and tests) that consume the rendered text keep working unchanged.

        Post-b1 P3-D1: ``display_query`` (optional) overrides
        ``payload["query"]`` in the user-facing echo strings (``Found N
        matches for "X"``, ``No search results found for "X"``, recovery
        hints). The search backend itself is case-insensitive (Xapian),
        so ``payload["query"]`` stays as the matched form for cache
        keys / cursor encoding; only the rendered echoes change.
        Pre-fix, ``search for Biology`` (after Rule 1 lowercase) showed
        ``Found N matches for "biology"`` — sibling of the post-b1
        P1-D2 / P2-D1 / P2-D2 lowercase-leak family.

        Post-b2 D4: ``filter_text`` (optional) marks the rendered echo
        as a FILTERED search. When provided, the count line reads
        ``Found N filtered matches for "X"<filter_text>`` instead of
        ``Found N matches for "X"`` — matching the wording the
        non-compact filtered path emits via ``_format_filtered_response``
        (``zim/search.py:199-203``). Pre-fix, the compact filtered
        path silently dropped the ``filtered`` qualifier because both
        compact and unfiltered paths share this formatter. Callers
        pass a leading-space-prefixed filter description (e.g.
        ``" in namespace C"``) produced by ``_format_filter_text``.
        """
        query = payload["query"]
        echo_query = display_query if display_query else query
        total_results = payload["total"] or 0
        page_info = payload["page_info"]
        offset = page_info["offset"]
        limit = page_info["limit"]
        results = payload["results"]
        done = payload["done"]
        next_cursor = payload.get("next_cursor")
        hint = (payload.get("_meta") or {}).get("hint")
        # Post-b2 D4: render the filtered-search wording when the caller
        # tagged this as a filtered echo. The qualifier word lands
        # between the count and the ``for "<query>"`` echo so the
        # filtered and unfiltered forms read symmetrically.
        is_filtered = filter_text is not None
        match_qualifier = " filtered" if is_filtered else ""
        filter_suffix = filter_text if is_filtered else ""

        if total_results == 0:
            # Append actionable next-step hints so an LLM caller knows
            # the recovery options instead of just seeing "no results"
            # and giving up. Two common rescues:
            #   * suggestions/autocomplete catches typos and partial
            #     names ("Photosynthsis" → "Photosynthesis").
            #   * tell_me_about runs a structured search + auto-fetch
            #     for any reasonably-named topic.
            if is_filtered:
                # Mirror the non-compact filtered path's terse no-results
                # echo (``zim/search.py:1510``) — recovery hints don't
                # apply to a filter mismatch (the typo path doesn't help
                # when the filter excluded the hits).
                return f'No filtered matches for "{echo_query}"{filter_suffix}'
            # v3.3.1 field report (fid 62): the list used to lead with
            # ``suggestions for X``. On the shipped corpus that step provably
            # returns nothing for the failure it was offered for — libzim's
            # SuggestionSearcher is a title-PREFIX matcher, so ``suggestions
            # for diabetis`` yields ``total: 0`` — and it renders as a raw
            # JSON blob rather than prose. The title-index route recovers the
            # same query (``diabetis`` -> ``medlineplus.gov/diabetes.html``,
            # score 0.85), so it goes first.
            #
            # The ``tell me about`` bullet is kept VERBATIM: when the caller
            # already tried that intent,
            # ``simple_tools._swap_tell_me_about_recovery_hint`` rewrites this
            # exact string into ``find article titled X`` so the advice is
            # never circular. Reordering keeps the leading slot pointed at
            # the title index in both renderings.
            return (
                f'No search results found for "{echo_query}".\n\n'
                f"**Try one of these:**\n"
                f"- `tell me about {echo_query[:30]}` — structured topic "
                f"lookup with auto article fetch\n"
                f"- `suggestions for {echo_query[:30]}` — autocomplete to "
                f"catch typos or partial names\n"
                f"- A shorter or differently-cased query"
                + (f"\n\n_Note: {hint}_" if hint else "")
            )

        # Phase B: ``offset_exceeds_total`` is no longer surfaced as a flag —
        # detect via ``total < offset`` plus an empty results list.
        if not results and offset >= total_results:
            return (
                f"Found {total_results}{match_qualifier} matches for "
                f'"{echo_query}"{filter_suffix}, '
                f"but offset {offset} exceeds total results."
            )

        # ``total_results`` is libzim's ``getEstimatedMatches()`` — an
        # *estimate* that is exact only coincidentally and is known to
        # over-report (often as a round ceiling like 500/20000) for
        # multi-term queries. Don't present it as an exact count:
        #   * if the set is exhausted (``done``), we've enumerated every
        #     hit, so report the true count we actually saw;
        #   * otherwise mark the estimate approximate (``~N``) whenever it
        #     claims more than we've shown.
        shown_through = offset + len(results)
        if done:
            display_total: int = shown_through
            count_approx = ""
        else:
            display_total = total_results
            count_approx = "~" if total_results > shown_through else ""
        # ``page_info.total_is_lower_bound`` (filtered path) marks ``total``
        # as a floor the scan stopped at, not a count. Render it with the
        # same ``N+`` suffix ``_format_filtered_response`` uses instead of
        # presenting the floor as exact — on a clean page the floor equals
        # ``shown_through``, so the plain form read "of 10" while the
        # footer advertised a next page.
        total_text = (
            f"{display_total}+"
            if page_info.get("total_is_lower_bound") and not done
            else f"{count_approx}{display_total}"
        )

        result_text = (
            f"Found {total_text}{match_qualifier} matches for "
            f'"{echo_query}"{filter_suffix}, '
            f"showing {offset + 1}-{offset + len(results)}:\n\n"
        )

        for i, result in enumerate(results):
            result_text += f"## {offset + i + 1}. {result['title']}\n"
            result_text += f"Path: {result['path']}\n"
            # A11 post-a11 L3: the canonical-title-match splice (D6 /
            # _splice_title_match_into_search) injects a synthetic row
            # whose ``snippet`` is the literal sentinel ``(canonical
            # title match)``. Rendering that as a snippet line was
            # confusing — the row looked like Xapian had snippeted the
            # body to that string. Surface it as a distinct match-type
            # badge instead so callers don't pipe the sentinel into
            # downstream snippet processing.
            snippet = result.get("snippet", "")
            if snippet == CANONICAL_TITLE_MATCH_SNIPPET:
                result_text += "Match type: canonical title match\n\n"
            else:
                result_text += f"Snippet: {snippet}\n\n"

        if hint:
            result_text += f"_Note: {hint}_\n\n"

        # O2 (beta): warn when the match count is implausibly high. The
        # canonical example: ``search for the and a is in to`` returns a
        # saturated 5,000,000 — the search index treats stopword runs as
        # OR-matches across millions of articles, and the top hits are
        # whichever entries are highest-cited rather than topically
        # relevant. Surface that to the model so it doesn't trust the
        # "Found N matches" line as a meaningful signal.
        if total_results >= 1_000_000:
            result_text += (
                "_Note: this query matched an unusually large set "
                "(likely stop-word dominated). The top results are "
                "ranked by general document importance, not topic "
                "relevance. Re-run with more specific terms for a "
                "narrower, topically-ranked result set._\n\n"
            )

        # v3.3.1 field report (fids 28/63/125): the page stopped short of the
        # requested ``limit`` because the response-size budget bound first.
        # Say it in the body as well as in ``_meta`` — a model that reasons
        # "bigger limit, fewer round trips" needs to see that the strategy
        # did not work, and the resume offset printed below is the way out.
        if page_info.get("budget_truncated"):
            result_text += (
                f"_Note: this page was cut at {len(results)} of the "
                f"{limit} results requested by the response-size budget. "
                f"Continue from the offset below, or re-run with a smaller "
                f"`limit` and page through._\n\n"
            )

        if (payload.get("_meta") or {}).get("reason") == "no_xapian_index":
            result_text += f"_Note: {_TITLES_ONLY_HINT}_\n\n"

        # Compact one-liner footer — see the matching comment in the simple
        # search renderer above for rationale.
        result_text += "---\n"
        if not done:
            if is_filtered:
                # ``total`` on a filtered payload is the number of slots the
                # scan consumed through this page — the resume point the JSON
                # cursor encodes. ``offset + limit`` lands inside the page
                # just shown when candidates failed materialisation inside
                # the window.
                next_offset = total_results
            else:
                # ``source_consumed`` is the number of ranked rows this
                # page actually consumed, which exceeds the rows shown
                # whenever the canonical splice prepended a synthetic row
                # (``_splice_title_match_into_search``) or the dedup
                # collapsed query-string variants (``_collect_distinct_hits``).
                # It is the same resume point the cursor encodes, so honour
                # it whether or not a cursor was minted — the rendered footer
                # is what a model without cursor support pages by, and
                # ``offset + limit`` would replay the collapsed rows.
                # ``next_offset`` (fid 67) is the resume point as a value and
                # is emitted on every unfinished page of this path, including
                # one the response-size budget cut short — where
                # ``source_consumed`` can equal ``returned_count`` and the
                # ``offset + limit`` fallback below would skip everything
                # between the cut and the requested ``limit``. Preferred, and
                # equal to the ``source_consumed`` arithmetic wherever both
                # are present.
                advertised = page_info.get("next_offset")
                consumed = page_info.get("source_consumed")
                if isinstance(advertised, int) and not isinstance(advertised, bool):
                    next_offset = advertised
                elif isinstance(consumed, int) and not isinstance(consumed, bool):
                    next_offset = offset + consumed
                elif next_cursor is None:
                    # Limited path that doesn't know the next-page boundary
                    # precisely; advance by what we actually returned.
                    next_offset = offset + len(results)
                else:
                    next_offset = offset + limit
            result_text += (
                _paging_span(
                    offset=offset,
                    shown=len(results),
                    next_offset=next_offset,
                    total_text=total_text,
                )
                + f" — pass `offset={next_offset}` for the next page\n"
            )
            # A14: see ``_format_filtered_response`` for the rationale —
            # nudge toward query refinement when the total is much
            # larger than a small model can productively page through.
            # The ≥1M O2 saturation note above handles stop-word
            # collisions; this fills the mid-tier gap (200-1M).
            if total_results < 1_000_000 and _is_large_result_set(
                total_results, len(results)
            ):
                result_text += _refinement_nudge() + "\n"
        else:
            result_text += (
                f"Showing {offset + 1}-{offset + len(results)} "
                f"of {display_total} (end of results)\n"
            )

        return result_text

    def search_with_filters_with_canonical_splice(
        self,
        zim_file_path: str,
        query: str,
        namespace: Optional[str] = None,
        content_type: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        *,
        display_query: Optional[str] = None,
    ) -> str:
        """A11 post-a11 H2: ``search_with_filters`` plus the canonical-
        title-match splice that plain ``search`` already gets through
        ``_handle_search`` → ``_splice_title_match_into_search``.

        Pre-fix, ``search for berlin in namespace C`` would return
        ``List of songs about Berlin`` / ``Berlin (disambiguation)`` /
        ``Timeline of Berlin`` and silently drop the canonical
        ``Berlin`` article — even though ``Berlin`` lives in namespace
        C and is the obvious top hit. The splice was wired into
        ``_handle_search`` only; ``_handle_filtered_search`` delegated
        directly to the legacy text path with no promotion. This
        method runs the same probe + prepend the structured-search
        path uses, gated to ``offset == 0`` (paged results stay
        stable) and to canonical hits whose path actually lives in
        the requested namespace.
        """

        # Collapse the five identical legacy-path bail-outs into one
        # closure so the guard chain below reads as a sequence of bail
        # conditions. The closure reads ``limit`` at CALL time, so the
        # ``offset != 0`` bail (which runs BEFORE the ``limit`` default)
        # sees the original ``limit`` while every later bail sees the
        # defaulted value — exactly matching the prior inline behavior.
        def _delegate() -> str:
            return self.search_with_filters(
                zim_file_path,
                query,
                namespace,
                content_type,
                limit,
                offset,
                display_query=display_query,
            )

        if offset != 0:
            return _delegate()
        if limit is None:
            limit = self.config.content.default_search_limit

        # Probe for the canonical title match BEFORE the filtered
        # scan; if the canonical isn't reachable in the requested
        # namespace, just return the legacy result unchanged.
        # a13: imports hoisted from function-local to module-level
        # (see top of file) so unit tests can patch
        # ``openzim_mcp.zim.search.find_title_match`` directly. The
        # splice gate (post-a13 D5) uses exact path comparison rather
        # than the strong-match predicate.
        try:
            canonical = find_title_match(self, zim_file_path, query)
        except Exception:  # pragma: no cover — defensive
            canonical = None

        if canonical is None:
            return _delegate()

        canonical_path = canonical["path"]
        # Namespace gate: when a namespace filter is in play, only
        # splice the canonical if its path lives in that namespace.
        if namespace:
            # Canonicalise long-form aliases ("content" -> "C") the same
            # way the delegated filtered search does, so equivalent
            # namespace spellings get the same splice.
            ns_letter = self._canonicalise_namespace(namespace.strip())
            if not self._canonical_in_namespace(
                zim_file_path, canonical_path, ns_letter
            ):
                return _delegate()
        # Same content-type gate when applicable; the title-index probe
        # doesn't carry mimetype info, so skip the splice rather than
        # mis-attribute one when the caller filtered by content-type.
        if content_type:
            return _delegate()

        return self._splice_canonical_into_filtered(
            zim_file_path=zim_file_path,
            query=query,
            namespace=namespace,
            content_type=content_type,
            limit=limit,
            offset=offset,
            display_query=display_query,
            canonical=canonical,
        )

    def _canonical_in_namespace(
        self, zim_file_path: str, canonical_path: str, ns_letter: str
    ) -> bool:
        """Whether the canonical hit's path lives in namespace ``ns_letter``.

        New-scheme archives file every searchable entry in C and their paths
        carry no namespace prefix, so prefix parsing would read
        ``iep.utm.edu/plato/`` as namespace ``iep.utm.edu`` and reject a hit
        the filtered scan itself admits (cf. ``_matches_cheap_namespace``).
        Old-scheme archives keep the ``X/`` prefix convention. An archive we
        can't open keeps the prefix reading rather than admitting everything.
        """
        try:
            with _zim_ops_mod.zim_archive(
                self._validate_zim_path(zim_file_path)
            ) as archive:
                has_new_scheme = bool(
                    getattr(archive, "has_new_namespace_scheme", False)
                )
        except Exception as e:
            logger.debug(f"Canonical namespace scheme probe failed: {e}")
            has_new_scheme = False

        if has_new_scheme:
            return ns_letter == "C"
        path_prefix = canonical_path.split("/", 1)[0] if "/" in canonical_path else "C"
        return path_prefix == ns_letter

    def _splice_canonical_into_filtered(  # NOSONAR(python:S3776)
        self,
        *,
        zim_file_path: str,
        query: str,
        namespace: Optional[str],
        content_type: Optional[str],
        limit: int,
        offset: int,
        display_query: Optional[str],
        canonical: Dict[str, Any],
    ) -> str:
        """Splice the canonical title match into the filtered-search render.

        (Extracted verbatim from
        ``search_with_filters_with_canonical_splice``.) The guards in the
        caller guarantee: ``offset == 0``, ``limit`` is defaulted, a
        canonical exists and lives in the requested namespace, and no
        ``content_type`` filter is in play.
        """
        canonical_path = canonical["path"]

        # Get the structured payload, splice, then render via the same
        # ``_format_filtered_response`` the legacy path uses. The
        # post-splice ``_FilteredScanState`` is synthesised from the
        # structured payload's metadata (we know filtered_count, scan
        # cap state from the page_info hint).
        payload = self.search_with_filters_data(
            zim_file_path,
            query,
            namespace,
            content_type,
            limit,
            offset,
        )
        # A11 post-a11 H3: stable-demote catalog-shape hits below
        # narrative articles before the splice, mirroring the basic-
        # search path. ``search for cats in namespace C`` was
        # surfacing ``Rephlex Records discography`` at rank 1 — same
        # bug the synthesize layer fixed via Opp2 / _demote_list_articles
        # but never applied to the filtered-search surface. Cast to
        # plain ``list[dict[str, Any]]`` so the partition / mutation /
        # synthetic-row prepend below isn't constrained by the
        # ``SearchHit`` TypedDict's narrower wire shape (the renderer
        # only reads the keys we already pass through).
        from openzim_mcp.synthesize import _is_list_article

        results: List[Dict[str, Any]] = [
            cast(Dict[str, Any], r) for r in (payload.get("results", []) or [])
        ]
        non_list = [r for r in results if not _is_list_article(r)]
        list_hits = [r for r in results if _is_list_article(r)]
        results = non_list + list_hits
        # A11 post-a11 H2 third-pass: build the synthetic canonical row
        # once so the empty-results path (Xapian filtered to zero) and
        # the populated-results path (canonical missing or out-of-order)
        # share the same prepend logic. Pre-fix, the empty-results
        # branch fell through unchanged — a ``search for X in
        # namespace C`` that returned zero hits but had a canonical X
        # in C would still report "0 filtered matches" even though
        # the canonical existed. Now the canonical lands as a single-
        # result page with the badge, mirroring how the unfiltered
        # search surface treats it.
        synthetic_canonical: Dict[str, Any] = {
            "path": canonical_path,
            "title": canonical["title"],
            "snippet": CANONICAL_TITLE_MATCH_SNIPPET,
            # The renderer needs ``namespace`` / ``content_type`` so
            # derive them from the requested filter and the canonical
            # path's prefix. Defaults match the plain-search shape for
            # archives without explicit filters.
            "namespace": namespace
            or (canonical_path.split("/", 1)[0] if "/" in canonical_path else "C"),
            "content_type": content_type or "text/html",
        }
        synthetic_added = False
        if not results:
            results = [synthetic_canonical]
            synthetic_added = True
        else:
            # M33: when the canonical IS already the BM25 top hit we used to
            # ``return self.search_with_filters(...)``, re-running the ENTIRE
            # filtered search from scratch (a second Xapian scan + per-result
            # snippet renders) on a cold ``search_filtered:`` cache namespace.
            # Instead, fall through and render the structured ``payload`` we
            # already computed: the reorder branch below is a no-op when the
            # canonical is already first, so the result is identical without
            # the doubled scan.
            existing_paths = {
                str(r.get("path", "")) for r in results if isinstance(r, dict)
            }
            if canonical_path in existing_paths:
                # Reorder: move the canonical to position 0 without dup.
                reordered = [
                    r
                    for r in results
                    if not (
                        isinstance(r, dict) and str(r.get("path", "")) == canonical_path
                    )
                ]
                promoted_existing = next(
                    r
                    for r in results
                    if isinstance(r, dict) and str(r.get("path", "")) == canonical_path
                )
                results = [promoted_existing, *reordered][:limit]
            elif not _query_title_already_on_page(results, query):
                # Prepend WITHOUT trimming to ``limit``: pages at
                # ``offset != 0`` bypass the splice and paginate the
                # unspliced sequence, so trimming here would silently
                # drop the limit-th hit from every page.
                results = [synthetic_canonical, *results]
                synthetic_added = True
        # Fid 71: the page arrived with artefacts last, and both steps above
        # can undo that — the catalog demote moves list articles below them,
        # and the title index can itself answer with an image stub, which the
        # reorder just moved to the top. Last, so a real canonical keeps its
        # lead and an artefact canonical sinks with the rest. ``query``, not
        # ``display_query``: the match string the filtered page is cached and
        # searched under.
        results = demote_crawl_artefacts(results, query=query)

        # Synthesise a ``_FilteredScanState`` from the structured
        # payload so the render path stays unchanged. Honor the
        # lower-bound flag from page_info.
        page_info = payload.get("page_info") or {}
        total_lower_bound = bool(page_info.get("total_is_lower_bound"))
        # ``filtered_count`` for the renderer: bump by exactly 1 when we
        # synthesised a fresh canonical row that wasn't in the
        # original result set — it's a row the filtered total never
        # counted.
        original_total = int(payload.get("total") or 0)
        if synthetic_added:
            filtered_count = original_total + 1
        else:
            filtered_count = max(original_total, len(results))
        synthetic_scan = _FilteredScanState(
            filtered_count=filtered_count,
            scanned=0,
            scan_cap_hit=False,
            total_filtered_is_lower_bound=total_lower_bound,
        )
        filter_text = _format_filter_text(namespace, content_type)
        return _format_filtered_response(
            query=query,
            filter_text=filter_text,
            results=results,
            scan=synthetic_scan,
            total_results=filtered_count,
            offset=offset,
            limit=limit,
            display_query=display_query,
            # The spliced row never consumed a scan slot, so the next page
            # resumes at the underlying scan's consumed-slot count — the
            # same ``o`` the payload's own cursor encodes.
            resume_offset=original_total,
        )

    def search_with_filters(
        self,
        zim_file_path: str,
        query: str,
        namespace: Optional[str] = None,
        content_type: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        *,
        display_query: Optional[str] = None,
    ) -> str:
        """Markdown-rendered filtered search (legacy surface).

        See ``search_with_filters_data`` for the structured variant. This
        wrapper renders the structured payload to the legacy markdown text
        block so existing callers (and tests) that consume the rendered
        text keep working unchanged.

        Args:
            zim_file_path: Path to the ZIM file
            query: Search query term
            namespace: Optional namespace filter (C, M, W, X, etc.)
            content_type: Optional content type filter (text/html, text/plain, etc.)
            limit: Maximum number of results to return
            offset: Result starting offset (for pagination)

        Returns:
            Search result text

        Raises:
            OpenZimMcpArchivePathError: If the ZIM file is missing or not an archive
            OpenZimMcpValidationError: If parameter validation fails
                (limit out of range, negative offset, malformed namespace).
            OpenZimMcpArchiveError: If search operation fails
        """
        if limit is None:
            limit = self.config.content.default_search_limit

        # Caller-input validation surfaces as OpenZimMcpValidationError so
        # the tool layer can render a targeted "bad parameter" message
        # instead of formatting it as an archive failure.
        if limit < 1 or limit > 100:
            raise OpenZimMcpValidationError("Limit must be between 1 and 100")
        if offset < 0:
            raise OpenZimMcpValidationError("Offset must be non-negative")
        # Validate namespace - single chars (old) or longer names (new format)
        if namespace and (len(namespace) > 50 or not namespace.strip()):
            raise OpenZimMcpValidationError(
                "Namespace must be a non-empty string (max 50 characters)"
            )

        # Validate and resolve file path
        validated_path = self._validate_zim_path(zim_file_path)

        # Check cache (legacy markdown cache, separate from the v2b dict cache).
        # Post-b1 P3-D1: include display_query in the cache key. Two calls
        # with the same matched query but different display forms must
        # render different text; a stale cache would echo the wrong
        # casing back to the second caller. Versioned to v1b when snippets
        # moved to ``_snippet_query`` anchoring — a persisted unversioned
        # payload would keep re-serving Boolean-operator snippets for its TTL.
        # v1c, and v2d for the dict cache: a question is searched by its subject.
        # The stat token (mtime_ns:size) invalidates results when the archive
        # is replaced in place (archive_stat_token contract).
        from openzim_mcp.bundle import archive_stat_token

        cache_key = (
            f"search_filtered:v1c:{validated_path}:"
            f"{archive_stat_token(validated_path)}:{query}:{namespace}:"
            f"{content_type}:{limit}:{offset}:dq={display_query or ''}"
        )
        cached_result = self.cache.get(cache_key)
        if cached_result is not None:
            logger.debug(f"Returning cached filtered search results for query: {query}")
            return cached_result  # type: ignore[no-any-return]

        try:
            with _zim_ops_mod.zim_archive(validated_path) as archive:
                # Mirror search_with_filters_data: degrade gracefully when the
                # archive has no full-text index rather than letting the
                # Searcher raise (which this wrapper would re-wrap as a hard
                # OpenZimMcpArchiveError). Not cached — same rationale as the
                # zero-result path below.
                if not archive.has_fulltext_index:
                    echo_query = display_query or query
                    return (
                        f"No full-text index in this archive; filtered search "
                        f'for "{echo_query}" is unavailable.'
                    )
                result, total_filtered = self._perform_filtered_search(
                    archive,
                    query,
                    namespace,
                    content_type,
                    limit,
                    offset,
                    display_query=display_query,
                )

            # Don't cache zero-result responses: libzim's lazy index warm-up
            # can return 0 matches transiently, and a TTL-cached "no results"
            # would mask the index becoming ready.
            if total_filtered > 0:
                self.cache.set(cache_key, result)
            logger.info(
                f"Filtered search completed: query='{query}', "
                f"namespace={namespace}, type={content_type}"
            )
            return result

        except OpenZimMcpValidationError:
            # Caller-input validation may also surface from inside the
            # archive block (e.g. namespace canonicalisation in future
            # paths). Surface it as-is so the tool layer can render a
            # targeted "bad parameter" message.
            raise
        except OpenZimMcpArchiveError:
            # Inner helper already raised a typed archive error with full
            # context. Don't re-wrap and double the message prefix.
            raise
        except Exception as e:
            logger.error(f"Filtered search failed for {validated_path}: {e}")
            raise OpenZimMcpArchiveError(
                f"Filtered search operation failed: {e}"
            ) from e

    def search_with_filters_data(
        self,
        zim_file_path: str,
        query: str,
        namespace: Optional[str] = None,
        content_type: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        *,
        cursor_archive_identity: Optional[str] = None,
    ) -> "SearchWithFiltersResponse":
        """Structured filtered-search response. v2 Phase B contract.

        Same shape as ``search_zim_file_data`` (top-level ``results`` /
        ``next_cursor`` / ``total`` / ``done`` / ``page_info``) plus
        tool-specific extras ``query`` / ``namespace_filter`` /
        ``content_type_filter``. Cursor ``t="search_with_filters"``.

        The libzim-level filtering pipeline (``_scan_filtered_search`` →
        ``_materialise_filtered_entry``) is preserved verbatim — only the
        response shape is changing. That pipeline streams search hits in
        bounded batches and applies cheap path-prefix namespace filtering
        before the per-entry archive lookups required for content_type
        filtering, which would otherwise multiply ``offset + limit`` entry
        materialisations across every candidate.

        ``cursor_archive_identity`` is the ``s.ai`` value decoded from a
        resumed cursor; mismatched archives are rejected per the cursor
        contract.

        Raises:
            OpenZimMcpArchivePathError: If the ZIM file is missing or not an archive
            OpenZimMcpValidationError: If parameter validation fails
                (limit out of range, negative offset, malformed namespace,
                cursor archive mismatch).
            OpenZimMcpArchiveError: If search operation fails
        """
        from openzim_mcp.pagination import (
            Cursor,
            CursorMismatchError,
            archive_identity,
        )

        if limit is None:
            limit = self.config.content.default_search_limit

        # Caller-input validation surfaces as OpenZimMcpValidationError so
        # the tool layer can render a targeted "bad parameter" message
        # instead of formatting it as an archive failure.
        if limit < 1 or limit > 100:
            raise OpenZimMcpValidationError("Limit must be between 1 and 100")
        if offset < 0:
            raise OpenZimMcpValidationError("Offset must be non-negative")
        if namespace and (len(namespace) > 50 or not namespace.strip()):
            raise OpenZimMcpValidationError(
                "Namespace must be a non-empty string (max 50 characters)"
            )

        # Validate and resolve file path
        validated_path = self._validate_zim_path(zim_file_path)

        # Cursor integrity: reject cursors issued against a different archive.
        if cursor_archive_identity is not None:
            try:
                Cursor.verify_archive_identity(
                    cast("Any", {"ai": cursor_archive_identity}),
                    expected=archive_identity(validated_path),
                    tool="search_with_filters",
                )
            except CursorMismatchError as e:
                raise OpenZimMcpValidationError(str(e)) from e

        # Cache key bumped to v2b (Phase B) so v1.x cached responses (markdown
        # strings under the legacy ``search_filtered:`` prefix) don't leak
        # through after the upgrade — different prefix, different cache slot.
        # Bumped again to v2c for the ``_snippet_query`` anchoring and
        # ``page_info.total_is_lower_bound``, and to v2d when a question came
        # to be searched by its subject. The stat token (mtime_ns:size)
        # invalidates results when the archive is replaced in place
        # (archive_stat_token contract).
        from openzim_mcp.bundle import archive_stat_token

        cache_key = (
            f"search_filtered_v2d:{validated_path}:"
            f"{archive_stat_token(validated_path)}:{query}:{namespace}:"
            f"{content_type}:{limit}:{offset}"
        )
        cached_result = self.cache.get(cache_key)
        if cached_result is not None:
            logger.debug(f"Returning cached filtered search dict for query: {query}")
            return cast("SearchWithFiltersResponse", cached_result)

        try:
            with _zim_ops_mod.zim_archive(validated_path) as archive:
                # Same explicit precheck as search_zim_file_data: degrade
                # gracefully to reason="no_xapian_index" when the archive has
                # no full-text index, instead of raising a hard archive error.
                if not archive.has_fulltext_index:
                    return cast(
                        "SearchWithFiltersResponse",
                        attach_meta(
                            _no_fulltext_index_payload(
                                query,
                                offset=offset,
                                limit=limit,
                                namespace=namespace,
                                content_type=content_type,
                                filtered=True,
                            ),
                            reason="no_xapian_index",
                        ),
                    )
                results, scan = self._perform_filtered_search_data(
                    archive, query, namespace, content_type, limit, offset
                )
        except OpenZimMcpValidationError:
            raise
        except OpenZimMcpArchiveError:
            raise
        except Exception as e:
            logger.error(f"Filtered search failed for {validated_path}: {e}")
            raise OpenZimMcpArchiveError(
                f"Filtered search operation failed: {e}"
            ) from e

        # Build the contract envelope. ``done`` / ``next_cursor`` mirror
        # the search_zim_file_data semantics: when the scan filled a full
        # page short of exhausting the unfiltered hit list, more pages may
        # exist; emit a cursor so callers can resume.
        returned_count = len(results)
        # ``filtered_count`` is the number of distinct post-filter slots the
        # scanner consumed through the end of this page (offset skip region
        # included). It can be a lower bound when the scan stopped early.
        total_filtered: Optional[int] = scan.filtered_count
        # When the scan capped (10k) without exhausting the result list,
        # ``filtered_count`` is a lower bound — we don't know the true total.
        # Surface that via ``page_info.total_is_lower_bound`` so the contract
        # ``total`` stays honest. Iteration is complete exactly when the scan
        # ran to the end of the unfiltered hit list — offset arithmetic
        # (``offset + returned_count``) undercounts the consumed slots when
        # candidates inside the window failed materialisation.
        done = not scan.total_filtered_is_lower_bound
        if scan.scan_cap_hit and returned_count == 0:
            # A capped scan that emitted nothing would resume at the same
            # offset and re-run the identical scan forever — a cursor that
            # can never advance. Terminate the iteration contract instead.
            done = True
        next_cursor: Optional[str] = None
        if not done:
            cursor_state: Dict[str, Any] = {
                # Resume after the last slot the scan consumed; this equals
                # ``offset + returned_count`` on clean pages but stays exact
                # when failed candidates consumed slots inside the window.
                "o": scan.filtered_count,
                "l": limit,
                "q": query,
                "ai": archive_identity(validated_path),
            }
            if namespace:
                cursor_state["ns"] = namespace
            if content_type:
                cursor_state["ct"] = content_type
            next_cursor = Cursor.encode(
                tool="search_with_filters",
                state=cast(Any, cursor_state),
            )

        page_info: Dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "returned_count": returned_count,
        }
        if scan.total_filtered_is_lower_bound:
            page_info["total_is_lower_bound"] = True
        # v3.3.1 field report (fid 67) made the resume point a value on the
        # unfiltered page and stopped there. Here it is the consumed-slot
        # count the cursor encodes, which ``offset + returned_count`` misses
        # whenever a candidate inside the window failed materialisation.
        if not done:
            page_info["next_offset"] = scan.filtered_count

        payload: Dict[str, Any] = {
            "query": query,
            "namespace_filter": namespace,
            "content_type_filter": content_type,
            "results": results,
            "next_cursor": next_cursor,
            "total": total_filtered,
            "done": done,
            "page_info": page_info,
        }

        logger.info(
            f"Filtered search completed: query='{query}', "
            f"namespace={namespace}, type={content_type}, "
            f"results={returned_count}"
        )
        # Classify the zero-result case. A filter that killed every hit (the
        # unfiltered search DID match) is what we want to surface so the model
        # can self-correct (drop or change the filter). Distinguish the two
        # filters precisely:
        #   * an invalid namespace token -> ``bad_namespace`` (footer points at
        #     ``list_namespaces``);
        #   * a content_type filter miss -> ``no_content_type_match``: the
        #     fulltext index does not cover that content type (binary assets
        #     such as image/jpeg are never Xapian-indexed), so the honest
        #     recovery hint is to browse rather than to fix a namespace.
        # A *valid* namespace that simply has no hits for this query falls
        # through to ``0_hits`` like any other miss.
        from openzim_mcp.zim.namespace import _KNOWN_NAMESPACE_LETTERS

        if scan.filtered_count == 0:
            reason: Optional[str] = "0_hits"
            if scan.unfiltered_total > 0:
                ns_canonical = (
                    self._canonicalise_namespace(namespace.strip())
                    if namespace
                    else None
                )
                if ns_canonical and ns_canonical not in _KNOWN_NAMESPACE_LETTERS:
                    reason = "bad_namespace"
                elif content_type:
                    reason = "no_content_type_match"
        else:
            reason = None
        with_meta = attach_meta(payload, reason=reason)
        # Cache the post-attach payload so cold/warm reads are bit-identical
        # (Phase B #12). Skip zero-hit results — see search_zim_file_data
        # for rationale (libzim lazy index, fresh suggestions).
        if scan.filtered_count > 0:
            self.cache.set(cache_key, with_meta)
        return cast("SearchWithFiltersResponse", with_meta)

    def _perform_filtered_search_data(
        self,
        archive: Archive,
        query: str,
        namespace: Optional[str],
        content_type: Optional[str],
        limit: int,
        offset: int,
    ) -> Tuple[List[Dict[str, Any]], "_FilteredScanState"]:
        """Run the libzim-level filtered scan and return structured hits.

        Mirrors ``_perform_filtered_search`` but returns
        ``(results_list, scan_state)`` instead of a rendered markdown
        string. The same streaming-with-skip-counter scan applies — see
        ``_scan_filtered_search`` for the bounded-batch rationale.

        Returns:
            (results, scan) — ``results`` is a list of hit dicts shaped
            like ``SearchHit`` (path/title/snippet); ``scan`` carries the
            ``_FilteredScanState`` aggregate (filtered_count,
            total_filtered_is_lower_bound, etc.) that the caller uses to
            decide pagination semantics.
        """
        # Canonicalise user-supplied namespace ("c" -> "C", "content" -> "C")
        # so the comparison against namespace prefixes derived from libzim
        # paths (which always surface in canonical form) does not silently
        # filter every result when callers pass lowercase or long-form names.
        if namespace:
            namespace = self._canonicalise_namespace(namespace.strip())

        query_obj = _index_query(archive, query)
        searcher = _zim_ops_mod.Searcher(archive)
        search = searcher.search(query_obj)
        total_results = search.getEstimatedMatches()
        if total_results == 0:
            return [], _FilteredScanState(
                filtered_count=0,
                scanned=0,
                scan_cap_hit=False,
                total_filtered_is_lower_bound=False,
                unfiltered_total=0,
            )

        page, scan = self._scan_filtered_search(
            archive, search, total_results, namespace, content_type, limit, offset
        )

        # Propagate the pre-filter total so the caller can distinguish
        # "query matched nothing" (0_hits) from "filter killed every match"
        # (bad_namespace) when emitting structured reason codes.
        scan = _FilteredScanState(
            filtered_count=scan.filtered_count,
            scanned=scan.scanned,
            scan_cap_hit=scan.scan_cap_hit,
            total_filtered_is_lower_bound=scan.total_filtered_is_lower_bound,
            unfiltered_total=total_results,
        )

        if scan.filtered_count == 0:
            return [], scan
        if offset >= scan.filtered_count:
            return [], scan

        # Project via the shared ``_build_filtered_results`` helper so the
        # hit shape exists exactly once. P3-D1 (live-MCP sweep): per-hit
        # ``namespace`` / ``content_type`` MUST be populated. A previous
        # inline copy here dropped them with the rationale that filters
        # were echoed once at the top level. But the renderer
        # ``_format_filtered_response`` does direct-key access on each
        # row, and the canonical-IS-top short-circuit at
        # ``search_with_filters_with_canonical_splice`` falls through to
        # that renderer with these rows — causing
        # ``KeyError: 'namespace'`` on every ``search Berlin in namespace
        # C`` / ``search Tokyo in namespace C`` / ``search Paris in
        # namespace C`` query. Sharing the projection keeps both callers
        # (renderer + structured consumers) on the same shape.
        results = self._build_filtered_results(
            page, content_type, offset, query=query, archive=archive
        )
        return results, scan

    def _perform_filtered_search(
        self,
        archive: Archive,
        query: str,
        namespace: Optional[str],
        content_type: Optional[str],
        limit: int,
        offset: int,
        *,
        display_query: Optional[str] = None,
    ) -> Tuple[str, int]:
        """Perform filtered search operation.

        Returns:
            (result_text, total_filtered) — caller uses total_filtered to decide
            whether the response is safe to cache. ``total_filtered`` is 0 for
            both the unfiltered no-results and the post-filter no-matches cases.

        Post-b1 P3-D1: ``display_query`` (when set) replaces ``query``
        in user-facing echo strings (``No search results found for "X"``,
        ``No filtered matches for "X"``, ``Found N filtered matches for
        "X"``). Matching uses ``query`` unchanged; only the rendered
        echo changes.
        """
        echo_query = display_query if display_query else query
        # Canonicalise user-supplied namespace ("c" -> "C", "content" -> "C")
        # so the comparison against namespace prefixes derived from libzim
        # paths (which always surface in canonical form) does not silently
        # filter every result when callers pass lowercase or long-form names.
        if namespace:
            namespace = self._canonicalise_namespace(namespace.strip())

        query_obj = _index_query(archive, query)
        searcher = _zim_ops_mod.Searcher(archive)
        search = searcher.search(query_obj)
        total_results = search.getEstimatedMatches()
        if total_results == 0:
            return f'No search results found for "{echo_query}"', 0

        page, scan = self._scan_filtered_search(
            archive, search, total_results, namespace, content_type, limit, offset
        )

        filter_text = _format_filter_text(namespace, content_type)
        if scan.filtered_count == 0:
            return f'No filtered matches for "{echo_query}"{filter_text}', 0
        if offset >= scan.filtered_count:
            return (
                f'Found {scan.filtered_count} filtered matches for "{echo_query}"'
                f"{filter_text}, but offset {offset} exceeds total results."
            ), scan.filtered_count

        results = self._build_filtered_results(
            page, content_type, offset, query=query, archive=archive
        )
        result_text = _format_filtered_response(
            query,
            filter_text,
            results,
            scan,
            total_results,
            offset,
            limit,
            display_query=display_query,
        )
        return result_text, scan.filtered_count

    def _scan_filtered_search(
        self,
        archive: Archive,
        search: Any,
        total_results: int,
        namespace: Optional[str],
        content_type: Optional[str],
        limit: int,
        offset: int,
    ) -> Tuple[List[Tuple[str, Any, str, str]], "_FilteredScanState"]:
        """Stream search results in batches, applying filters and skip counter.

        Streaming with a skip counter avoids the old pattern that materialised
        ``offset + limit`` Entry objects via ``get_entry_by_path`` for every
        candidate in that window — pathological for high offsets (e.g.
        ``offset=9900, limit=100`` materialised ~10k entries to return 100).
        We only materialise entries we will actually emit.
        """
        page: List[Tuple[str, Any, str, str]] = []
        filtered_count = 0
        scanned = 0
        scan_cap_hit = False
        # Canonical paths already counted by this scan, so warc2zim
        # query-string variants (foo.htm and foo.htm?x=1) never consume a
        # result slot — in the skip phase or the emit phase. Scan-scoped
        # (not page-scoped): a page-scoped set let a variant consume a
        # ``filtered_count`` slot the cursor never accounted for, shifting
        # the resume window one row early per in-page duplicate and
        # re-emitting the page tail on the next page.
        seen_canonical: set[str] = set()
        has_new_scheme = getattr(archive, "has_new_namespace_scheme", False)
        # When namespace-only filtering is active (no content_type), the
        # entry namespace is derivable from the path string without an
        # archive lookup, so skipped entries cost nothing.
        need_entry_for_filter = bool(content_type)

        # New-scheme search hits are always C (the only iterable surface).
        # If the caller asked for any other namespace we'd otherwise scan the
        # full result set and find nothing — short-circuit to empty.
        if has_new_scheme and namespace and namespace != "C":
            return page, _FilteredScanState(
                filtered_count=0,
                scanned=0,
                scan_cap_hit=False,
                total_filtered_is_lower_bound=False,
            )

        while scanned < total_results and len(page) < limit:
            if scanned >= _FILTERED_MAX_SCAN:
                scan_cap_hit = True
                break
            batch_start = scanned
            batch_end = min(
                batch_start + _FILTERED_BATCH_SIZE, total_results, _FILTERED_MAX_SCAN
            )
            batch = list(search.getResults(batch_start, batch_end - batch_start))
            scanned = batch_end
            if not batch:
                break

            for batch_idx, entry_id in enumerate(batch):
                if namespace and not self._matches_cheap_namespace(
                    entry_id, namespace, has_new_scheme=has_new_scheme
                ):
                    continue
                # A query-string variant of an entry this scan already
                # counted — skip it without consuming a slot so scanning
                # continues and the page still fills to ``limit``.
                canonical = canonical_result_path(entry_id)
                if canonical in seen_canonical:
                    continue
                # Cheap-skip semantics: when no content_type filter is
                # active, ``filtered_count`` counts distinct namespace-
                # matching candidates (not just successfully materialised
                # ones). When a content_type filter IS active,
                # ``filtered_count`` counts distinct entries that passed
                # both filters. The two semantics differ slightly —
                # entries that fail the post-redirect namespace re-check
                # count toward the namespace-only offset but not the
                # combined one — but pagination is internally consistent
                # within each path (`> offset` emit gate, monotonic
                # counter).
                if not need_entry_for_filter and filtered_count < offset:
                    seen_canonical.add(canonical)
                    filtered_count += 1
                    continue

                materialised = self._materialise_filtered_entry(
                    archive,
                    entry_id,
                    namespace,
                    content_type,
                    has_new_scheme=has_new_scheme,
                )
                if materialised is None:
                    if not need_entry_for_filter:
                        # The cheap-skip phase above counts candidates it
                        # never materialises, so failures must consume a
                        # slot here too — otherwise the next page's skip
                        # window lands early and re-emits rows.
                        seen_canonical.add(canonical)
                        filtered_count += 1
                    continue

                seen_canonical.add(canonical)
                filtered_count += 1
                if filtered_count > offset and len(page) < limit:
                    page.append(materialised)
                    if len(page) >= limit:
                        # The batch tail past this entry was never examined;
                        # record true consumption so the lower-bound check
                        # below sees that the scan stopped early.
                        scanned = batch_start + batch_idx + 1
                        break

        # ``total_filtered_is_lower_bound`` is True when we stopped scanning
        # before exhausting the result set — either because the page filled
        # short of the scan tail, OR because the scan cap fired. The cap
        # case was previously masked, which made ``done`` flip to True at
        # the cap (clients thought iteration was complete when filtered
        # entries remained past the cap). Both stopping conditions imply
        # the filtered count is a lower bound.
        #
        # A full page stopping short of the tail is not by itself a next
        # page: when every remaining candidate is a twin of a counted row or
        # fails the filters, the next page is empty. ``asthma quiz`` in
        # namespace C at ``limit=5`` said ``done: false`` on page 5 and served
        # 0 rows on page 6. So look past the page for one row the next page
        # would emit, by the same rules — R2-4's one-row-past-the-page.
        page_filled_short_of_scan = False
        if len(page) >= limit and scanned < total_results:
            page_filled_short_of_scan, scanned, lookahead_capped = (
                self._next_filtered_row_exists(
                    archive,
                    search,
                    start=scanned,
                    total_results=total_results,
                    namespace=namespace,
                    content_type=content_type,
                    has_new_scheme=has_new_scheme,
                    seen_canonical=seen_canonical,
                )
            )
            scan_cap_hit = scan_cap_hit or lookahead_capped
        return page, _FilteredScanState(
            filtered_count=filtered_count,
            scanned=scanned,
            scan_cap_hit=scan_cap_hit,
            total_filtered_is_lower_bound=page_filled_short_of_scan or scan_cap_hit,
        )

    def _next_filtered_row_exists(
        self,
        archive: Archive,
        search: Any,
        *,
        start: int,
        total_results: int,
        namespace: Optional[str],
        content_type: Optional[str],
        has_new_scheme: bool,
        seen_canonical: set[str],
    ) -> Tuple[bool, int, bool]:
        """Whether the page after a full one would emit a row.

        Returns ``(found, scanned, cap_hit)``. Walks the ranked stream from
        ``start`` with the scan's own rules — cheap namespace check, the
        scan-scoped canonical set, then materialisation — and stops at the
        first row that passes, at the end of the stream, or at the scan cap
        (where the answer is unknown, so the caller keeps the lower bound).
        Touches neither ``filtered_count`` nor the page: the resume offset is
        still the slot after the last row served.
        """
        scanned = start
        while scanned < total_results:
            if scanned >= _FILTERED_MAX_SCAN:
                return False, scanned, True
            batch_end = min(
                scanned + _FILTERED_BATCH_SIZE, total_results, _FILTERED_MAX_SCAN
            )
            batch = list(search.getResults(scanned, batch_end - scanned))
            if not batch:
                break
            for batch_idx, entry_id in enumerate(batch):
                if namespace and not self._matches_cheap_namespace(
                    entry_id, namespace, has_new_scheme=has_new_scheme
                ):
                    continue
                canonical = canonical_result_path(entry_id)
                if canonical in seen_canonical:
                    continue
                seen_canonical.add(canonical)
                if (
                    self._materialise_filtered_entry(
                        archive,
                        entry_id,
                        namespace,
                        content_type,
                        has_new_scheme=has_new_scheme,
                    )
                    is not None
                ):
                    return True, scanned + batch_idx + 1, False
            scanned = batch_end
        return False, scanned, False

    def _matches_cheap_namespace(
        self, entry_id: str, namespace: str, has_new_scheme: bool = False
    ) -> bool:
        """Cheap namespace filter from the path string (no archive lookup).

        In new-scheme archives every iterable / search-indexed entry is in C,
        so the only valid match is ``namespace == 'C'``. Path-prefix parsing
        on a new-scheme path like ``Evolution`` would falsely admit it as
        namespace ``E``.

        For old-scheme: ``entry_id`` is the path libzim returned; resolved
        ``entry.path`` may differ across redirects, but namespace agreement
        holds in practice (redirects within the same namespace are the
        common case; for cross-namespace redirects we accept the resolved
        entry's namespace when we materialise).
        """
        if has_new_scheme:
            return namespace == "C"

        if "/" in entry_id:
            cheap_namespace = entry_id.split("/", 1)[0]
        elif entry_id:
            cheap_namespace = entry_id[0]
        else:
            cheap_namespace = ""
        return self._canonicalise_namespace(cheap_namespace) == namespace

    def _materialise_filtered_entry(
        self,
        archive: Archive,
        entry_id: str,
        namespace: Optional[str],
        content_type: Optional[str],
        has_new_scheme: bool = False,
    ) -> Optional[Tuple[str, Any, str, str]]:
        """Resolve an entry and apply the post-redirect namespace + mime filters."""
        try:
            entry = archive.get_entry_by_path(entry_id)
        except Exception as e:
            logger.warning(f"Error filtering search result {entry_id}: {e}")
            return None

        # Use the resolved entry's namespace for the response so the value
        # shown matches what libzim actually surfaces (handles
        # cross-namespace redirects). New-scheme archives only surface C
        # via this path so we set it directly; old-scheme paths still carry
        # the namespace as a single-character prefix.
        if has_new_scheme:
            entry_namespace = "C"
        else:
            entry_namespace = ""
            if "/" in entry.path:
                entry_namespace = entry.path.split("/", 1)[0]
            elif entry.path:
                entry_namespace = entry.path[0]
        if namespace and (self._canonicalise_namespace(entry_namespace) != namespace):
            return None

        content_mime = ""
        if content_type:
            try:
                content_mime = entry.get_item().mimetype or ""
            except Exception:  # nosec B112 - intentional filter skip
                return None
            if not content_mime.startswith(content_type):
                return None

        return entry_id, entry, entry_namespace, content_mime

    def _build_filtered_results(
        self,
        page: List[Tuple[str, Any, str, str]],
        content_type: Optional[str],
        offset: int,
        query: Optional[str] = None,
        *,
        archive: Optional[Archive] = None,
    ) -> List[Dict[str, Any]]:
        """Project materialised entries onto SearchHit-shaped result dicts.

        Shared projection helper for both filtered-search surfaces —
        the markdown path (``_perform_filtered_search``) and the
        structured path (``_perform_filtered_search_data``). The two
        previously carried near-verbatim inline copies of this loop and
        drifted twice (see the P3-D1 note at the _data call site);
        keeping the projection here means the hit shape exists exactly
        once.

        Error rows preserve the scan-provided ``entry_namespace`` /
        ``content_mime`` when known, falling back to ``"unknown"`` only
        when the scan produced an empty value.
        """
        results: List[Dict[str, Any]] = []
        snippet_query = _snippet_query(query) if query else None
        for i, (entry_id, entry, entry_namespace, content_mime) in enumerate(page):
            try:
                title = entry.title or "Untitled"
                snippet = self._get_entry_snippet(
                    entry, query=snippet_query, archive=archive
                )
                if not content_type:
                    # No content_type filter means the scan never fetched
                    # the mimetype (tuple carries ""), so backfill it here.
                    try:
                        content_mime = entry.get_item().mimetype or content_mime
                    except Exception as e:
                        logger.debug(
                            f"Could not get mimetype for entry {entry_id}: {e}"
                        )
                results.append(
                    {
                        "path": entry_id,
                        "title": title,
                        "snippet": snippet,
                        "namespace": entry_namespace,
                        "content_type": content_mime,
                    }
                )
            except Exception as e:
                logger.warning(
                    f"Error processing filtered search result {entry_id}: {e}"
                )
                results.append(
                    {
                        "path": entry_id,
                        "title": f"Entry {offset + i + 1}",
                        "snippet": f"(Error getting entry details: {e})",
                        "namespace": entry_namespace or "unknown",
                        "content_type": content_mime or "unknown",
                    }
                )
        # Fid 71, same placement as ``_perform_search``: this projection is the
        # one point both filtered surfaces share — the structured page and the
        # markdown renderer, each with its own cache key — both built from the
        # ``query`` passed here. Error rows were labelled with their ranked
        # position above, before the reorder.
        return demote_crawl_artefacts(results, query=query)

    def get_search_suggestions_data(
        self, zim_file_path: str, partial_query: str, limit: int = 10
    ) -> "SearchSuggestionsResponse":
        """Structured variant of ``get_search_suggestions``.

        Returns the result dict directly (not a JSON string) so MCP tools
        can hand it straight to the SDK's structured-content path.

        ``get_search_suggestions`` is non-paginated (no cursor input,
        no offset), but the v2 Phase B contract still applies for
        uniformity: ``next_cursor=None``, ``total=len(results)``,
        ``page_info.offset=0``. ``done`` is False only when the backend
        saw a match beyond the page; that payload also carries
        ``page_info.total_is_lower_bound`` and a ``_meta.hint`` naming
        the continuation (a larger ``limit``), since ``offset`` is not
        honoured here.

        Raises:
            OpenZimMcpArchivePathError: If the ZIM file is missing or not an archive
            OpenZimMcpValidationError: If ``limit`` is outside ``1..50``.
            OpenZimMcpArchiveError: If suggestion generation fails
        """
        # Validate parameters
        if limit < 1 or limit > 50:
            raise OpenZimMcpValidationError("Limit must be between 1 and 50")
        if not partial_query or not partial_query.strip():
            empty_payload: Dict[str, Any] = {
                "partial_query": partial_query,
                "results": [],
                "next_cursor": None,
                "total": 0,
                "done": True,
                "page_info": {"offset": 0, "limit": limit, "returned_count": 0},
            }
            # Same structured reason as the fulltext / title modes, so an
            # empty prefix is distinguishable from a prefix with no matches.
            return cast(
                "SearchSuggestionsResponse",
                attach_meta(empty_payload, reason="bad_query"),
            )

        # Validate and resolve file path
        validated_path = self._validate_zim_path(zim_file_path)

        # Cache key bumped to v2b (Phase B) so v1.x cached responses (old
        # shape: suggestions/count keys) don't leak through after the upgrade;
        # v2d when a full page stopped implying ``done=False`` (R2-4) — a
        # persisted v2c payload would keep re-serving the bare continuation
        # signal for its TTL. The stat token (mtime_ns:size) invalidates
        # suggestions when the archive is replaced in place
        # (archive_stat_token contract).
        from openzim_mcp.bundle import archive_stat_token

        cache_key = (
            f"suggestions_data:v2d:{validated_path}:"
            f"{archive_stat_token(validated_path)}:{partial_query}:{limit}"
        )
        cached_result = self.cache.get(cache_key)
        if cached_result is not None:
            logger.debug(f"Returning cached suggestions dict for: {partial_query}")
            return cast("SearchSuggestionsResponse", cached_result)

        try:
            with _zim_ops_mod.zim_archive(validated_path) as archive:
                raw = self._generate_search_suggestions(archive, partial_query, limit)

            # ``_generate_search_suggestions`` returns the legacy
            # {partial_query, suggestions, count} shape. Adapt to the
            # contract here: rename ``suggestions`` → ``results`` at the
            # top level (the Phase A ``_meta.suggestions[]`` recovery
            # candidates are unrelated and live inside ``_meta``).
            # v3.3.1 field report (fid 71): suggest mode is served from here,
            # a different function from ``_assemble_find_response``, which is
            # why the finding — naming only two surfaces — missed it. Measured
            # 26.6% of top-5 rows scraper output on the shipped MedlinePlus
            # archive, against title's 26.1%: comparable. Note the
            # pool is already capped at ``limit`` by the generator above, so
            # this reorders the page it is given and cannot evict from it.
            # Keyed on ``partial_query``, like the cached page.
            suggestions = demote_crawl_artefacts(
                raw.get("suggestions", []), query=partial_query
            )
            actual_count = len(suggestions)

            # The suggestion pool is capped at ``limit``; we don't enumerate
            # the full match set. The generator over-fetches by one, so
            # ``has_more`` says whether a match exists beyond the page.
            # ``done`` used to be ``actual_count < limit`` — a full page
            # *assumed* more and signalled ``done=False`` with nothing to
            # continue on (R2-4). ``total`` is the number actually
            # returned: exact when ``done``, a lower bound otherwise
            # (flagged in ``page_info`` and via ``reason``).
            has_more = bool(raw.get("has_more", False))
            done = not has_more

            page_info: Dict[str, Any] = {
                "offset": 0,
                "limit": limit,
                "returned_count": actual_count,
            }
            if has_more:
                page_info["total_is_lower_bound"] = True
            payload: Dict[str, Any] = {
                "partial_query": partial_query,
                "results": suggestions,
                "next_cursor": None,
                "total": actual_count,
                "done": done,
                "page_info": page_info,
            }

            with_meta = attach_meta(
                payload,
                reason=None if done else "suggestion_total_is_lower_bound",
            )
            if has_more:
                # ``next_cursor`` is None and ``offset`` is not honoured,
                # so the continuation has to be spelled out.
                with_meta["_meta"]["hint"] = _unpaged_overflow_hint(
                    subject="suggestions", limit=limit, narrow="extend the prefix"
                )
            # Cache the post-attach payload (Phase B #12). A cold-cache
            # request that hits before the libzim title index has warmed
            # up can return zero suggestions for a query that will
            # produce results moments later — caching that empty payload
            # locks the query into "no suggestions" for the full TTL.
            # Only cache non-empty results.
            if actual_count > 0:
                self.cache.set(cache_key, with_meta)
            logger.info(f"Generated {actual_count} suggestions for: {partial_query}")
            return cast("SearchSuggestionsResponse", with_meta)

        except OpenZimMcpArchiveError:
            # Inner helper already raised a typed archive error with full
            # context. Don't re-wrap and double the message prefix.
            raise
        except Exception as e:
            logger.error(f"Suggestion generation failed for {partial_query}: {e}")
            raise OpenZimMcpArchiveError(f"Suggestion generation failed: {e}") from e

    def get_search_suggestions(
        self, zim_file_path: str, partial_query: str, limit: int = 10
    ) -> str:
        """Legacy JSON-string variant of ``get_search_suggestions_data``.

        Get search suggestions and auto-complete for partial queries.

        Args:
            zim_file_path: Path to the ZIM file
            partial_query: Partial search query
            limit: Maximum number of suggestions to return

        Returns:
            JSON string containing search suggestions

        Raises:
            OpenZimMcpArchivePathError: If the ZIM file is missing or not an archive
            OpenZimMcpValidationError: If ``limit`` is outside ``1..50``.
            OpenZimMcpArchiveError: If suggestion generation fails
        """
        return _json(
            self.get_search_suggestions_data(zim_file_path, partial_query, limit)
        )

    def _generate_search_suggestions(  # NOSONAR(python:S3776)
        self, archive: Archive, partial_query: str, limit: int
    ) -> Dict[str, Any]:
        """Generate search suggestions based on partial query.

        The archive's title/redirect index (``SuggestionSearcher``) is the
        primary source — prefix autocomplete is what that index is for, and
        it is what the tool description advertises. Xapian full-text hits,
        filtered by title substring, supplement it only when the title index
        leaves room on the page.

        The order used to be reversed, with the full-text pass
        short-circuiting the whole function whenever it returned anything at
        all. On MedlinePlus that meant ``diab`` answered with ``Diabetic
        Diet`` plus three genetics pages and reported ``done=True``, while
        the title index held 99 matches and ranked the canonical
        ``Diabetes`` page first: the index was never consulted, and
        completeness was asserted over a set the server had not looked at.

        Errors during iteration of individual entries are logged and skipped
        (per-entry isolation). Errors that escape the per-entry try/except
        propagate so callers can avoid caching a sentinel response — a
        transient libzim failure in this path was previously locked into the
        suggestions cache for the full TTL.
        """
        logger.info(
            f"Starting suggestion generation for query: '{partial_query}', "
            f"limit: {limit}"
        )

        suggestions, has_more, result_paths = self._get_suggestions_from_title_index(
            archive, partial_query, limit
        )

        # Full-text fallback: fills the rest of the page when the title
        # index is thin, and carries archives that ship no usable title
        # index at all.
        if len(suggestions) < limit:
            seen_paths = {s["path"] for s in suggestions}
            seen_titles = {s["text"].strip().lower() for s in suggestions}
            remaining = limit - len(suggestions)
            # R2-4: ask for one more than the page can hold so a full page
            # can tell "exactly ``limit`` exist" from "more lie beyond it".
            # ``has_more`` is the only honest basis for ``done=False`` —
            # this lookup takes no offset, so a continuation signal must
            # come with a hint.
            #
            # Sized by ``limit``, not by the slots left: the helper derives
            # its Xapian candidate window from the limit it is handed
            # (``limit * 5``), so asking for the leftovers shrank the window
            # rather than the answer — with one slot free it scanned 10
            # candidates instead of 50, matched none, and returned a short
            # page under ``done=True``. Take the leftovers from the result.
            from_search = self._get_suggestions_from_search(
                archive, partial_query, limit + 1
            )
            fresh = [
                s
                for s in from_search
                if s["path"] not in seen_paths
                and s["text"].strip().lower() not in seen_titles
            ]
            has_more = has_more or len(fresh) > remaining
            suggestions = suggestions + fresh[:remaining]

        # D6 (beta): both indexes routinely miss the canonical bare-title
        # article for common prefixes. ``suggestions for Photosyn`` returns
        # 15 results — ``PhotoSynth``, ``Photosyntesis`` (typo),
        # ``Photosynthetic_efficiency``, ``Photosynthesis_(song)`` etc. —
        # but NOT bare ``Photosynthesis``, which has score 1.0 in the title
        # index. Probe the title-index fast-path for the partial query
        # directly and prepend the canonical entry when it's a clean prefix
        # match and not already in the result list. Reuse the candidates the
        # title-index pass already pulled so the probe doesn't pay a second
        # ``suggest()`` round trip against the same archive.
        if suggestions:
            canonical = self._find_canonical_prefix_match(
                archive,
                partial_query,
                suggestions,
                result_paths=[str(p) for p in result_paths] or None,
            )
            if canonical is not None:
                suggestions = [canonical] + suggestions
                # Trim back to limit so the canonical doesn't push the
                # original last suggestion off the cliff unaccounted —
                # an evicted row is a real suggestion beyond the page.
                has_more = has_more or len(suggestions) > limit
                suggestions = suggestions[:limit]

        logger.info(f"Found {len(suggestions)} suggestions for '{partial_query}'")
        return {
            "partial_query": partial_query,
            "suggestions": suggestions[:limit],
            "count": len(suggestions[:limit]),
            "has_more": has_more,
        }

    def _get_suggestions_from_title_index(  # NOSONAR(python:S3776)
        self, archive: Archive, partial_query: str, limit: int
    ) -> Tuple[List[Dict[str, str]], bool, List[Any]]:
        """Suggestions from libzim's title/redirect suggestion index.

        Returns ``(suggestions, has_more, result_paths)``. The raw
        ``result_paths`` are handed back so the canonical probe can reuse
        them instead of issuing a second ``suggest()`` call.

        Replaces the pre-Phase-B strided ``_get_entry_by_id`` scan, which
        only inspected ~entry_count/step entries and missed almost
        everything on large archives.
        """
        partial_lower = partial_query.lower().strip()
        title_matches: List[Dict[str, Any]] = []
        suggestions: List[Dict[str, str]] = []

        try:
            suggestion_search = _zim_ops_mod.SuggestionSearcher(archive).suggest(
                partial_query
            )
            total = suggestion_search.getEstimatedMatches()
            logger.info(
                f"SuggestionSearcher matched {total} candidates for "
                f"'{partial_query}'"
            )
            # Pull a few extra so we can re-rank by start vs contains.
            max_results = min(total, max(limit * 5, 25)) if total else 0
            result_paths = (
                list(suggestion_search.getResults(0, max_results))
                if max_results
                else []
            )
        except Exception as e:
            logger.debug(f"SuggestionSearcher failed for '{partial_query}': {e}")
            return [], False, []

        seen_titles: set = set()
        for result_path in result_paths:
            try:
                entry = archive.get_entry_by_path(str(result_path))
                title = entry.title or ""
                path = entry.path or str(result_path)

                # Skip entries without meaningful titles
                if not title.strip() or len(title.strip()) < 2:
                    continue

                # Skip system/metadata entries (common patterns)
                if _is_pseudo_namespace_entry(path, title):
                    continue

                # One suggestion per title, matching the full-text pass this
                # one now runs ahead of. Distinct paths are not distinct
                # choices: MedlinePlus files each frame of a slideshow under
                # its own path with one shared title, and a quiz page appears
                # again as ``…?quiz=1``, so an undeduped page offered ten rows
                # carrying three articles. Dropping them here (rather than at
                # emit time) keeps the ``limit * 2`` candidate budget spent on
                # distinct articles, so ``has_more`` still counts suggestions
                # a caller could actually pick.
                title_key = title.strip().lower()
                if title_key in seen_titles:
                    continue
                seen_titles.add(title_key)

                title_lower = title.lower()

                # An article the query names outright outranks every merely
                # prefixed title. The comparison is against the leading
                # segment rather than the whole title because site-suffixed
                # corpora append their own name (and often a synonym list)
                # to every heading: MedlinePlus files ``Diabetes`` as
                # ``Diabetes | Type 1 Diabetes | Type 2 Diabetes |
                # MedlinePlus``, one of the LONGEST titles matching
                # ``diabetes``, so the shortest-title tiebreak below buried
                # the canonical page under half a dozen narrower ones.
                if _leading_title_segment(title_lower) == partial_lower:
                    title_matches.append(
                        {
                            "suggestion": title,
                            "path": path,
                            "type": "title_start_match",
                            "score": 150,
                        }
                    )
                # Prioritize titles that start with the query
                elif title_lower.startswith(partial_lower):
                    title_matches.append(
                        {
                            "suggestion": title,
                            "path": path,
                            "type": "title_start_match",
                            "score": 100,
                        }
                    )
                # Then titles that contain the query
                elif partial_lower in title_lower:
                    title_matches.append(
                        {
                            "suggestion": title,
                            "path": path,
                            "type": "title_contains_match",
                            "score": 50,
                        }
                    )
                else:
                    # Suggestion API may return fuzzy matches that don't
                    # textually contain the query — keep them but rank lower.
                    title_matches.append(
                        {
                            "suggestion": title,
                            "path": path,
                            "type": "title_suggest_match",
                            "score": 25,
                        }
                    )

                # Stop if we have enough matches
                if len(title_matches) >= limit * 2:
                    break

            except Exception as e:
                logger.warning(f"Error processing suggestion result {result_path}: {e}")
                continue

        logger.info(
            f"Suggestion processing complete: "
            f"candidates={len(result_paths)}, matches={len(title_matches)}"
        )

        # Sort by score and title length (prefer shorter, more relevant titles)
        title_matches.sort(key=lambda x: (-x["score"], len(x["suggestion"])))

        # Take the best matches. The loop above collects up to ``2 * limit``
        # candidates, so anything past ``limit`` is a match beyond the page.
        # ``getEstimatedMatches`` is deliberately NOT consulted here: it is a
        # loose estimate, and inflating ``has_more`` from it would advertise
        # "re-run with a larger limit" for pages the filtering had already
        # exhausted.
        has_more = len(title_matches) > limit
        for match in title_matches[:limit]:
            suggestions.append(
                {
                    "text": match["suggestion"],
                    "path": match["path"],
                    "type": match["type"],
                }
            )

        return suggestions, has_more, result_paths

    def _get_suggestions_from_search(  # NOSONAR(python:S3776)
        self, archive: Archive, partial_query: str, limit: int
    ) -> List[Dict[str, Any]]:
        """Get suggestions by using the search functionality as fallback."""
        suggestions: list[dict[str, str]] = []

        try:
            # Create a search query - try both exact and wildcard approaches.
            # ``Query``/``Searcher`` resolve via ``zim_operations`` so tests can
            # patch them at the original module path.
            query_obj = _zim_ops_mod.Query().set_query(partial_query)
            searcher = _zim_ops_mod.Searcher(archive)
            search = searcher.search(query_obj)

            total_results = search.getEstimatedMatches()
            logger.debug(f"Search found {total_results} matches for '{partial_query}'")

            if total_results == 0:
                return suggestions

            # Get a reasonable number of search results to extract titles from
            # Get more results to filter from
            max_results = min(total_results, limit * 5)
            result_entries = list(search.getResults(0, max_results))

            seen_titles = set()
            # Strip before classifying, matching Strategy 2 and the
            # canonical probe: a trailing-whitespace query still matches
            # in Xapian but would reject nearly every title below.
            partial_lower = partial_query.lower().strip()

            for entry_id in result_entries:
                try:
                    entry = archive.get_entry_by_path(entry_id)
                    title = entry.title or ""
                    path = entry.path or ""

                    if not title.strip() or title in seen_titles:
                        continue

                    # Skip system/metadata entries
                    if _is_pseudo_namespace_entry(path, title, extended=True):
                        continue

                    seen_titles.add(title)
                    title_lower = title.lower()

                    # Prioritize titles that start with the query
                    if title_lower.startswith(partial_lower):
                        suggestions.append(
                            {"text": title, "path": path, "type": "search_start_match"}
                        )
                    # Then titles that contain the query
                    elif partial_lower in title_lower:
                        suggestions.append(
                            {
                                "text": title,
                                "path": path,
                                "type": "search_contains_match",
                            }
                        )

                    # Stop when we have enough suggestions
                    if len(suggestions) >= limit:
                        break

                except Exception as e:
                    logger.warning(f"Error processing search result {entry_id}: {e}")
                    continue

            # Sort suggestions to prioritize better matches
            suggestions.sort(
                key=lambda x: (
                    (
                        0 if x["type"] == "search_start_match" else 1
                    ),  # Start matches first
                    len(x["text"]),  # Shorter titles first
                )
            )

            return suggestions[:limit]

        except Exception as e:
            logger.error(f"Error in search-based suggestions: {e}")
            return []

    def _find_canonical_prefix_match(
        self,
        archive: Archive,
        partial_query: str,
        existing: List[Dict[str, str]],
        *,
        result_paths: Optional[List[str]] = None,
    ) -> Optional[Dict[str, str]]:
        """D6 (beta): probe for the canonical title with this exact prefix.

        Wikipedia files ``Photosynthesis`` at path ``Photosynthesis`` with
        title ``Photosynthesis``; both libzim's SuggestionSearcher and
        Xapian search routinely miss the bare canonical article in favor
        of disambiguator-bearing variants (``Photosynthesis (song)``,
        ``Photosynthetic_efficiency``). Strategy 1 (search-based) returns
        15 hits, none of which is ``Photosynthesis`` because longer
        titles like ``Photosynthetic_efficiency`` rank higher on Xapian
        relevance. We re-probe via SuggestionSearcher and pick the
        SHORTEST title that starts with the partial — typically the bare
        canonical article — and prepend it when missing.

        Two strategies, tried in order:
          A. Disambiguator-strip: scan ``foo_(suffix)`` results and
             check if the un-suffixed root exists.
          B. Shortest-prefix-title: scan all results and pick the
             shortest title that starts with the partial.

        Returns ``None`` when neither resolves.
        """
        partial_clean = (partial_query or "").strip()
        if not partial_clean or len(partial_clean) < 2:
            return None
        if result_paths is None:
            result_paths = self._probe_suggestion_paths(archive, partial_clean)
        if not result_paths:
            return None

        partial_lower = partial_clean.lower()
        existing_paths = {
            e.get("path") for e in existing if isinstance(e.get("path"), str)
        }
        existing_titles = {
            e.get("text", "").lower()
            for e in existing
            if isinstance(e.get("text"), str)
        }

        canonical = self._canonical_via_disambiguator_strip(
            archive,
            result_paths,
            partial_lower,
            existing_paths,
            existing_titles,
        )
        if canonical is not None:
            return canonical
        return self._canonical_via_shortest_title(
            archive,
            result_paths,
            partial_lower,
            existing_paths,
            existing_titles,
        )

    @staticmethod
    def _probe_suggestion_paths(archive: Archive, partial_clean: str) -> List[str]:
        """Run a SuggestionSearcher probe and return result paths.

        Returns an empty list on any error or zero matches; the canonical
        probe degrades gracefully without surfacing the failure.
        """
        try:
            suggestion_search = _zim_ops_mod.SuggestionSearcher(archive).suggest(
                partial_clean
            )
            total = suggestion_search.getEstimatedMatches()
            if not total:
                return []
            max_results = min(total, 25)
            return [str(p) for p in suggestion_search.getResults(0, max_results)]
        except Exception as e:
            logger.debug(f"D6 SuggestionSearcher probe failed: {e}")
            return []

    def _canonical_via_disambiguator_strip(
        self,
        archive: Archive,
        result_paths: List[str],
        partial_lower: str,
        existing_paths: set,
        existing_titles: set,
    ) -> Optional[Dict[str, str]]:
        """Strategy A: derive a canonical root from ``foo_(suffix)`` hits.

        Wikipedia's pattern is unambiguous: any title with ``_(suffix)``
        has a corresponding base article (or disambiguation page) at the
        un-suffixed path. Verify via ``has_entry_by_path`` so we only
        promote articles that actually exist.
        """
        roots_seen: set[str] = set()
        for path_str in result_paths:
            root = self._extract_disambiguator_root(path_str, partial_lower)
            if root is None or root in roots_seen:
                continue
            roots_seen.add(root)
            if root in existing_paths:
                continue
            entry_info = self._resolve_entry(archive, root)
            if entry_info is None:
                continue
            title, path = entry_info
            if not title.lower().startswith(partial_lower):
                continue
            if title.lower() in existing_titles or path in existing_paths:
                continue
            return {"text": title, "path": path, "type": "title_start_match"}
        return None

    @staticmethod
    def _extract_disambiguator_root(path_str: str, partial_lower: str) -> Optional[str]:
        """Return the pre-``_(`` portion of ``path_str`` if it starts
        with ``partial_lower``, else None."""
        paren_idx = path_str.find("_(")
        if paren_idx <= 0:
            return None
        root = path_str[:paren_idx]
        if not root or not root.lower().startswith(partial_lower):
            return None
        return root

    @staticmethod
    def _resolve_entry(archive: Archive, path: str) -> Optional[Tuple[str, str]]:
        """Resolve ``path`` to ``(title, path)`` or None if absent / mocked."""
        try:
            if not archive.has_entry_by_path(path):
                return None
            entry = archive.get_entry_by_path(path)
            title = entry.title or path
            actual = entry.path or path
        except Exception:  # pragma: no cover — defensive
            return None
        if not isinstance(title, str) or not isinstance(actual, str):
            return None
        return title, actual

    @staticmethod
    def _is_shortest_title_candidate(
        title: str,
        path: str,
        partial_lower: str,
    ) -> bool:
        """Per-row predicate for the shortest-title Strategy B scan."""
        if not title or not path:
            return False
        if _is_pseudo_namespace_entry(path, title, extended=True):
            return False
        if not title.lower().startswith(partial_lower):
            return False
        return True

    def _canonical_via_shortest_title(
        self,
        archive: Archive,
        result_paths: List[str],
        partial_lower: str,
        existing_paths: set,
        existing_titles: set,
    ) -> Optional[Dict[str, str]]:
        """Strategy B: pick the shortest prefix-matching title.

        Catches archives where the canonical bare entry didn't appear
        alongside any parenthesised siblings. The minimum is taken over
        ALL prefix matches, including the ones already on the page: when
        the shortest is one of those there is no canonical gap to fill,
        and promoting the next-shortest would rank a longer title above
        the canonical (and trim a genuine suggestion off the end).
        """
        best: Optional[Tuple[str, str]] = None
        best_len = float("inf")
        for result_path in result_paths:
            entry_info = self._resolve_entry(archive, result_path)
            if entry_info is None:
                continue
            title, path = entry_info
            if not self._is_shortest_title_candidate(title, path, partial_lower):
                continue
            if len(title) < best_len:
                best = (title, path)
                best_len = len(title)
        if best is None:
            return None
        if best[1] in existing_paths or best[0].lower() in existing_titles:
            return None
        return {"text": best[0], "path": best[1], "type": "title_start_match"}

    @staticmethod
    def _find_entry_fast_path(archive: Any, title: str) -> Optional[Any]:
        """Try a small set of case variants to resolve ``title`` by path.

        libzim's ``has_entry_by_path`` is case-sensitive, so a user who
        types ``"climate change"`` against an archive that filed the entry
        as ``A/Climate_change`` would otherwise fall straight through to
        suggestion search (and miss the fast-path 1.0 score). Try the
        common natural variants in priority order: as-typed, capitalize-
        first-letter, title-case, lowercase, uppercase. Stop at the first
        hit. ``C/`` is tried before ``A/`` so new-scheme aliases win on
        modern archives; old-scheme A-namespace entries are still reached.

        Returns the resolved Entry on first match, or None on miss.
        """
        # Strongest signal first: an exact match against libzim's native
        # title index. This resolves titles whose on-disk path differs from
        # the title (e.g. title "Climate Change" filed at path "A/CC") that
        # the case-variant path probe below can never reach. ``has_entry_by_
        # title`` avoids the KeyError ``get_entry_by_title`` raises on a miss.
        try:
            if archive.has_entry_by_title(title):
                return archive.get_entry_by_title(title)
        except Exception as e:  # pragma: no cover — defensive
            logger.debug(f"_find_entry_fast_path title probe {title!r} failed: {e}")

        normalized = title.replace(" ", "_")
        # Order matters: most specific / common first. ``capitalize`` only
        # uppercases the first character; ``title`` upper-cases each word.
        variants: List[str] = []
        for candidate in (
            normalized,
            normalized.capitalize(),
            normalized.title(),
            normalized.lower(),
            normalized.upper(),
        ):
            if candidate not in variants:
                variants.append(candidate)
        for prefix in ("C/", "A/"):
            for variant in variants:
                full = f"{prefix}{variant}"
                try:
                    if archive.has_entry_by_path(full):
                        return archive.get_entry_by_path(full)
                except Exception as e:  # pragma: no cover — defensive
                    logger.debug(f"_find_entry_fast_path probe {full!r} failed: {e}")
        return None

    # Alphabet used for insertion + substitution edits. ASCII a-z + a few
    # common diacritics covers ~99% of Wikipedia titles in English-class
    # archives. Trying the full unicode letter set would inflate the
    # variant count by ~50× without proportional recall improvement.
    _TYPO_ALPHABET = tuple("abcdefghijklmnopqrstuvwxyz")

    # Longest title the typo prober will expand. Generous for real article
    # titles (Wikipedia's longest are ~120 chars) while bounding the ~52
    # variants-per-char blowup on arbitrary front-door input.
    _TYPO_MAX_TITLE_LENGTH = 128

    @staticmethod
    def _typo_variants(title: str) -> List[str]:
        """Yield single-edit variants of ``title`` for typo-tolerant lookup.

        Targets the four most common keystroke errors that survive the
        case-variant fast path AND produce no libzim suggestions:

          * Adjacent character transposition — ``"Einstien"`` →
            ``"Einstein"`` (swap of ``i``/``e`` at positions 5-6).
          * Single character deletion — ``"Pythoon"`` → ``"Python"``
            (extra ``o`` removed).
          * Single character insertion — ``"Photosythesis"`` →
            ``"Photosynthesis"`` (missing ``n`` between ``y`` and ``t``).
          * Single character substitution — ``"Wikipidia"`` →
            ``"Wikipedia"`` (i → e at position 5).

        Variants are de-duplicated. Whitespace is preserved; the caller
        (the fast path) is responsible for the space→underscore
        normalisation. Insertion/substitution are length-gated more
        strictly than deletion because they each multiply the search
        space by 26.
        """
        # Upper length gate: variant generation is ~52 strings per input
        # char, each a full copy of the title — an unbounded caller-supplied
        # title (the front door allows 4096 chars) ballooned to hundreds of
        # MB of variants and tens of thousands of index probes. No real
        # article title a typo probe can rescue is anywhere near this long.
        if len(title) > _SearchMixin._TYPO_MAX_TITLE_LENGTH:
            return []

        seen: set = {title}
        variants: List[str] = []

        # Adjacent character transposition. Skips no-op swaps where
        # the adjacent characters are identical (``"Coffee"`` → ``"Coffee"``).
        for i in range(len(title) - 1):
            if title[i] == title[i + 1]:
                continue
            v = title[:i] + title[i + 1] + title[i] + title[i + 2 :]
            if v not in seen:
                seen.add(v)
                variants.append(v)

        # Single character deletion. Capped to titles >= 4 chars on the
        # *result* (i.e. >= 5 on the input) — below that, deletions match
        # too many spurious short articles ("test" -> "tes" -> any 3-char
        # title is a false positive). The floor used to be 6, which never
        # generated the doubled-letter typo of a short name ("Kannt" ->
        # "Kant"); 5 keeps the 3-char spray out while admitting it.
        if len(title) >= 5:
            for i in range(len(title)):
                v = title[:i] + title[i + 1 :]
                if v and v not in seen:
                    seen.add(v)
                    variants.append(v)

        # Single character insertion (Phase A #14 named regression
        # target: "Photosythesis" → "Photosynthesis"). Length-gated at
        # 5+ chars to suppress 3-char query false positives ("cat" →
        # "cats", "cart", etc.). We try the full ASCII a-z alphabet
        # because the most common case — a missing letter — is by
        # definition a letter NOT in the input ("Photosythesis" is
        # missing 'n', which doesn't appear in the user's keystrokes).
        # Variant count is bounded at ``26 × (n+1)`` for an n-char
        # title; each variant is a B-tree lookup against the libzim
        # path index, so even ~400 variants finish in <100ms.
        if len(title) >= 5:
            for i in range(len(title) + 1):
                for c in _SearchMixin._TYPO_ALPHABET:
                    v = title[:i] + c + title[i:]
                    if v not in seen:
                        seen.add(v)
                        variants.append(v)

        # Single character substitution — handles the wrong-key case
        # ("Wikipidia" → "Wikipedia", i → e at position 5). Same length
        # gate as insertion; full alphabet because the substituting
        # letter is, by definition, NOT the one typed.
        if len(title) >= 5:
            for i in range(len(title)):
                if not title[i].isalpha():
                    continue
                original = title[i].lower()
                for c in _SearchMixin._TYPO_ALPHABET:
                    if c == original:
                        continue
                    v = title[:i] + c + title[i + 1 :]
                    if v not in seen:
                        seen.add(v)
                        variants.append(v)

        return variants

    # After the first hit, keep probing for at most this many extra
    # variants. Caps the worst-case latency at
    # ``first_hit_position + _TYPO_MAX_EXTRA_PROBES`` fast-path lookups
    # so a typo with a canonical reachable two positions later doesn't
    # explode into a full ~700-variant scan.
    _TYPO_MAX_EXTRA_PROBES = 32

    def _find_entry_typo_fallback_with_suggestions(
        self,
        archive: Any,
        title: str,
        *,
        suggestion_limit: int,
    ) -> Tuple[Optional[Any], List[str]]:
        """Single-sweep typo probe (best entry + verified suggestions).

        Walks the ~700-variant typo set once, calling
        ``_find_entry_fast_path`` per variant, and returns both the best
        entry hit and the verified suggestion titles in one pass. This
        replaced an earlier two-function design that iterated the variant
        set twice — once for the entry, once for the suggestion titles —
        which on a ``find_entry_by_title`` zero-hit cold path doubled the
        archive lookup count and blew through the spec's 30 ms budget.

        Returns ``(best_entry, verified_titles)``:

        - ``best_entry`` is the canonical-preferred hit (``_TYPO_MAX_
          EXTRA_PROBES`` extra probes after first hit, redirect chain
          followed), or ``None``.
        - ``verified_titles`` is the canonical-title list for
          ``_meta.suggestions``, capped at ``suggestion_limit``.
        """
        if len(title) < self.config.search.fuzzy_title_min_query_len:
            return None, []
        # H15: the typo sweep generates ~26*(n+1) insertions + ~25*n
        # substitutions per probe (each itself up to 11 index lookups), so a
        # single failed multi-word window costs ~10k+ index probes. A
        # multi-word title is never a SINGLE-edit typo of a real entry title,
        # so restrict the sweep to single-token probes — this is where the
        # promotion fan-out's sliding windows otherwise burned the most time.
        if len(title.split()) > 1:
            return None, []

        best: Optional[Any] = None
        best_is_canonical = False
        extra_probes = 0
        verified: List[str] = []
        seen_titles: set[str] = set()
        # One suggestion searcher for the whole sweep; built lazily so a
        # sweep that resolves every variant through the exact probes never
        # pays for it.
        title_index: Optional[Any] = None
        for variant in self._typo_variants(title):
            # Stop once the extra-probe budget after the first hit is spent,
            # or earlier if the best entry is already canonical and the
            # suggestion pool is full. The pool alone can never end the
            # sweep: ``seen_titles`` dedupes by title, so a misspelling that
            # reaches a single article leaves ``verified`` at 1 forever and
            # the sweep ran every variant — each one a title-index
            # suggestion query since the D26 verification landed.
            if best is not None:
                if extra_probes >= self._TYPO_MAX_EXTRA_PROBES or (
                    best_is_canonical and len(verified) >= suggestion_limit
                ):
                    break
                extra_probes += 1

            try:
                entry = self._find_entry_fast_path(archive, variant)
                if entry is None:
                    if title_index is None:
                        title_index = _zim_ops_mod.SuggestionSearcher(archive)
                    entry = self._verify_variant_via_title_index(
                        archive, variant, searcher=title_index
                    )
            except Exception:  # nosec B112 - a variant that raises did not resolve
                continue
            if entry is None:
                continue

            source_is_canonical = not bool(getattr(entry, "is_redirect", False))
            resolved = self._follow_redirect_chain(entry)

            # Update the verified-titles pool for _meta.suggestions.
            resolved_title = resolved.title or entry.title or variant
            if resolved_title not in seen_titles and len(verified) < suggestion_limit:
                verified.append(resolved_title)
                seen_titles.add(resolved_title)

            # Update the best-entry candidate.
            if best is None:
                best = resolved
                best_is_canonical = source_is_canonical
            elif source_is_canonical and not best_is_canonical:
                best = resolved
                best_is_canonical = True
        return best, verified

    # Suggestion rows examined per typo variant when verifying it against
    # the title index. The top few prefix matches are enough to tell a real
    # word from a non-word; deeper rows only add cost.
    _TYPO_VERIFY_SUGGESTION_ROWS = 3

    def _verify_variant_via_title_index(
        self, archive: Any, variant: str, *, searcher: Optional[Any] = None
    ) -> Optional[Any]:
        """Resolve a typo ``variant`` through the title index.

        ``_find_entry_fast_path`` verifies a candidate only through exact
        title equality and the ``C/``/``A/`` path conventions. On
        site-scraped archives neither can ever hold — titles carry a site
        suffix (``Diabetes | MedlinePlus``) and paths are URLs
        (``medlineplus.gov/diabetes.html``) — so the whole Levenshtein-1
        sweep verified nothing and the advertised typo tolerance never
        fired. Ask libzim's suggestion index instead and accept a row whose
        title starts with the variant as a *whole word*: ``Diabetes`` is
        verified by ``Diabetes | Type 1 Diabetes ...`` and ``Kant`` by
        ``Kant, Immanuel | ...``, while the non-word ``Diabete`` (which the
        prefix index matches just as happily) is not.

        ``searcher`` lets the sweep reuse one ``SuggestionSearcher`` across
        its ~400 variants. Returns the matching Entry (pre-redirect; the
        caller walks the chain) or ``None``. Never raises.
        """
        wanted = variant.strip().lower()
        if not wanted:
            return None
        try:
            if searcher is None:
                searcher = _zim_ops_mod.SuggestionSearcher(archive)
            suggestion = searcher.suggest(variant)
            if suggestion.getEstimatedMatches() <= 0:
                return None
            paths = list(suggestion.getResults(0, self._TYPO_VERIFY_SUGGESTION_ROWS))
        except Exception as e:
            logger.debug(f"title-index verification of {variant!r} failed: {e}")
            return None
        for path in paths:
            try:
                entry = archive.get_entry_by_path(path)
            except Exception as e:
                logger.debug(f"title-index verification read failed for {path}: {e}")
                continue
            entry_title = (getattr(entry, "title", "") or "").strip().lower()
            if _starts_with_whole_word(entry_title, wanted):
                return entry
        return None

    @staticmethod
    def _follow_redirect_chain(entry: Any) -> Any:
        """Best-effort redirect walk — thin wrapper over the shared helper.

        Delegates to
        :func:`openzim_mcp.zim.redirects.best_effort_redirect_chain`.
        Retained as a method so the existing call sites (and the
        monkeypatch in ``test_find_entry_by_title_characterization``) keep
        working unchanged. Returns the last real entry on any failure;
        never raises, never returns ``None``.
        """
        return best_effort_redirect_chain(entry)

    def _fast_path_row(
        self, archive: Any, title: str, file_path: str
    ) -> Optional[Dict[str, Any]]:
        """Probe the fast path for ``title``; return a result row or None.

        Tries a handful of case variants against ``C/<normalized>`` and
        ``A/<normalized>`` (legacy content namespace). libzim's path
        lookups are case-sensitive, so we expand a small set of natural
        variants — ``Climate change``, ``climate change``, ``Climate
        Change``, etc. — rather than asking callers to know exactly how
        the entry was filed. has_new_scheme archives accept ``C/<path>``
        as an alias for ``<path>``.

        Returns the score-1.0 result row on a hit, or ``None`` on a miss.
        The caller owns the loop control flow (break/continue) and the
        ``fast_path_hit`` flag.
        """
        fast_hit_entry = self._find_entry_fast_path(archive, title)
        if fast_hit_entry is None:
            return None
        # Post-a14 sweep: walk the redirect chain so the
        # reported path is the canonical post-redirect
        # one. ``Big_Rapids_Michigan`` (comma-stripped
        # redirect) → ``Big_Rapids,_Michigan`` keeps the
        # cite_id stable across lookup-variant paths.
        # Post-b4 D1: capture the pre-redirect path so we
        # can annotate ``match_type`` with whether the
        # canonical lookup actually walked a redirect.
        # Post-b6 Z1: propagate the pre-redirect path
        # itself in the result row so the D1 filter can
        # check whether the redirect target is
        # semantically related to the user's query.
        fast_pre_path = getattr(fast_hit_entry, "path", None)
        fast_hit_entry = self._follow_redirect_chain(fast_hit_entry)
        fast_post_path = getattr(fast_hit_entry, "path", None)
        fast_match_type = "redirect" if fast_pre_path != fast_post_path else "direct"
        return {
            "path": fast_hit_entry.path,
            "title": fast_hit_entry.title or title,
            "score": 1.0,
            "zim_file": file_path,
            "match_type": fast_match_type,
            "pre_redirect_path": str(fast_pre_path or ""),
        }

    def _typo_fallback_row(
        self,
        archive: Any,
        title: str,
        file_path: str,
        *,
        suggestion_limit: int,
    ) -> Tuple[Optional[Dict[str, Any]], List[str]]:
        """Run the single-sweep typo probe; return ``(row_or_none, variants)``.

        One pass collects both the typo-corrected best hit AND the
        verified alt-spelling suggestions. The previous code ran two
        separate ~700-variant sweeps on the same archive, doubling the
        worst-case latency on cold-miss queries.

        Returns the ``typo_corrected`` result row (or ``None``) plus the
        fresh verified alt-spelling titles. The caller owns the
        ``fuzzy_path_hit`` flag and the verified-variant accumulation.
        """
        typo_entry, fresh_variants = self._find_entry_typo_fallback_with_suggestions(
            archive, title, suggestion_limit=suggestion_limit
        )
        if typo_entry is None:
            return None, fresh_variants
        # Post-a14 sweep: typo-fallback variants
        # almost always land on a redirect (the
        # canonical title is exactly what they were
        # trying to reach by typo-correcting). Walk
        # the chain so cite_id consumers see the
        # canonical path.
        typo_entry = self._follow_redirect_chain(typo_entry)
        resolved_typo_title = typo_entry.title or title
        row = {
            "path": typo_entry.path,
            "title": resolved_typo_title,
            # Score set from config (default 0.85).
            # Below 0.95 (suggestion-rank top) and
            # well below 1.0 (exact match) so a
            # fuzzy hit never silently outranks a
            # legitimate result from another file.
            "score": self.config.search.fuzzy_title_score_penalty,
            "zim_file": file_path,
            "match_type": "typo_corrected",
        }
        return row, fresh_variants

    def _assemble_find_response(
        self,
        aggregate_results: List[Dict[str, Any]],
        *,
        title: str,
        limit: int,
        files: List[str],
        fast_path_hit: bool,
        fuzzy_path_hit: bool,
        verified_variants: List[str],
        reason: Optional[str] = None,
    ) -> "FindEntryResponse":
        """Sort, dedupe, and assemble the contract envelope.

        Pure transformation of the per-file accumulated state — no
        archive access, no control flow. Mirrors the legacy post-loop
        block exactly. ``reason`` overrides the derived ``0_hits`` verdict
        (the blank-query page is ``bad_query``, not a miss).
        """
        structured_suggestions_limit = self.config.search.structured_suggestions_limit

        # Sort results so exact case-insensitive matches (score=1.0) lead;
        # otherwise preserve per-file rank order.
        aggregate_results.sort(key=lambda r: -r["score"])

        # Post-a14 sweep self-audit: dedupe by (zim_file, path) AFTER
        # sorting so the highest-scored row wins. The F3 redirect-
        # chain canonicalisation collapses ``Bilogy`` and ``Biology``
        # suggestions onto the same canonical path; without this
        # dedup the response would carry two rows for the same
        # article (one from each suggestion that resolved to the
        # canonical). Pre-F3, the rows had distinct paths so no
        # dedup was needed.
        #
        # v3.3.1 field report (fid 59): the key is the CANONICAL path, not
        # the raw one. warc2zim files a query-string URL variant as its own
        # entry with an identical title, and the title index ranks the twins
        # side by side — ``type 2 diabetes`` on MedlinePlus spent ranks 4/5
        # and 7/8 of a ten-row page on two articles, then footed the page
        # with "re-run with a larger limit", which only pulls in more
        # variants. Full-text search has collapsed these on
        # ``canonical_result_path`` since D27 (``_collect_distinct_hits``);
        # title mode was the last surface still showing both. The sort above
        # means the survivor is whichever twin the index ranked higher.
        #
        # A shared title collapses too, as suggest mode's title-index pass
        # does: MedlinePlus files each slideshow frame under its own path with
        # one title, so ``stroke`` gave four of ten rows to "Stroke - series".
        # The first row always survives, so ``find_title_match`` still reads
        # the same ``results[0]``.
        seen: set[tuple[str, str]] = set()
        seen_titles: set[tuple[str, str]] = set()
        deduped: List[Dict[str, Any]] = []
        for row in aggregate_results:
            zim_file = str(row.get("zim_file", ""))
            key = (zim_file, canonical_result_path(str(row.get("path", ""))))
            title_key = (zim_file, str(row.get("title") or "").strip().lower())
            if key in seen or (title_key[1] and title_key in seen_titles):
                continue
            seen.add(key)
            seen_titles.add(title_key)
            deduped.append(row)
        # v3.3.1 field report (fid 71) is NOT applied here, deliberately.
        # This list is score-descending, and ``title_promotion.find_title_match``
        # reads ``results[0]`` and gates on ``score >= min_score`` — so
        # demoting here silently blanks the canonical promotion probe, a later
        # fallback pass wins instead, and its hit is hoisted to rank 1 stamped
        # ``score: 1.0``. Measured: ``title 'Swollen glands'`` led with
        # ``medlineplus.gov/hormones.html`` at 1.0, an article this query does
        # not otherwise return at all, on a medical archive. The demote runs at
        # the response edge instead (``tools/zim_search._handle_title_mode``),
        # after promotion has read the ordering it depends on.
        aggregate_results = deduped

        # Build _meta.suggestions[] from archive-verified typo variants.
        # Two cases surface them (spec §14.4):
        #   * No results of any kind — pure recovery hints.
        #   * A fuzzy hit is returned — the variant that matched is shown
        #     so the caller can verify the auto-correction rather than
        #     silently accepting it.
        # When the response carries a non-fuzzy hit, suggestions stay
        # empty so confident matches aren't muddled by alt-spelling noise.
        suggestions: List[Dict[str, str]] = []
        if not aggregate_results or fuzzy_path_hit:
            for resolved in verified_variants[:structured_suggestions_limit]:
                suggestions.append({"type": "alt_spelling", "value": resolved})

        if reason is None and not aggregate_results:
            reason = "0_hits"

        # Trim to limit and build the contract envelope. ``find_entry_by_title``
        # is non-paginated (no cursor input, no offset), but the v2 Phase B
        # contract still applies for uniformity: ``next_cursor=None``,
        # ``total=len(results)``, ``page_info.offset=0``. ``done`` was
        # stamped True even when the trim dropped rows (R2-4); a trimmed
        # page now says so, with the lower-bound flag and the ``limit``
        # hint, because ``offset`` is not honoured here either.
        trimmed_results = aggregate_results[:limit]
        has_more = len(aggregate_results) > limit
        page_info: Dict[str, Any] = {
            "offset": 0,
            "limit": limit,
            "returned_count": len(trimmed_results),
        }
        if has_more:
            page_info["total_is_lower_bound"] = True
        payload: Dict[str, Any] = {
            "query": title,
            "results": trimmed_results,
            "next_cursor": None,
            "total": len(trimmed_results),
            "done": not has_more,
            "page_info": page_info,
            "fast_path_hit": fast_path_hit,
            "fuzzy_path_hit": fuzzy_path_hit,
            "files_searched": len(files),
        }
        with_meta = attach_meta(
            payload,
            suggestions=suggestions if suggestions else None,
            reason=reason,
        )
        if has_more:
            with_meta["_meta"]["hint"] = _unpaged_overflow_hint(
                subject="title matches", limit=limit, narrow="lengthen the title"
            )
        return cast("FindEntryResponse", with_meta)

    def find_entry_by_title_data(
        self,
        zim_file_path: str,
        title: str,
        cross_file: bool = False,
        limit: int = 10,
    ) -> "FindEntryResponse":
        """Structured variant of ``find_entry_by_title``.

        Returns the result dict directly (not a JSON string) so MCP tools
        can hand it straight to the SDK's structured-content path.

        Implementation order:
          1. Direct path probe in C/ and A/ namespaces against a small set of
             case variants (fast path) — handles the common "user typed
             lowercase" case without paying for a suggestion search.
          2. libzim suggestion search (title-indexed) — primary fallback.
             Results carry rank-derived scores; an exact case-insensitive
             title match is promoted to score 1.0 and flips fast_path_hit.
          3. Return list sorted by score (descending).
        """
        if limit < 1 or limit > 50:
            raise OpenZimMcpValidationError(
                f"limit must be between 1 and 50 (provided: {limit})"
            )
        # Empty / whitespace-only title: the same structured reason the
        # fulltext and suggest modes return, so a model can self-correct
        # without parsing an error envelope. This used to raise a generic
        # validation error — one tool, three contracts for one mistake.
        if not title or not title.strip():
            return self._assemble_find_response(
                [],
                title=title,
                limit=limit,
                files=[],
                fast_path_hit=False,
                fuzzy_path_hit=False,
                verified_variants=[],
                reason="bad_query",
            )

        if cross_file:
            files = [f["path"] for f in self.list_zim_files_data() if f.get("path")]
        else:
            validated = self._validate_zim_path(zim_file_path)
            files = [str(validated)]

        # H15: cache single-archive title lookups per (path, stat token, title,
        # limit). find_entry_by_title_data is otherwise uncached and re-opens
        # the archive on EVERY call, yet a single zim_query fans out to it
        # dozens of times (query-rewrite probes, sliding-window promotion
        # passes, Z3/Z4 discriminator probes). The result depends only on the
        # archive content, so the stat-token key invalidates on file change.
        # This also collapses the M30 Pass-1/Pass-3 and L4 duplicate-probe
        # re-queries into cache hits. cross_file aggregates multiple archives,
        # so it is left uncached. Bumped to v2 when ``done``,
        # ``page_info.total_is_lower_bound`` and the site-suffixed ``exact_ci``
        # score changed the payload for an unchanged archive.
        find_cache_key: Optional[str] = None
        if not cross_file:
            try:
                from openzim_mcp.bundle import archive_stat_token

                find_cache_key = (
                    f"find_title:v2:{files[0]}:"
                    f"{archive_stat_token(Path(files[0]))}:{title}:{limit}"
                )
            except Exception:
                # Stat failed (e.g. a not-yet-existent / mocked path) — skip
                # caching and run uncached rather than break the lookup.
                find_cache_key = None
            if find_cache_key is not None:
                cached_find = self.cache.get(find_cache_key)
                if cached_find is not None:
                    return cast("FindEntryResponse", cached_find)

        aggregate_results: List[Dict[str, Any]] = []
        fast_path_hit = False
        fuzzy_path_hit = False
        title_lower = title.lower()
        # Verified typo-variant titles accumulated during the per-file
        # typo-fallback probe. Used only when *all* archives return
        # zero hits, to populate ``_meta.suggestions`` with values the
        # caller can re-issue as a fresh query (Phase A #6 fix).
        verified_variants: List[str] = []
        verified_variants_seen: set[str] = set()
        structured_suggestions_limit = self.config.search.structured_suggestions_limit

        for file_path in files:
            try:
                with _zim_ops_mod.zim_archive(file_path) as archive:
                    # Fast path: a direct case-variant path/title probe.
                    # The helper returns the score-1.0 row or None; the
                    # loop owns the control flow and the flag update.
                    fast_row = self._fast_path_row(archive, title, file_path)
                    if fast_row is not None:
                        aggregate_results.append(fast_row)
                        fast_path_hit = True
                        if not cross_file:
                            break
                        continue

                    # Fallback: libzim suggestion search (title-indexed).
                    # Note: ``Archive.suggest()`` does not exist; the public
                    # API is ``SuggestionSearcher(archive).suggest(text)``.
                    try:
                        suggestion_search = _zim_ops_mod.SuggestionSearcher(
                            archive
                        ).suggest(title)
                        total = suggestion_search.getEstimatedMatches()
                        if total > 0:
                            # R2-4: pull at least one row past the page so the
                            # assembler's trim can tell "exactly ``limit``
                            # matched" from "more exist" — pulling exactly
                            # ``limit`` made every full page claim ``done``.
                            # Small pages read the whole fixed window, so an
                            # exact match ranked past the page is still seen
                            # and sorted to the top before the trim. Rank
                            # scores decay against a fixed window, so the
                            # extra rows leave the page's scores alone.
                            paths = list(
                                suggestion_search.getResults(
                                    0, max(limit + 1, _TITLE_SUGGESTION_WINDOW)
                                )
                            )
                            # Score by rank — first result is the best
                            # libzim suggestion match. Legacy behaviour was a
                            # hardcoded 0.8 for every hit, which made the
                            # ``score`` field decorative; rank-based scoring
                            # gives callers a real ordering signal. An exact
                            # case-insensitive title match is promoted to
                            # 1.0 (and flips fast_path_hit) so callers can
                            # recognise the strongest possible match.
                            #
                            # Sweep follow-up: decay against the FIXED
                            # window below, not ``len(paths)`` — dividing
                            # by the returned-row count made a row's score
                            # depend on the caller's ``limit`` (rank 1
                            # scored 0.6333 at limit=10 but 0.475 at
                            # limit=2 for the same suggestion), skewing
                            # cross-archive merges. Rank 0 still scores
                            # 0.95, so the 0.95/0.8 top-row promotion
                            # gates are unaffected.
                            for idx, path in enumerate(paths):
                                try:
                                    entry = archive.get_entry_by_path(path)
                                except Exception as e:
                                    logger.debug(
                                        f"find_entry_by_title suggestion read "
                                        f"failed for {path}: {e}"
                                    )
                                    continue
                                # Post-a14 sweep: report canonical post-
                                # redirect path so cite_id consumers
                                # always see the same key for the same
                                # article regardless of which redirect
                                # the suggestion index emitted.
                                # Post-b4 D1: track whether the
                                # redirect chain actually walked, so
                                # the row's ``match_type`` distinguishes
                                # a true canonical redirect (safe to
                                # auto-fetch at the 0.95 gate) from a
                                # raw fuzzy title-prefix suggestion
                                # (``Darwin's evolution`` → ``Evolution``
                                # at 0.95 — same score, not safe).
                                suggest_pre_path = getattr(entry, "path", None)
                                entry = self._follow_redirect_chain(entry)
                                suggest_post_path = getattr(entry, "path", None)
                                redirect_walked = suggest_pre_path != suggest_post_path
                                resolved_title = entry.title or path
                                # A site-suffixed title whose own name is
                                # the query (``Virtue Ethics | Internet
                                # Encyclopedia of Philosophy``) is an exact
                                # match too: without this, scraped archives
                                # topped out at 0.95 and the strict 1.0
                                # promotion gates could never fire.
                                exact_ci = (
                                    resolved_title.lower() == title_lower
                                    or strip_site_suffix(resolved_title).lower()
                                    == title_lower
                                )
                                if exact_ci:
                                    score: float = 1.0
                                    fast_path_hit = True
                                    match_type = "direct"
                                else:
                                    # Linearly decaying rank-score in (0, 0.95].
                                    # Capped below 1.0 so an exact match always
                                    # outranks any prefix/partial; floored so
                                    # ranks past the window keep a positive
                                    # score.
                                    score = round(
                                        max(
                                            0.95
                                            * (
                                                1.0
                                                - idx / _SUGGESTION_SCORE_DECAY_WINDOW
                                            ),
                                            0.05,
                                        ),
                                        4,
                                    )
                                    match_type = (
                                        "redirect"
                                        if redirect_walked
                                        else "fuzzy_suggest"
                                    )
                                aggregate_results.append(
                                    {
                                        "path": entry.path,
                                        "title": resolved_title,
                                        "score": score,
                                        "zim_file": file_path,
                                        "match_type": match_type,
                                        # Post-b6 Z1: propagate the
                                        # pre-redirect path so the D1
                                        # filter on possessive topics
                                        # can detect associative
                                        # redirects (pre-path unrelated
                                        # to the user's possessor
                                        # entity).
                                        "pre_redirect_path": str(
                                            suggest_pre_path or ""
                                        ),
                                    }
                                )
                    except Exception as e:
                        if not cross_file:
                            raise
                        logger.debug(
                            f"find_entry_by_title suggest() failed for "
                            f"{file_path}: {e}"
                        )

                    # Typo-tolerant fallback: when both fast path AND
                    # the libzim suggestion index came up empty, OR when
                    # the suggestions only yielded weak results (score < 0.7),
                    # try a small set of single-edit variants of the input
                    # (transposition / single deletion). Runs only as a
                    # last resort because the false-match rate isn't
                    # zero — we don't want it competing with real hits.
                    already_has_strong = any(
                        r.get("score", 0.0) >= 0.7 for r in aggregate_results
                    )
                    if not fast_path_hit and not already_has_strong:
                        suggestion_room = structured_suggestions_limit - len(
                            verified_variants
                        )
                        typo_row, fresh_variants = self._typo_fallback_row(
                            archive,
                            title,
                            file_path,
                            suggestion_limit=max(suggestion_room, 0),
                        )
                        if typo_row is not None:
                            aggregate_results.append(typo_row)
                            fuzzy_path_hit = True
                        # Whether or not the merged probe found a fuzzy
                        # hit, surface the verified alt-spelling pool so
                        # the response carries actionable suggestions in
                        # both branches (matching the spec §14.4 surfacing
                        # rule the legacy split-pass version implemented
                        # via two code paths).
                        for resolved in fresh_variants:
                            if resolved not in verified_variants_seen:
                                verified_variants.append(resolved)
                                verified_variants_seen.add(resolved)
                            if len(verified_variants) >= structured_suggestions_limit:
                                break
            except Exception as e:
                if not cross_file:
                    raise
                logger.debug(f"find_entry_by_title: skipped {file_path}: {e}")

        response = self._assemble_find_response(
            aggregate_results,
            title=title,
            limit=limit,
            files=files,
            fast_path_hit=fast_path_hit,
            fuzzy_path_hit=fuzzy_path_hit,
            verified_variants=verified_variants,
        )
        # Don't cache zero-hit responses: libzim's lazy title index can
        # return 0 matches transiently during warm-up, and a TTL-cached
        # "no results" would mask the index becoming ready (same policy
        # as the other cached search surfaces in this module).
        if find_cache_key is not None and response["results"]:
            self.cache.set(find_cache_key, response)
        return response

    def find_entry_by_title(
        self,
        zim_file_path: str,
        title: str,
        cross_file: bool = False,
        limit: int = 10,
    ) -> str:
        """Legacy JSON-string variant of ``find_entry_by_title_data``.

        Resolve a title or partial title to one or more entry paths.

        Returns:
            JSON string with query, ranked results, fast_path_hit flag,
            files_searched.
        """
        return _json(
            self.find_entry_by_title_data(zim_file_path, title, cross_file, limit)
        )

    def _find_entry_by_search(self, archive: Archive, entry_path: str) -> Optional[str]:
        """Find the actual entry path by searching for the entry.

        This method attempts to find an entry by searching for various parts
        of the provided path, handling common path encoding issues.

        Args:
            archive: ZIM archive instance
            entry_path: The requested entry path

        Returns:
            The actual entry path if found, None otherwise
        """
        # Re-import to honour test patches against ``libzim.search.Searcher``.
        # Tests for this method historically patched the upstream libzim
        # symbols rather than the ``zim_operations`` re-export, and the
        # original implementation had a function-local import that picked
        # up those patches.
        from libzim.search import (  # type: ignore[import-untyped]
            Query,
            Searcher,
        )

        # Hoist Searcher construction out of the loop. Each ``Searcher(archive)``
        # opens the archive's Xapian DB; building a fresh one per fallback term
        # multiplied that cost by up to 5x.
        try:
            searcher = Searcher(archive)
        except Exception as e:
            logger.debug(f"Searcher initialization failed: {e}")
            return None

        for search_term in self._extract_search_terms_from_path(entry_path):
            if len(search_term) < 2:  # Skip very short terms
                continue
            match = self._search_term_for_path(searcher, Query, search_term, entry_path)
            if match is not None:
                return match
        return None

    def _search_term_for_path(
        self,
        searcher: Any,
        query_factory: Any,
        search_term: str,
        entry_path: str,
    ) -> Optional[str]:
        """Run one search term and return the first result that matches the path.

        Returns ``None`` if the term yields no results, all results miss, or
        the search itself raises (a single bad term shouldn't abort the
        outer loop's other fallbacks).
        """
        try:
            logger.debug(f"Searching for entry with term: '{search_term}'")
            search = searcher.search(query_factory().set_query(search_term))
            total_results = search.getEstimatedMatches()
            if total_results == 0:
                return None
            max_results = min(total_results, 10)
            for result_path in search.getResults(0, max_results):
                result_path_str = str(result_path)
                if self._is_path_match(entry_path, result_path_str):
                    logger.debug(f"Found matching entry: {result_path_str}")
                    return result_path_str
        except Exception as e:
            logger.debug(f"Search failed for term '{search_term}': {e}")
        return None

    def _extract_search_terms_from_path(self, entry_path: str) -> List[str]:
        """Extract potential search terms from an entry path.

        Args:
            entry_path: The entry path to extract terms from

        Returns:
            List of search terms to try
        """
        terms = []

        # Remove namespace prefix if present (e.g., "A/Article" -> "Article")
        if "/" in entry_path:
            path_without_namespace = entry_path.split("/", 1)[1]
            terms.append(path_without_namespace)
        else:
            path_without_namespace = entry_path

        # Add the full path as a search term
        terms.append(entry_path)

        # Replace underscores with spaces (common in Wikipedia-style paths)
        if "_" in path_without_namespace:
            terms.append(path_without_namespace.replace("_", " "))

        # Replace spaces with underscores
        if " " in path_without_namespace:
            terms.append(path_without_namespace.replace(" ", "_"))

        # URL decode if it looks like it might be encoded
        try:
            decoded = urllib.parse.unquote(path_without_namespace)
            if decoded != path_without_namespace:
                terms.append(decoded)
        except Exception as e:
            logger.debug(f"URL decode failed for path '{path_without_namespace}': {e}")

        # Remove duplicates while preserving order
        seen = set()
        unique_terms = []
        for term in terms:
            if term not in seen:
                seen.add(term)
                unique_terms.append(term)

        return unique_terms

    def _is_path_match(self, requested_path: str, actual_path: str) -> bool:
        """Check if an actual path from search results matches the requested path.

        Args:
            requested_path: The originally requested path
            actual_path: A path from search results

        Returns:
            True if the paths are considered a match
        """
        # Exact match
        if requested_path == actual_path:
            return True

        # Extract the path part without namespace
        requested_part = (
            requested_path.split("/", 1)[1] if "/" in requested_path else requested_path
        )
        actual_part = (
            actual_path.split("/", 1)[1] if "/" in actual_path else actual_path
        )

        # Case-insensitive comparison
        if requested_part.lower() == actual_part.lower():
            return True

        # Compare with underscore/space variations
        requested_normalized = requested_part.replace("_", " ").lower()
        actual_normalized = actual_part.replace("_", " ").lower()
        if requested_normalized == actual_normalized:
            return True

        # URL encoding comparison
        try:
            requested_decoded = urllib.parse.unquote(requested_part).lower()
            actual_decoded = urllib.parse.unquote(actual_part).lower()
            if requested_decoded == actual_decoded:
                return True
        except Exception as e:
            logger.debug(f"URL decode comparison failed: {e}")

        return False

    def search_all_data(
        self,
        query: str,
        limit_per_file: int = 5,
    ) -> "SearchAllResponse":
        """Structured variant of ``search_all`` (Phase B contract).

        Top-level shape is a non-paginated ``PaginatedResponse[per_file]``
        — ``done`` is always ``True`` and ``next_cursor`` is always
        ``None`` because fan-out across archives happens in one shot.
        Each ``results[].result`` is itself a Phase B ``SearchResponse``
        carrying its own per-archive cursor.

        Per-file results are real dicts (the structured payload from
        ``search_zim_file_data``) rather than markdown strings — fixing
        the triple-stringification of the legacy ``search_all`` (where
        the per-file ``result`` field was a markdown blob escaped inside
        the outer JSON string).

        Args:
            query: Search query
            limit_per_file: Maximum hits to return per ZIM file (1-50, default 5)

        Returns:
            ``SearchAllResponse``-shaped dict. Each ``results[].result``
            is the structured search payload from ``search_zim_file_data``
            — a dict, not a string. Aggregate counts (``files_searched``,
            ``files_with_hits``, ``files_searched_successfully``,
            ``files_failed``) live at the top level alongside the
            contract keys.
        """
        if not query or not query.strip():
            raise OpenZimMcpValidationError(
                "Input is empty or contains only whitespace/control characters"
            )
        if limit_per_file < 1 or limit_per_file > 50:
            raise OpenZimMcpValidationError(
                f"limit_per_file must be between 1 and 50 "
                f"(provided: {limit_per_file})"
            )

        files = self.list_zim_files_data()
        per_file: List[Dict[str, Any]] = []
        # H22: aggregate wall-clock budget across the fan-out.
        # ``0`` disables.
        import time as _time

        total_timeout = float(
            getattr(
                getattr(self.config, "search", None),
                "search_all_total_timeout_seconds",
                0.0,
            )
            or 0.0
        )
        deadline = _time.monotonic() + total_timeout if total_timeout > 0 else None
        budget_exceeded = False
        for file_info in files:
            path = file_info.get("path")
            if not path:
                continue
            # Stop iterating once the aggregate budget is gone — the threadpool
            # slot frees instead of blocking on another full Xapian search.
            if deadline is not None and _time.monotonic() >= deadline:
                budget_exceeded = True
                break
            try:
                payload = self.search_zim_file_data(
                    path, query, limit_per_file, 0, start_index=False
                )
                _total = payload.get("total", 0) or 0
                per_file.append(
                    {
                        "zim_file_path": path,
                        "name": file_info.get("name"),
                        "result": payload,
                        "has_hits": _total > 0,
                        # H14: success entries carry ``error=False`` so the
                        # per-file row is shape-stable across success and
                        # failure. The legacy contract stuffed a
                        # ``ToolErrorPayload`` into ``result`` for failures,
                        # making ``results[].result`` heterogeneous —
                        # sometimes a SearchResponse, sometimes an error
                        # envelope. Splitting the error into a sibling key
                        # keeps ``result`` a single TypedDict shape and gives
                        # small models a single boolean to branch on.
                        "error": False,
                    }
                )
            except Exception as e:
                logger.debug(f"search_all: skipped {path}: {e}")
                per_file.append(
                    {
                        "zim_file_path": path,
                        "name": file_info.get("name"),
                        "has_hits": False,
                        # H14: failure entries carry ``error=True`` plus an
                        # ``error_message`` / ``error_operation`` for context.
                        # ``result`` is None so the TypedDict shape stays
                        # uniform; callers branch on ``error`` instead of
                        # type-sniffing ``result``.
                        "result": None,
                        "error": True,
                        "error_operation": "search_zim_file",
                        "error_message": str(e),
                    }
                )

        files_searched = len(files)
        # H22: when the budget cut iteration short, ``done=True`` would
        # be a lie — there are unsearched archives. Flag with
        # ``budget_exceeded`` on the top-level payload and propagate as a
        # ``reason`` so the footer can render the actionable hint
        # ("budget exceeded; raise OPENZIM_MCP_SEARCH__SEARCH_ALL_TOTAL_TIMEOUT_SECONDS
        # or narrow zim_file_filter").
        meta_reason: Optional[str] = (
            "search_all_budget_exceeded" if budget_exceeded else None
        )
        return cast(
            "SearchAllResponse",
            attach_meta(
                {
                    "query": query,
                    "files_searched": len(per_file),
                    "files_available": files_searched,
                    "files_with_hits": sum(1 for r in per_file if r.get("has_hits")),
                    "files_searched_successfully": sum(
                        1 for r in per_file if not r.get("error")
                    ),
                    "files_failed": sum(1 for r in per_file if r.get("error") is True),
                    "budget_exceeded": budget_exceeded,
                    "results": per_file,
                    "next_cursor": None,
                    "total": files_searched,
                    "done": not budget_exceeded,
                    "page_info": {
                        "offset": 0,
                        "limit": files_searched,
                        "returned_count": len(per_file),
                    },
                },
                reason=meta_reason,
            ),
        )

    def search_all(
        self,
        query: str,
        limit_per_file: int = 5,
    ) -> str:
        """Legacy JSON-string variant of ``search_all_data``.

        Useful when the model doesn't know which ZIM file holds the
        information it needs. Skips files that can't be searched (corrupt,
        no full-text index) without aborting the rest.

        New callers should prefer ``search_all_data`` so the per-file
        result payload stays as a structured dict instead of being
        re-stringified inside the outer JSON envelope.

        Args:
            query: Search query
            limit_per_file: Maximum hits to return per ZIM file (1-50, default 5)

        Returns:
            JSON with per-file result groups (each ``result`` is itself a
            structured search payload) and aggregate counts.
        """
        return _json(self.search_all_data(query, limit_per_file))

    def search_top_k(
        self,
        archive: "Archive",
        query: str,
        *,
        k: int,
        validated_path: Optional[str] = None,
    ) -> list[dict]:
        """Top-K Xapian results from an open archive as a flat dict list.

        Used by synthesize.py as the primary stage of the pipeline.  Each hit
        has the shape ``{"path": str, "snippet": str, "score": float}``.

        ``path`` is the entry path string returned directly by
        ``search.getResults()`` (entry_id IS the path in libzim 9+).
        ``snippet`` is produced by ``_get_entry_snippet`` (content-processor
        extract, consistent with the rest of the search surface).
        ``score`` is set to the hit's rank-based inverse (1 / rank) as a
        lightweight proxy — libzim's Xapian binding does not expose raw BM25
        scores through the public Python API.

        ``validated_path`` (M31 residue): the on-disk path of ``archive``.
        Threaded into ``_get_entry_snippet`` so the query-independent
        snippet render is cached per (path, entry, stat-token) — without it
        the synthesize hot path re-renders the same entries the EntryBundle
        already rendered (the snippet-vs-bundle double render M31 targeted).

        warc2zim query-string twins (``quiz.htm`` / ``quiz.htm?quiz=1``)
        collapse on ``canonical_result_path`` like every other search
        surface; ``diabetes quiz`` spent four of ten citations on them. The
        survivor is whichever twin ranked higher, and the stream is read past
        ``k`` until ``k`` distinct pages are found or it ends.
        """
        query_obj = _index_query(archive, query)
        searcher = _zim_ops_mod.Searcher(archive)
        search = searcher.search(query_obj)
        total_results = search.getEstimatedMatches()
        if total_results == 0:
            return []
        entry_ids: List[str] = []
        seen_canonical: set[str] = set()
        read = 0
        while len(entry_ids) < k and read < total_results:
            want = min(k - len(entry_ids), total_results - read)
            batch = list(search.getResults(read, want))
            read += len(batch)
            for entry_id in batch:
                canonical = canonical_result_path(entry_id)
                if canonical not in seen_canonical:
                    seen_canonical.add(canonical)
                    entry_ids.append(entry_id)
            if len(batch) < want:
                # The estimate over-reported; the stream has ended.
                break
        hits: list[dict] = []
        for rank, entry_id in enumerate(entry_ids, start=1):
            try:
                entry = archive.get_entry_by_path(entry_id)
                snippet = self._get_entry_snippet(
                    entry,
                    # Same normalisation the interactive search rows get —
                    # this path fed the raw query, so operator words were
                    # still anchoring and bolding on the synthesize route.
                    query=_snippet_query(query),
                    validated_path=validated_path,
                    archive=archive,
                )
            except Exception as exc:
                logger.warning(
                    f"search_top_k: error fetching entry {entry_id!r}: {exc}"
                )
                snippet = ""
            score = 1.0 / rank  # rank-inverse proxy; no raw BM25 in libzim Python API
            hits.append({"path": entry_id, "snippet": snippet, "score": score})
        return hits

    def title_match_hit(
        self,
        archive: "Archive",
        title: str,
        *,
        validated_path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Resolve ``title`` against an open archive's title-index fast path
        and return a search-top-k-shaped hit on success, ``None`` on miss.

        D3 / Op1 (v2.0.0a9): synthesize and other ranking-aware paths
        need to promote canonical title hits past BM25 noise without
        re-opening the archive. ``_find_entry_fast_path`` already knows
        the case-variant + namespace-prefix sweep; we wrap its result
        in the ``{path, snippet, score}`` shape that downstream stages
        expect, so the promoted entry plugs into the synthesize pipeline
        as if it had come from ``search_top_k``.

        Post-a14 sweep: walks the redirect chain to the canonical
        target via ``_follow_redirect_chain`` before reporting the
        path. Wikipedia archives carry many comma-stripped /
        case-normalised redirects (``Big_Rapids_Michigan`` →
        ``Big_Rapids,_Michigan``); without this, the synthesize
        ``cite_id`` and the BM25 ``cite_id`` for the same article
        diverge depending on which lookup variant matched, splitting
        multi-round-agent state across two distinct cite_ids.

        ``score`` is fixed at 1.0 — a fast-path title hit is the
        strongest possible signal we can produce, and the caller uses
        the value only to label the promoted entry; subsequent fusion
        respects positional order anyway.

        ``validated_path`` (M31 residue): the on-disk path of ``archive``,
        threaded into ``_get_entry_snippet`` so the snippet render engages
        the same per-(path, entry, stat-token) cache the interactive search
        path uses, instead of re-rendering on the synthesize hot path.
        """
        try:
            entry = self._find_entry_fast_path(archive, title)
        except Exception as e:
            logger.debug(f"title_match_hit fast-path failed for {title!r}: {e}")
            return None
        if entry is None:
            return None
        entry = self._follow_redirect_chain(entry)
        try:
            snippet = self._get_entry_snippet(
                # Deliberately NOT ``_snippet_query(title)``: this "query" is
                # an article TITLE, so its words are content, not syntax.
                # Normalising would turn "Sense and Sensibility" into the
                # terms "Sense Sensibility" and drop a word the entry is
                # literally named after.
                entry,
                query=title,
                validated_path=validated_path,
                archive=archive,
            )
        except Exception as e:
            logger.debug(f"title_match_hit snippet failed for {title!r}: {e}")
            snippet = ""
        return {"path": entry.path, "snippet": snippet, "score": 1.0}
