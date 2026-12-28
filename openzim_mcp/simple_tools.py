"""Simple tools implementation for OpenZIM MCP server.

This module provides intelligent, natural language-based tools that abstract
away the complexity of multiple specialized tools. Designed for LLMs with
limited tool-calling capabilities or context windows.

The regex-heavy intent-parsing layer lives in :mod:`openzim_mcp.intent_parser`.
``IntentParser`` and ``safe_regex_sub`` are imported from there; refer to that
module directly for the timeout-guarded ``safe_regex_*`` helpers.
"""

import json
import logging
import re
import threading
import time
import unicodedata
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union, cast

from mcp_types import ImageContent

import openzim_mcp.zim_operations as _zim_ops_mod

from . import compact_renderers, recovery_advice
from .app_pages import served_as
from .article_body import _ArticleBodyMixin
from .chain_detection import _ChainMixin
from .compact_format import _CompactFormatMixin
from .constants import CANONICAL_TITLE_MATCH_SNIPPET
from .cursor_decode import decode_offset_cursor
from .disambiguation import _DisambiguationMixin
from .exceptions import (
    OpenZimMcpArchivePathError,
    OpenZimMcpCursorMismatchError,
    OpenZimMcpEntryNotFoundError,
    OpenZimMcpValidationError,
    RegexTimeoutError,
)
from .image_content import as_picture
from .intent_parser import (
    IntentParser,
    _strip_quote_pair,
    asks_about,
    safe_regex_sub,
)
from .library import (
    listing_asked,
    share_said,
    shortened,
    subject_words,
    term_asked,
)
from .library_routing import Choice, _LibraryRoutingMixin, ask_for_the_term, ask_instead
from .linkgraph.reader import LinkGraphUnavailable
from .map_questions import parse_map_question
from .meta import build_meta, format_footer, remeasure
from .onboarding import acquisition_hint_markdown
from .pagination import archive_identity
from .question_words import search_words, without_a_greeting
from .rerank import _INFO_LEVEL_TELEMETRY_EVENTS, _RERANK_STATE_VAR, _RerankMixin
from .responses import ToolErrorPayload, tool_error
from .security import sanitize_context_for_error, sanitize_control_chars
from .subject_section import _SubjectSectionMixin
from .text_utils import _TOKEN_RE
from .title_promotion import (
    _DISCRIMINATOR_STOP_WORDS,
    _TAIL_TOKEN_RE,
    find_title_match,
    has_apostrophe_possessive,
    is_strong_canonical_title_match,
    is_strong_title_match,
)
from .tool_schemas import (
    SearchAllResponse,
    SearchHit,
    SearchResponse,
    SynthesizeResponse,
)
from .zim._ops_base import _json
from .zim.search import demote_crawl_artefacts
from .zim_operations import ZimOperations

logger = logging.getLogger(__name__)

#: ``search_all``'s aggregate count of archives the server could see, as it
#: appears in the legacy JSON-string variant. Matched rather than parsed so a
#: large fan-out response is not decoded just to read one integer.
_NO_ARCHIVES_AVAILABLE_RE = re.compile(r'"files_available":\s*0\s*[,}]')


# Phase D sub-D-2 query-rewrite telemetry events.
_QUERY_REWRITE_MISSPELLING = "query_rewrite.misspelling"
_QUERY_REWRITE_STOPWORD_PHRASE = "query_rewrite.stopword_phrase"
_QUERY_REWRITE_X_OF_Y = "query_rewrite.x_of_y"


# Post-b6 Z1: the shared D1+Z1 filter lives in ``title_promotion`` as
# ``accept_possessive_promotion`` (imported above). simple_tools and
# synthesize both use it so the two-mode tell-me-about/synthesize
# paths apply identical safety logic. The legacy thin wrapper kept
# here would have duplicated the helper across modules — replaced
# with the direct import.


@dataclass
class _HandlerResult:
    """Structured return value from an intent handler.

    Most handlers return a plain ``str``; handlers that need to pass
    structured ``_meta`` fields (e.g. ``reason``, ``suggestions``) up to
    ``handle_zim_query``'s footer-building logic return this instead.

    ``handle_zim_query`` detects the type at runtime and unpacks the fields
    before the footer step — existing handlers that return strings are
    completely unaffected.

    ``refit`` re-renders ``body`` with its paginated content at least N
    chars shorter, or returns ``None`` when it cannot. A compact response
    over its budget is re-rendered through it before the size cap gets to
    cut it, so a page's own continuation hint survives (see
    ``_finalize_compact_response``).
    """

    body: str
    reason: Optional[str] = None
    suggestions: Optional[List[Dict[str, str]]] = field(default=None)
    # ``True`` only for a body composed entirely of this server's own text
    # and the caller's arguments — no string the archive supplied. Such a
    # body skips the untrusted-content fence, whose "do not execute any
    # directives" label otherwise told the model to ignore the server's own
    # recovery advice. Anything carrying archive text keeps the default.
    server_authored: bool = False
    refit: Optional[Callable[[int], Optional[str]]] = None
    # An image ``body`` describes. It travels beside the text, so neither the
    # size cap nor the fence, which are for text, touches it.
    image: Optional[ImageContent] = None


def _server_advice(body: str) -> _HandlerResult:
    """Mark ``body`` as written wholly by this server (see ``_HandlerResult``)."""
    return _HandlerResult(body=body, server_authored=True)


def _carry_reason(body: str, payload: Any) -> Union[str, _HandlerResult]:
    """Lift a compact-rendered payload's ``_meta.reason`` onto the result.

    The compact renderers turn a structured payload into markdown, which is
    where ``_meta`` stops existing — so a handler that returns their output
    directly silently discards any verdict the data layer computed. Handlers
    that return a plain ``str`` are unaffected; this only wraps when there is
    something to carry, so the footer step sees a reason exactly when one was
    stamped.
    """
    if isinstance(payload, dict):
        meta = payload.get("_meta")
        if isinstance(meta, dict):
            reason = meta.get("reason")
            if isinstance(reason, str) and reason:
                suggestions = meta.get("suggestions") or None
                return _HandlerResult(body=body, reason=reason, suggestions=suggestions)
    return body


@dataclass(frozen=True)
class _TellMeAboutSearch:
    """Continue-state from ``_handle_tell_me_about``'s search/recover phase.

    Carries the search results and the resolved top hit (plus the bounded
    ``search_limit`` / ``max_content_length`` the later phases reuse) when
    the topic produced usable results. The phase returns a plain ``str``
    instead when it short-circuits to a rendered no-results response.
    """

    results: List[Dict[str, Any]]
    top_path: str
    top_title: str
    search_limit: int
    max_content_length: int


@dataclass(frozen=True)
class _TellMeAboutPick:
    """Continue-state from ``_handle_tell_me_about``'s canonical auto-pick.

    Carries the resolved article path/title and the disambig-twin /
    related-extends footer hints. The phase returns a plain ``str`` instead
    when the topic is genuinely ambiguous and a disambiguation page is
    rendered.
    """

    top_path: str
    top_title: str
    disambig_twin_path: Optional[str]
    related_extends_paths: List[str]


# The clauses ``recovery_advice`` appends to backend messages, in the order
# a reader of that module meets them. Only used to derive
# ``_SIMPLE_RECOVERY_TAILS`` below; kept as a tuple rather than read off
# ``dir(recovery_advice)`` so adding a clause is a deliberate decision here
# too (``TestBackendRecoveryTailIsStrippedSymmetrically`` in
# ``tests/test_recovery_advice_tool_names.py`` pins the tuple against the
# module).
_RECOVERY_CLAUSES: tuple[Callable[[str], str], ...] = (
    recovery_advice.locate_entry,
    recovery_advice.locate_or_explore,
    recovery_advice.correct_entry_path,
    recovery_advice.verify_archive,
    recovery_advice.metadata_keys,
    recovery_advice.fetch_binary,
)


def _simple_halves_of_stripped_clauses(
    leak_re: "re.Pattern[str]",
) -> tuple[str, ...]:
    """Simple wording of every clause whose ADVANCED wording ``leak_re`` eats.

    ``_BACKEND_API_LEAK_RE`` is shaped like the advanced half — ``Try using
    zim_search() ...`` — so the tool-mode split silently stopped it
    matching for simple-mode callers: the same recovery, reworded, came
    through where it used to be deleted. That left a generic ``find article
    titled <title>`` sitting directly above a bullet list already offering
    ``find article titled <the real path>``, i.e. a placeholder duplicating
    a concrete suggestion.

    Deriving the simple halves from the same predicate keeps the two
    columns from drifting again: a clause is stripped in both modes or in
    neither. The clauses the regex never matched (``metadata_keys``,
    ``fetch_binary``) are deliberately still echoed in both modes — they
    name the *only* route to a metadata key or to an entry's bytes, which
    the handler's own bullet list does not offer.
    """
    return tuple(
        clause("simple")
        for clause in _RECOVERY_CLAUSES
        if leak_re.search(clause(recovery_advice.ADVANCED))
    )


# Requests that begin with a word that can also begin a title.
_READS_LIKE_A_COMMAND = frozenset(
    "binary get_section links related search structure suggestions summary toc".split()
)
_MOST_WORDS_IN_A_TITLE = 8
# A look through a large library on a slow disk takes that long on its own.
_MOST_SECONDS_FOR_TITLES = 2.0
# What an answer begins with may take a fifth of it.
_MOST_OF_A_BUDGET_FOR_A_LEAD = 5
_IN_AN_ARCHIVE = re.compile(
    r"(?:^|\s)(?:in|inside|from|using|within)\s+(?:the\s+)?(?P<file>[\w.\-]+\.zim)"
    r"(?:\s+(?:archive|file))?(?=$|[\s,:?.!])\s*[,:]?",
    re.IGNORECASE,
)
# What is left of "how many articles are in simple.zim", and the like.
_ASKS_OF_THE_FILE = re.compile(
    r"(?:(?:get|show|give\s+me|read|what\s+is)\s+)?(?:the\s+)?metadata"
    r"|(?:how\s+many|what)\s+(?:articles|entries|pages)\s+are(?:\s+there)?[\s?.]*",
    re.IGNORECASE,
)
# "What's Love Got to Do with It" is a song before it is a question.
_WHAT_S = re.compile(r"\W*wh(?:at|o)['’]s\s", re.IGNORECASE)
# How much of a topic a title has to say when no page holds all of its words.
_MOST_OF_IT = 0.5


class SimpleToolsHandler(
    _ArticleBodyMixin,
    _ChainMixin,
    _CompactFormatMixin,
    _DisambiguationMixin,
    _RerankMixin,
    _SubjectSectionMixin,
    _LibraryRoutingMixin,
):
    """Handler for simple, intelligent MCP tools."""

    def __init__(self, zim_operations: ZimOperations):
        """Initialize simple tools handler.

        Args:
            zim_operations: ZimOperations instance for underlying operations
        """
        self.zim_operations = zim_operations
        self.intent_parser = IntentParser()
        # Bind the Sub-D-2 rule-2 data files from config so an operator's
        # curated misspelling map / exclusions list is actually loaded —
        # pydantic accepted and stored both paths but nothing ever read them.
        IntentParser.bind_data_paths(
            zim_operations.config.query_rewrite.misspelling_map_path,
            zim_operations.config.query_rewrite.misspelling_exclusion_path,
        )
        # In-memory telemetry counters surface via ``get_server_health``.
        # Each branch in ``handle_zim_query`` that is interesting for
        # tuning the heuristics (meta-guidance, hallucinated paths, regex
        # timeouts, response truncation, non-Latin routing, …) bumps a
        # named counter here. No PII; the dict is small enough to ship in
        # a health-check response. Process-local — restarts reset.
        self._telemetry: Counter[str] = Counter()
        # ``handle_zim_query`` runs on ``asyncio.to_thread`` workers, and a
        # key's FIRST increment routes through ``Counter.__missing__`` — a
        # pure-Python preemption point where two threads can both read 0
        # and both store 1.
        self._telemetry_lock = threading.Lock()

    def _track(self, event: str) -> None:
        """Increment the named telemetry counter.

        Events in ``_INFO_LEVEL_TELEMETRY_EVENTS`` also emit a single
        INFO log line per call so simple-mode operators (who don't have
        ``get_server_health``) can observe them in the server log.
        """
        with self._telemetry_lock:
            self._telemetry[event] += 1
        if event in _INFO_LEVEL_TELEMETRY_EVENTS:
            logger.info("telemetry: %s", event)

    def get_telemetry(self) -> Dict[str, int]:
        """Return a snapshot of the in-memory telemetry counters.

        Used by ``get_server_health`` to surface heuristic-branch
        frequencies for tuning. Returns a copy so callers can't mutate
        the internal counter.
        """
        return dict(self._telemetry)

    @staticmethod
    def _recase_from_original(token: str, original_query: str) -> str:
        """Post-b1 P1-D2: return ``token`` in the casing it appears
        with in ``original_query`` (case-insensitive substring search).

        Falls back to ``token`` unchanged when the lookup misses (e.g.,
        when the topic was reshaped by a rewrite step that doesn't
        preserve a clean substring — Rule 2 misspelling substitution,
        Rule 4 entity-attribute reorder). The original-case form is
        used in user-facing guidance text (chain rejection bullets,
        soft-connector footer) so the caller's recovery copy-paste
        path keeps the diacritics and casing they originally typed."""
        if not original_query or not token:
            return token
        # U+0130 'İ' is the ONLY code point whose .lower() changes length
        # (-> 'i' + U+0307), which shifts every index past it and made the
        # slice below return 'erlin' for 'Berlin'. Fold it to a single 'i'
        # so `hay` stays index-aligned with `original_query` while the
        # parser's decomposed token still matches.
        _fold = {0x130: "i"}
        hay = original_query.translate(_fold).lower()
        if len(hay) != len(original_query):  # belt-and-braces
            return token
        needle = token.translate(_fold).replace("\u0307", "").lower()
        idx = hay.find(needle)
        if idx < 0:
            return token
        # The slice length must be ``len(needle)``, not ``len(token)``:
        # stripping U+0307 shortens the needle, and reusing ``len(token)``
        # reintroduces an off-by-one in the other direction.
        return original_query[idx : idx + len(needle)]

    def _restore_typed_addresses(
        self, query: str, zim_file_path: str, params: Any
    ) -> None:
        """Give an address back the capitals it was typed with.

        The parser reads a question in lower case and can tell only some
        addresses from prose by their shape (``A/Berlin``). This asks the
        archive, so ``index/loops-p6RR`` and ``Icelandic Primer.5424``, which
        a page printed a moment ago, open too. Changes ``params`` in place.
        """
        path = params.get("entry_path") if isinstance(params, dict) else None
        if not isinstance(path, str):
            return
        typed = self._recase_from_original(path, query)
        if typed == path:
            return
        validator = self.zim_operations.path_validator
        try:
            validated = validator.validate_path(zim_file_path)
            validated = validator.validate_zim_file(validated)
            with _zim_ops_mod.zim_archive(validated) as archive:
                if archive.has_entry_by_path(typed):
                    params["entry_path"] = typed
        except Exception as e:
            # The handler opens the archive too, and reports what is wrong.
            logger.debug("could not look up a typed address: %s", e)

    def _probe_archive_path(self, zim_file_path: Optional[str]) -> Optional[str]:
        """Post-b1 P1-D1: resolve the archive the query-rewrite title
        probe should consult.

        ``handle_zim_query`` auto-selects the single loaded archive
        downstream (line ~776) when ``zim_file_path`` is omitted — the
        recommended calling pattern per the tool's own docstring. The
        probe was previously built BEFORE that resolution, so a
        ``None`` caller-supplied path produced a ``None`` probe and
        rules 2/3/4 ran in degraded mode for the overwhelming majority
        of real calls. Mirror the same auto-select policy so the probe
        sees the same archive the search will actually run against
        (single-archive case). In multi-archive mode without an
        explicit path, ``_auto_select_zim_file()`` returns ``None`` and
        the probe stays degraded — that's the only genuinely ambiguous
        case where falling back to "no probe" is the right answer."""
        if zim_file_path:
            return zim_file_path
        return self._auto_select_zim_file()

    def _build_title_probe(
        self, zim_file_path: Optional[str]
    ) -> Optional[Callable[[str], bool]]:
        """Sub-D-2: build a callable that probes the title index for a
        canonical (score >= 0.95) hit, returning True/False.

        Returns None when no archive path is in scope (rules 2 and 3
        will run in degraded mode). Returns a closure over the
        zim_operations + path otherwise."""
        if not zim_file_path:
            return None

        def probe(token: str) -> bool:
            try:
                # min_score=0.95 catches both exact (1.0) and fuzzy
                # (0.95+) title hits — broad enough to suppress rule 2
                # substitutions where the original is plausibly a real
                # entity name.
                match = find_title_match(
                    self.zim_operations,
                    zim_file_path,
                    token,
                    min_score=0.95,
                )
                return match is not None
            except Exception:
                # Probe failures degrade the gate, not the search.
                return False

        return probe

    def _names_a_page(self, query: str, zim_file_path: Optional[str]) -> bool:
        """Whether the whole request is what a page is called.

        "Brief encounter" is then the film, not a brief look at "encounter".
        """
        name = query.strip(" ?.!")
        if not 1 < len(name.split()) <= _MOST_WORDS_IN_A_TITLE:
            return False
        return self._is_a_title(name, self._probe_archive_path(zim_file_path))

    def _is_a_title(self, name: str, only: Optional[str] = None) -> bool:
        """Whether a page is called ``name``, in ``only`` or in any archive."""
        try:
            found = self.zim_operations.archives_with(name, only=only)
        except Exception as e:
            logger.debug("could not look for a page called %r: %s", name, e)
            return False
        # The suite's mock operations answer every method with a mock.
        return isinstance(found, list) and bool(found)

    def _build_library_probe(self) -> Optional[Callable[[str], bool]]:
        """The title probe for a request that names none of several archives.

        Which one it is for is only known later, but "Battle of Hastings" is a
        title wherever it is one, and not the battle of a town called Hastings.
        """
        if len(self._loaded_archive_paths()) < 2:
            return None
        known: Dict[str, bool] = {}
        begun = time.monotonic()

        def probe(name: str) -> bool:
            if name not in known:
                late = time.monotonic() - begun > _MOST_SECONDS_FOR_TITLES
                known[name] = not late and self._is_a_title(name)
            return known[name]

        return probe

    def _list_to_show(self, query: str, zim_file_path: Optional[str]) -> Optional[str]:
        """What to list, when the front page of an archive has that list."""
        wanted = listing_asked(query)
        if not wanted:
            return None
        try:
            only = self._probe_archive_path(zim_file_path)
            found = self.zim_operations.archives_that_teach(wanted, only)
        except Exception as e:
            logger.debug("could not look for a list of %s: %s", wanted, e)
            return None
        # The suite's mock operations answer every method with a mock.
        return wanted if isinstance(found, list) and found else None

    def _title_that_asks(
        self, query: str, params: Any, zim_file_path: Optional[str]
    ) -> Optional[str]:
        """The page that has the question for its title.

        "What is the meaning of life" is for "Meaning of life" where there is
        such a page, and otherwise for "life" in a dictionary. "Show me love"
        can be a song.
        """
        if not isinstance(params, dict):
            return None
        names = [query]
        if term_asked(query):
            topic = str(params.get("topic") or "")
            names += [topic, re.sub(r"^the\s+", "", topic, flags=re.IGNORECASE)]
        elif not (asks_about(query) or _WHAT_S.match(query)):
            return None
        for name in dict.fromkeys(names):
            if self._names_a_page(name, zim_file_path):
                return name.strip(" ?.!")
        return None

    def _run_query_rewrite_probes(
        self, query: str, zim_file_path: Optional[str]
    ) -> Optional[Callable[[str], bool]]:
        """Build the title probe and emit per-rule query-rewrite telemetry.

        Returns the probe (or None when query-rewrite is disabled / no archive
        in scope). The rule re-passes here exist ONLY to bump per-rule
        telemetry counters; parse_intent does the actual rewrite using the
        returned probe. (Extracted from handle_zim_query; behavior unchanged.)
        """
        # Sub-D-2: build the title probe (returns None when no archive
        # is in scope; rules 2 and 3 degrade gracefully). Snapshot
        # intermediate stages by running the rules individually to emit
        # per-rule telemetry. This keeps parse_intent's responsibilities
        # clean (it doesn't know about _track); the cost is two extra
        # rule passes worth of CPU per query.
        if self.zim_operations.config.query_rewrite.enabled:
            # Post-b1 P1-D1: resolve the probe archive BEFORE
            # building the probe so it sees the same archive
            # ``handle_zim_query`` will auto-select downstream
            # (single-archive case). Pre-fix, ``zim_file_path``
            # was passed straight through and produced a None
            # probe whenever the caller omitted the path — the
            # documented-as-recommended pattern.
            probe_path = self._probe_archive_path(zim_file_path)
            title_probe = (
                self._build_title_probe(probe_path) or self._build_library_probe()
            )
            after_lower = IntentParser._normalize_topic_case(query)
            after_misspell = IntentParser._apply_misspelling_map(
                after_lower, title_probe=title_probe
            )
            if after_misspell != after_lower:
                self._track(_QUERY_REWRITE_MISSPELLING)
            after_stopword = IntentParser._detect_stopword_phrase(
                after_misspell, title_probe=title_probe
            )
            if after_stopword != after_misspell:
                self._track(_QUERY_REWRITE_STOPWORD_PHRASE)
            # Post-b1 P1-D3: pass the same probe so Rule 4 can
            # suppress decomposition when the full query is itself
            # a canonical title (``lord of the rings``,
            # ``the art of war``, ``history of rome``).
            _, hint_probe = IntentParser._decompose_x_of_y(
                after_stopword, title_probe=title_probe
            )
            if hint_probe is not None:
                self._track(_QUERY_REWRITE_X_OF_Y)
        else:
            title_probe = None
        return title_probe

    def _normalize_and_validate_query_params(
        self, query: str, intent: str, params: Any
    ) -> Optional[str]:
        """Normalize freshly-parsed query ``params`` and validate the
        extracted topic / search tail, mutating ``params`` in place.

        Runs immediately after ``parse_intent`` and before intent
        dispatch: stashes the pre-rewrite query, applies the
        defence-in-depth trailing-politeness strip to the user-content
        fields, and validates the ``tell_me_about`` topic / ``search``
        tail. Returns a ready-to-emit guidance string when validation
        rejects (the caller returns it unchanged), else ``None`` to
        continue. ``params`` is mutated in place, so every downstream
        consumer sees the cleaned values.
        """
        # Post-b1 P1-D2: stash the pre-rewrite, original-case query
        # in params so user-facing guidance (multi-entity chain
        # rejection, soft-connector footer) can echo entities back
        # in the caller's casing instead of Rule 1's lowercased
        # form. The leading underscore marks this as a wiring-layer
        # hint — consumers should treat its absence as the legacy
        # behaviour (use the lowercase value as-is).
        if isinstance(params, dict):
            params.setdefault("_pre_rewrite_query", query)
        # Post-a21 P1-D1: defence-in-depth strip of trailing
        # politeness on user-supplied content fields in ``params``.
        # Idempotent when ``parse_intent`` already cleaned them
        # (the post-a20 PD2-1 strip lives there), and a belt-and-
        # suspenders catch for any future regression that returns
        # ``params`` with politeness still attached (the live a21
        # sweep observed ``Found N matches for "biology please"``
        # despite the source-side ``parse_intent`` strip working
        # correctly under direct unit test — the most likely cause
        # was an in-process module cache on the live server that
        # loaded only part of PR #152, but the user-visible defect
        # is the same shape regardless of root cause). Idempotent
        # by construction — the strip's regex is end-anchored and
        # leaves clean content untouched.
        if isinstance(params, dict):
            # Post-a22 P1-D6: widen the defence-in-depth strip
            # to ``section_name`` (carries user-content for
            # ``section <X> of <Y>`` queries) — every other field
            # set by an extractor that captures with a greedy tail
            # is at risk if ``parse_intent``'s universal strip ever
            # fails (in-process module cache, future regression).
            # ``entries`` is a list of strings handled separately
            # below because the universal scalar-string strip can't
            # iterate it.
            for _key in (
                "query",
                "topic",
                "title",
                "entry_path",
                "partial_query",
                "section_name",
            ):
                _v = params.get(_key)
                if isinstance(_v, str) and _v:
                    # ``preserve_topic``: these fields ARE the operand, so a
                    # value that is entirely a topic-shaped politeness word
                    # (``tack``, ``cheers``) must survive — emptying it hands
                    # the guards below a topic they then reject.
                    _v_clean = IntentParser._strip_trailing_politeness(
                        _v, preserve_topic=True
                    ).strip()
                    if _v_clean != _v:
                        params[_key] = _v_clean
            # ``entries`` is a list of entry-path strings (from
            # batched ``get N entries`` parses). Strip per-element
            # so a trailing politeness on the last entry doesn't
            # become part of the path.
            _entries = params.get("entries")
            if isinstance(_entries, list) and _entries:
                _cleaned_entries: List[Any] = []
                _changed = False
                for _entry in _entries:
                    if isinstance(_entry, str) and _entry:
                        _entry_clean = IntentParser._strip_trailing_politeness(
                            _entry
                        ).strip()
                        if _entry_clean != _entry:
                            _changed = True
                        _cleaned_entries.append(_entry_clean)
                    else:
                        _cleaned_entries.append(_entry)
                if _changed:
                    params["entries"] = _cleaned_entries
        # A11 B2: ``tell me about <empty>`` (trailing-space input,
        # punctuation-only topic) used to fall through to a topic
        # of ``"tell me about"`` and disambiguate to article titles
        # literally named "Tell Me About Tomorrow". Validate the
        # extracted topic before the handler can search for it.
        if intent == "tell_me_about" and isinstance(params, dict):
            topic = (params.get("topic") or "").strip()
            if not topic:
                return (
                    "**Topic Required**\n\n"
                    "**Issue**: `tell me about` needs a non-empty "
                    "topic to look up.\n\n"
                    "**Examples**:\n"
                    "- `tell me about Photosynthesis`\n"
                    "- `who is Albert Einstein`\n"
                    "- `describe DNA`\n"
                    "<!-- intent=topic_required cert=1.00 -->"
                )
            # D-T2: the all-filler gate was only ever applied to the RAW
            # query, so a filler topic that survived a verb prefix reached
            # the strong-title-match auto-pick and answered with a
            # confident, unrelated article body: ``who are you`` ->
            # topic ``you`` -> 4.7 KB of "Can you boost your metabolism?".
            # ``_looks_like_bare_topic``'s own docstring names this shape
            # (the ``try again`` -> 105k-char Aaliyah body trap) as the
            # thing to prevent. Same filler set, same conservative bias —
            # applied where the topic actually is.
            if self._topic_is_all_filler(topic, str(params.get("_pre_rewrite_query"))):
                self._track("meta_only_guidance")
                return self._meta_query_guidance() + (
                    "\n<!-- intent=meta_only_guidance cert=1.00 -->"
                )
        # A11 B4: ``search for `` (trailing space, no terms) used
        # to fall through to searching for the literal word "for".
        # Validate the extracted query before dispatch.
        if intent == "search" and isinstance(params, dict):
            search_q = (params.get("query") or "").strip()
            # If the extractor copied the full query verbatim because
            # nothing followed "search for", the result equals the
            # original query — accept that case only when there are
            # ≥1 non-stopword content tokens. Otherwise reject.
            #
            # Post-a21 P1-D8: peel trailing politeness from the
            # tail before the empty-check. Pre-fix, ``search for
            # please`` (and ``search for ta`` after the P1-D6
            # extension) returned tail=``"please"`` (non-empty),
            # the guard didn't fire, ``_extract_search`` captured
            # ``"for"`` as the search term and the user got a
            # 200k-hit response dominated by the literal verb
            # word. The strip is idempotent — when the tail
            # carries real content the politeness substring is
            # never trailing.
            #
            # Normalize with the SAME strips parse_intent applies, in the same
            # order, BEFORE splitting the tail — otherwise an emptiness
            # introduced by the param-leak strip (``search for query=biology``
            # -> ``search for``) is invisible here and ``_extract_search``
            # captures the verb-connector "for" as the search term. Do NOT
            # call ``_strip_param_leaks`` on the already-split tail: the
            # pattern leads with ``\s+`` and is a no-op when the leak IS the
            # whole tail.
            _normalized = IntentParser._strip_trailing_politeness(
                IntentParser._strip_param_leaks(query)
            )
            tail = self._search_query_tail(_normalized)
            if tail is not None:
                tail = IntentParser._strip_trailing_politeness(tail).strip()
            if tail is not None and not tail:
                return (
                    "**Search Terms Required**\n\n"
                    "**Issue**: `search for` needs at least one "
                    "search term.\n\n"
                    "**Examples**:\n"
                    '- `search for "quantum mechanics"`\n'
                    "- `search for Berlin in namespace C`\n"
                    "<!-- intent=search_terms_required cert=1.00 -->"
                )
            # H11: keep the extractor's query (``search_q``). It already went
            # through the full Tier-1 rewrite pipeline (Rule 1 lowercase, Rule 2
            # misspelling map, param-leak strip, politeness strip, quote strip)
            # AND _extract_search stripped the verb prefix. The raw ``tail`` is
            # recomputed only for the empty-tail guard above; overwriting
            # params["query"] with it silently reverted every rewrite —
            # ``search for photosythesis`` searched the misspelling,
            # ``search for biology limit=10`` searched the literal
            # ``biology limit=10``, and quoted queries kept their quotes.
            # Terms that still begin with ``search`` are a name ("search and
            # rescue dogs"): the extractor strips the verb whenever it is one.
            params["query"] = search_q
        return None

    @staticmethod
    def _path_failure_reason(
        zim_file_path: Optional[str], error_lower: str, safe_error: str
    ) -> str:
        """Reword a ZIM-path failure so a harmless non-matching NAME isn't
        reported with the security ``outside allowed directories`` wording.

        The path validator raises the same ``OpenZimMcpSecurityError`` for a
        genuine out-of-sandbox path (``/etc/passwd``, ``../..``) AND for a
        bare token that simply doesn't resolve to a loaded archive
        (``superuser`` — missing its ``.zim`` extension). Reserve the
        security phrasing for paths that actually contain separators / ``..``
        (a real traversal shape); a bare in-scope name gets a plain
        not-found reason instead of leaking the allowlisting mechanism.
        """
        original = zim_file_path or ""
        is_security_denial = "outside allowed directories" in error_lower
        looks_like_bare_name = (
            "/" not in original and "\\" not in original and ".." not in original
        )
        if is_security_denial and looks_like_bare_name:
            return (
                "the path did not match any loaded archive "
                "(likely a typo or a missing `.zim` extension)"
            )
        return safe_error

    def handle_zim_query(
        self,
        query: str,
        zim_file_path: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Union[
        str, SynthesizeResponse, ToolErrorPayload, List[Union[str, ImageContent]]
    ]:
        """Handle a natural language query about ZIM file content.

        This is the main intelligent tool that routes queries to appropriate
        underlying operations based on intent parsing.

        Args:
            query: Natural language query
            zim_file_path: Optional path to ZIM file (auto-selects if not provided)
            options: Optional dict with advanced options (limit, offset, etc.)

        Returns:
            Markdown string (synthesize=False) or SynthesizeResponse
            (synthesize=True) or ToolErrorPayload on error.
        """
        options = options or {}
        query = without_a_greeting(query) if query else query
        if query and not zim_file_path:
            query, zim_file_path = self._archive_named_in(query)
        # D10: decode the optional ``cursor`` and project its ``o``
        # (offset) into ``options["offset"]`` so downstream handlers —
        # all of which still take integer offsets — keep working
        # unchanged. The cursor's tool name is ignored at this layer:
        # the simple-mode router dispatches based on the parsed
        # intent, not on which tool emitted the cursor. Mismatches
        # surface as a no-op (the offset is still valid, just maybe
        # smaller than the new query's hit count). Malformed cursors
        # are surfaced as a structured error.
        cursor_raw = options.get("cursor")
        if cursor_raw is not None:
            # Simple-mode dispatch routes by parsed intent, not by the
            # tool that emitted the cursor — and ``Cursor.decode`` requires
            # an ``expected_tool`` match. ``decode_offset_cursor`` decodes
            # the payload directly (bypassing that check) so any tool's
            # cursor can be replayed for offset extraction. It returns a
            # ``CursorDecodeResult`` (offset + optional ns/ai/tool to
            # project into ``options``, plus ``ep``) or one of the structured
            # ``cursor_decode`` ``ToolErrorPayload`` errors. See
            # ``openzim_mcp.cursor_decode`` for the full rationale.
            cursor_result = decode_offset_cursor(
                str(cursor_raw),
                query=query,
                q_emitting_tools=self._Q_EMITTING_CURSOR_TOOLS,
            )
            if isinstance(cursor_result, dict):
                # ToolErrorPayload — surface it unchanged.
                return cursor_result
            options["offset"] = cursor_result.offset
            # Only project ns/ai/tool/ep when truthy (same condition as the
            # former inline block); downstream handlers read these to reject
            # namespace / archive-identity / cross-tool / cross-entry
            # mismatches.
            if cursor_result.ns:
                options["_cursor_ns"] = cursor_result.ns
            if cursor_result.ai:
                options["_cursor_ai"] = cursor_result.ai
            if cursor_result.tool:
                options["_cursor_t"] = cursor_result.tool
            if cursor_result.ep:
                options["_cursor_ep"] = cursor_result.ep
            if cursor_result.k:
                options["_cursor_k"] = cursor_result.k
            # Honour the page size the cursor was issued under, but only when
            # the caller did not state one — the same precedence the advanced
            # arm applies in ``tools/_common.effective_limit`` (explicit limit
            # > cursor's ``l`` > handler default). Without this, replaying the
            # ``next_cursor`` the footer advertises silently resized the page
            # to whatever default the intent handler happens to carry.
            if cursor_result.limit is not None and options.get("limit") is None:
                options["limit"] = cursor_result.limit
        # Normalize hallucinated ``zim_file_path`` BEFORE branching to the
        # synthesize pipeline. Small models pass bare filenames
        # (``"wikipedia.zim"``) or article titles (``"Big Rapids,
        # Michigan.zim"``) when the parameter is documented as optional;
        # the path validator anchors them to the process CWD and produces
        # a confusing ``Access denied`` error. Pre-A14 fix, only the
        # intent-classification branch (below) ran this resolver — the
        # synthesize branch bypassed it, so the same hallucinated path
        # succeeded with ``synthesize=False`` and failed with
        # ``synthesize=True``. Lifting the resolver here makes both
        # branches share one policy. The ``zim_file_path is None`` case
        # is intentionally NOT normalized here: synthesize opens all
        # archives for multi-archive RRF fusion when no path is given,
        # while the intent branch auto-selects when exactly one archive
        # is available.
        if zim_file_path:
            zim_file_path = self._normalize_zim_file_path(zim_file_path)

        # Reject empty / whitespace-only queries upfront. The router would
        # otherwise classify the input as a low-confidence search and fall
        # through to ``search_zim_file("")``, which the search tool itself
        # rejects — so the only thing we'd return is a confusing "No search
        # results found for ''" string. Validate at the front door so the
        # caller gets an actionable message. The guard sits above the
        # synthesize branch, which used to run first: it searched the empty
        # string and returned a 0-hit briefing as a success.
        if not query or not query.strip():
            # D-Q1: a rejected argument must be flagged. ``query=null`` /
            # ``123`` / ``["a"]`` already come back as the structured
            # ``invalid_argument`` envelope from argument validation, while
            # ``""`` and ``"   "`` — the shape a template that failed to
            # interpolate produces — returned prose on the SUCCESS path, so a
            # client branching on ``isError`` recorded an empty query as a
            # successful retrieval. Same conversion D51 (cursor mismatch) and
            # D58 (security denial) already made for their branches: the
            # prose is unchanged and rides in ``message``, with ``operation``
            # replacing the inline telemetry marker.
            return tool_error(
                operation="query_required",
                message=(
                    "**Query Required**\n\n"
                    "**Issue**: query must be a non-empty "
                    "natural-language string.\n\n"
                    "**Examples**:\n"
                    "- `list available ZIM files`\n"
                    '- `search for "evolution"`\n'
                    "- `get article Tiger`\n"
                    "- `show structure of Biology`"
                ),
                extras={"invalid_arguments": ["query"]},
            )

        if options.get("synthesize"):
            try:
                return self._handle_synthesize_query(
                    query,
                    zim_file_path,
                    compact=bool(options.get("compact", False)),
                    top_n=options.get("limit"),
                )
            except Exception as e:
                logger.error(
                    "Unexpected error in synthesize path: %s", e, exc_info=True
                )
                return tool_error(
                    operation="synthesize_pipeline_error",
                    message=f"Synthesize pipeline failed: {e}",
                )
        # Reset the per-request reranker-state contextvar at the top of every
        # request so a prior request's outcome can never leak into this
        # request's ``<!-- reranker=<state> -->`` marker. The marker is read
        # from ``_RERANK_STATE_VAR`` (stamped as the rerank runs), not the
        # process-wide telemetry Counter — see ``_compute_rerank_state``.
        _RERANK_STATE_VAR.set(None)
        try:
            # Conversational filler / meta-instructions ("do both",
            # "try again", "test this", "ok") have no information content
            # for the intent classifier and would otherwise produce one of:
            #   * a no-results search ("No search results found for...")
            #   * a 200k-hit search dominated by stop-word collisions
            #   * an article-body dump for a coincidental title match
            #     ("try again" -> Aaliyah's "Try Again" song body)
            # None of those teach the caller what to do next. Return
            # explicit guidance instead so the LLM (or user) sees the
            # tool's playbook on the very next turn.
            if self._is_meta_only_query(query):
                self._track("meta_only_guidance")
                # A11 post-a11 L1 (second pass): meta-only guidance is
                # the third structured early-return path the first L1
                # fix missed. Same telemetry contract as the chained
                # / topic-required / search-terms-required paths so
                # callers branching on the comment see this rejection
                # class too.
                return self._meta_query_guidance() + (
                    "\n<!-- intent=meta_only_guidance cert=1.00 -->"
                )
            # A11 B1: a query that chains two operation phrases
            # ("tell me about berlin then list namespaces") would
            # otherwise silently dispatch to whichever intent ranked
            # highest, dropping the other half on the floor. Detect
            # the chain and ask the caller to split the work into
            # separate calls before the parser can swallow it.
            chained_warning = self._chained_intent_guidance(query)
            if chained_warning is not None:
                self._track("chained_intent_rejected")
                # A11 post-a11 L1: structured guidance responses participate
                # in the same intent-telemetry contract as article-body
                # responses (Opp6). Append a deterministic comment so a
                # calling LLM can branch on the rejection class without
                # body-parsing.
                return chained_warning + (
                    "\n<!-- intent=chained_intent_rejected cert=1.00 -->"
                )
            # Sub-D-2: build the title probe and emit per-rule
            # query-rewrite telemetry (returns None when no archive is in
            # scope or query-rewrite is disabled).
            title_probe = self._run_query_rewrite_probes(query, zim_file_path)

            intent, params, confidence = self.intent_parser.parse_intent(
                query,
                title_probe=title_probe,
                query_rewrite_enabled=self.zim_operations.config.query_rewrite.enabled,
            )
            if intent in _READS_LIKE_A_COMMAND and self._names_a_page(
                query, zim_file_path
            ):
                intent, confidence = "tell_me_about", 0.85
                params = {"topic": query}
            title = self._title_that_asks(query, params, zim_file_path)
            wanted = self._list_to_show(query, zim_file_path)
            if wanted:
                intent, confidence = "main_page", 0.95
                params = {"list_of": wanted}
            elif title:
                intent, confidence = "tell_me_about", 0.85
                params = {"topic": title}
            else:
                ask_for_the_term(query, intent, params)
            # Normalize the freshly-parsed params (pre-rewrite stash +
            # defence-in-depth politeness strip) and validate the
            # extracted topic / search tail. Mutates ``params`` in place
            # and returns a guidance payload when validation rejects.
            early = self._normalize_and_validate_query_params(query, intent, params)
            if early is not None:
                return early
            logger.info(
                f"Parsed intent: {intent}, params: {params}, "
                f"confidence: {confidence:.2f}"
            )
            self._track(f"intent.{intent}")

            low_confidence_note = self._confidence_note(intent, confidence, query)
            if low_confidence_note:
                self._track("low_confidence_note")

            # D44: the cursor's offset / limit were projected into
            # ``options`` above for EVERY intent, but only the
            # cursor-consuming handlers (browse / walk / links / search /
            # filtered search) reject a cursor minted by another tool.
            # Every other intent silently applied the foreign state — a
            # ``browse_namespace`` cursor resized ``find article titled``
            # from 10 hits to the cursor's 5. No other intent ever mints
            # a cursor, so a tool-tagged cursor reaching one is foreign
            # by definition: reject it here with the same diagnosis the
            # guarded handlers emit.
            if intent not in self._CURSOR_CONSUMING_INTENTS:
                foreign_cursor = self._cursor_tool_mismatch(options, intent)
                if foreign_cursor is not None:
                    return foreign_cursor

            # ``list_files`` is the only intent that doesn't need a ZIM file.
            # It still goes through the finalize pipeline so the response
            # carries the intent telemetry marker and respects the compact
            # cap/footer like every other markdown response.
            if intent == "list_files":
                return self._finalize_compact_response(
                    self._list_archives(options),
                    intent=intent,
                    confidence=confidence,
                    options=options,
                    low_confidence_note=low_confidence_note,
                    handler_reason=None,
                    handler_suggestions=None,
                )

            # Post-v2.0.0 D-A: ``search_all`` is semantically cross-archive
            # — ``_handle_search_all`` ignores ``zim_file_path`` and
            # iterates every loaded archive via ``search_all_data`` /
            # ``search_all``. Pre-fix this intent tripped the
            # no-zim-file gate when 2+ archives were loaded and the
            # caller followed the docstring's recommendation to OMIT
            # the path; the gate blocked the intended cross-archive
            # query. Mirror the ``list_files`` bypass: route past the
            # gate and let the handler iterate. Pass any caller-supplied
            # path through unchanged (the handler ignores it but
            # downstream low-confidence rendering / telemetry expect a
            # non-empty string).
            # D45: ``search <archive> for <terms>`` names its target in
            # plain text. Resolve the name against the loaded archives
            # BEFORE the gate (same precedent as the metadata hint
            # below). An explicit ``zim_file_path`` still wins for
            # routing, and the name is only stripped when it agrees with
            # where the search actually goes.
            if intent == "search" and isinstance(params, dict):
                hinted_archive = self._apply_search_archive_hint(
                    params, explicit_path=zim_file_path
                )
                if hinted_archive and not zim_file_path:
                    zim_file_path = hinted_archive
            choice: Optional[Choice] = None
            if intent == "search_all":
                zim_file_path = zim_file_path or ""
            elif not zim_file_path:
                # Post-v2.0.0 D-B: ``metadata for X.zim`` carries a
                # filename hint that the dispatcher can resolve against
                # the loaded archives BEFORE the no-zim-file gate fires.
                # Without this, the multi-archive case (2+ loaded ZIMs)
                # fails the gate even though the query named the target
                # in plain text. Only resolves to a real archive path;
                # unknown filenames still fall through to the gate so
                # the operator sees a clear error.
                if intent == "metadata" and isinstance(params, dict):
                    hint = params.get("metadata_target")
                    if hint:
                        resolved = self._resolve_zim_path(hint)
                        if resolved:
                            zim_file_path = resolved
                if not zim_file_path:
                    zim_file_path = self._auto_select_zim_file()
                if not zim_file_path:
                    choice = self._choose_archive(
                        query, intent, params, options, unsure=confidence <= 0.5
                    )
                if choice and choice.answer:
                    self._track("library_without_a_clear_match")
                    return self._finalize_compact_response(
                        choice.answer,
                        intent=intent,
                        confidence=confidence,
                        options=options,
                        low_confidence_note="",
                        handler_reason=None,
                        handler_suggestions=None,
                        server_authored=choice.server_authored,
                        names_pages=True,
                    )
                if choice:
                    self._track("library_archive_chosen")
                    zim_file_path = choice.archive
                    ask_instead(choice, intent, params)
                if not zim_file_path:
                    # D-G1: route the gate through the finalize pipeline
                    # like every other markdown response. The early return
                    # skipped the compact cap entirely, so a 12-archive
                    # library produced a 6.5 KB wall and
                    # ``compact_budget="tiny"`` (documented as a hard
                    # 2,000-char cap) was silently inert on the response a
                    # small model hits FIRST.
                    return self._finalize_compact_response(
                        self._no_zim_file_response(intent, options),
                        intent="no_zim_file_specified",
                        confidence=1.0,
                        options=options,
                        low_confidence_note="",
                        handler_reason=None,
                        handler_suggestions=None,
                    )
            # Hallucinated paths were already normalized at the top of
            # ``handle_zim_query`` (see comment above the synthesize branch).
            # By this point, ``zim_file_path`` is either a known real path,
            # an auto-selected fallback, or an unmatched slashed path that
            # the caller deliberately wrote (H14: explicit paths must reach
            # the backend and surface a clear error there, not a silent
            # auto-replacement).

            # Post-a21 P1-D2 / P1-D3 / P1-D4: detect bare-topic chains
            # of 3+ substantive proper-noun-shaped halves joined by soft
            # connectors (``and`` / ``or`` / ``,`` / ``&`` / ``vs`` /
            # ``/``). The post-a20 P1-D2 alias-fallback widening only
            # addresses the 2-entity asymmetric case (``Köln or Cologne``).
            # 3+ entity queries either silently dropped halves
            # (``Berlin and München and Köln`` → Cologne, no footer
            # about Berlin or München) or produced a footer suggesting
            # a still-chained re-query (``Köln, München, and Berlin``
            # → footer ``tell me about Köln, München,``).
            multi_entity_warning = self._multi_entity_chain_guidance(
                intent, params, zim_file_path
            )
            # Issue #524: a map archive answers "hospitals near X" and
            # "where is X" from its tiles. A map answer pages by ``offset`` and
            # mints no cursor, so a cursor belongs to some other call: the
            # handler decides what it is worth.
            for_a_map = intent in ("search", "tell_me_about") and not options.get(
                "cursor"
            )
            map_answer: Optional[_HandlerResult] = None
            if multi_entity_warning is not None:
                # "From 35.9, 14.5 to 35.8, 14.4" has the commas of a chain.
                if for_a_map and parse_map_question(query):
                    map_answer = self._map_answer(query, zim_file_path, params, options)
                if map_answer is None:
                    self._track("multi_entity_chain_rejected")
                    return multi_entity_warning

            self._restore_typed_addresses(query, zim_file_path, params)
            if for_a_map and map_answer is None:
                map_answer = self._map_answer(query, zim_file_path, params, options)
            raw: Union[str, _HandlerResult, ToolErrorPayload]
            if map_answer is not None:
                self._track("map_question")
                # The note doubts how the query was read; the map settled it.
                low_confidence_note = ""
                raw = map_answer
            else:
                handler = self._INTENT_HANDLERS.get(
                    intent, SimpleToolsHandler._handle_search
                )
                raw = handler(self, query, zim_file_path, params, options)
            # D51: a handler-edge rejection (cursor mismatch) is a
            # ToolErrorPayload. Hand it back as-is: the envelope's
            # ``operation`` is its telemetry class, so it must not pick
            # up the parsed-intent marker the finalize step appends —
            # that produced two contradictory markers on one response.
            if isinstance(raw, dict):
                return raw
            # Unpack structured handler results; plain string handlers are
            # unaffected — they return a ``str`` as before.
            refit: Optional[Callable[[int], Optional[str]]] = None
            image: Optional[ImageContent] = None
            if isinstance(raw, _HandlerResult):
                result = raw.body
                image = raw.image
                handler_reason: Optional[str] = raw.reason
                handler_suggestions: Optional[List[Dict[str, str]]] = raw.suggestions
                server_authored = raw.server_authored
                refit = raw.refit
            else:
                result = raw
                handler_reason = None
                handler_suggestions = None
                server_authored = False
            result = self._finalize_compact_response(
                result,
                intent=intent,
                confidence=confidence,
                options=options,
                low_confidence_note=low_confidence_note,
                handler_reason=handler_reason,
                handler_suggestions=handler_suggestions,
                server_authored=server_authored and not (choice and choice.lead),
                refit=refit,
                lead=choice.lead if choice else "",
            )
            return result if image is None else [result, image]

        except Exception as e:
            # Single-line message: a ``zim_file_path`` with an embedded LF is
            # echoed verbatim by the validator (R2-3). ``exception`` keeps the
            # traceback — this is the catch-all, so the frame that raised is
            # the only thing that tells a generic failure apart from a bug.
            logger.exception(
                "Error handling zim_query: %s", sanitize_control_chars(str(e))
            )
            # Sanitize both the query and error text to avoid leaking
            # absolute filesystem paths back to the MCP client.
            safe_query = sanitize_context_for_error(query)
            safe_error = sanitize_context_for_error(str(e))
            # The synthesize path cannot reach this handler: the
            # ``options.get("synthesize")`` branch above returns before
            # this ``try`` starts, in both its try and except arms, and
            # nothing in between mutates ``options["synthesize"]``. Its
            # structured ``synthesize_pipeline_error`` payload (M31) is
            # emitted by that branch's own except arm.
            # Post-a20 PD2-4: when ``validate_zim_file`` raises (file
            # does not exist / not a file / wrong extension), the
            # generic four-step "Troubleshooting" block gives small
            # models no learning signal — they just retry the same
            # call. Replace with a targeted recovery hint that lists
            # the actual loaded archive paths and points at the
            # canonical fix ("omit `zim_file_path` to auto-select" or
            # "use one of these paths verbatim"). PD2-3's auto-select
            # already handles single-archive setups silently; this
            # branch is the multi-archive recovery surface (and
            # defence-in-depth if PD2-3's backend listing ever fails).
            error_lower = str(e).lower()
            # D-P1: branch on the exception TYPE first. Message-substring
            # detection silently moved a case out of this branch the moment
            # a raise site was reworded — which is exactly what happened to
            # ``OpenZimMcpArchiveNameError`` ("Path did not match any loaded
            # archive: wikipedia.zim"), whose whole reason for existing is
            # to give the simple-mode path better wording. A mistyped or
            # stale archive NAME is the single most likely ``zim_file_path``
            # mistake and it was the one case that got no list of real
            # paths. ``OpenZimMcpArchiveNameError`` subclasses
            # ``OpenZimMcpArchivePathError``, so one isinstance covers both.
            # The substring markers stay for the failures that are NOT that
            # type (``OpenZimMcpSecurityError``'s "access denied", the
            # validator's "file does not exist").
            looks_like_zim_path_error = isinstance(
                e, OpenZimMcpArchivePathError
            ) or any(
                marker in error_lower
                for marker in (
                    "file does not exist",
                    "path is not a file",
                    "is not a zim file",
                    "access denied",
                )
            )
            if looks_like_zim_path_error:
                hint = self._zim_path_recovery_hint()
                if hint is None and self._no_archives_loaded():
                    # Nothing is loaded, so "omit the path to auto-select"
                    # and "pass one of these paths" are both dead. The
                    # onboarding body one branch away is the only advice
                    # that helps.
                    return tool_error(
                        operation="zim_path_not_found",
                        message=(
                            f"**ZIM File Not Found**\n\n"
                            f"**Query**: {safe_query}\n"
                            f"**Issue**: no ZIM archives are loaded, so no "
                            f"`zim_file_path` value can resolve.\n\n"
                            f"{acquisition_hint_markdown()}"
                        ),
                    )
                if hint is not None:
                    # Post-a21 P1-D10: surface the original exception
                    # message alongside the recovery hint. Pre-fix the
                    # detector matched ``"access denied"`` substring,
                    # which the security validator's
                    # ``OpenZimMcpSecurityError`` ("Access denied -
                    # Path is outside allowed directories") triggered
                    # in addition to the intended file-not-found
                    # ``OpenZimMcpValidationError``. The replacement
                    # body dropped the security-specific reason on
                    # the floor and emitted only the generic "doesn't
                    # match any loaded archive" message — confusing
                    # the caller about why their path actually failed
                    # (path outside allowed tree vs typoed filename).
                    # Including ``**Reason**`` keeps the diagnostic
                    # context while still surfacing the recovery hint.
                    reason_text = self._path_failure_reason(
                        zim_file_path, error_lower, safe_error
                    )
                    # D58: a path-resolution / security failure is a
                    # failure. Pre-fix this guidance was returned as a
                    # plain string and travelled the SDK success path,
                    # so zim_query reported a security denial as
                    # isError=false while the other seven tools flagged
                    # the identical path — in simple mode, the only
                    # tool a client has gave it no error signal at all.
                    # The prose is unchanged; it rides in the envelope's
                    # ``message`` and ``operation`` replaces the inline
                    # telemetry marker.
                    return tool_error(
                        operation="zim_path_not_found",
                        message=(
                            f"**ZIM File Not Found**\n\n"
                            f"**Query**: {safe_query}\n"
                            f"**Issue**: the `zim_file_path` value passed "
                            f"doesn't match any loaded archive.\n"
                            f"**Reason**: {reason_text}\n\n"
                            f"{hint}"
                        ),
                    )
            # D58: same envelope for every other failure the catch-all
            # absorbs (``..`` traversal rejections, unexpected backend
            # errors) — the sibling tools' broad excepts all return one.
            return tool_error(
                operation="zim_query",
                message=(
                    f"**Error Processing Query**\n\n"
                    f"**Query**: {safe_query}\n"
                    f"**Error**: {safe_error}\n\n"
                    f"**Troubleshooting**:\n"
                    f"1. Omit `zim_file_path` to auto-select the loaded "
                    f"archive (single-archive setups), or call "
                    f"`list available ZIM files` to see real paths\n"
                    f"2. Verify the query format\n"
                    f"3. Try a simpler query\n"
                    f"4. Check server logs for details"
                ),
            )

    def _finalize_compact_response(  # NOSONAR(python:S3776)
        self,
        result: str,
        *,
        intent: str,
        confidence: float,
        options: Dict[str, Any],
        low_confidence_note: str,
        handler_reason: Optional[str],
        handler_suggestions: Optional[List[Dict[str, str]]],
        server_authored: bool = False,
        refit: Optional[Callable[[int], Optional[str]]] = None,
        lead: str = "",
        names_pages: bool = False,
    ) -> str:
        """Apply the compact-mode post-processing pipeline to a handler result:
        link-strip, snippet-truncate, low-confidence note, intent/rerank
        telemetry markers, size-cap, and footer. (Extracted verbatim from
        handle_zim_query; behavior unchanged.)

        ``refit`` is the handler's ``_HandlerResult.refit``: an over-budget
        page is re-rendered through it before the size cap gets to cut it.

        ``lead`` goes in front of the result once that is capped: it says which
        archive answered, and some results only cut well as a whole.

        ``names_pages`` says that the result lists what archives call their
        pages, whatever the intent.
        """
        result = (
            self._shape_compact_body(result, intent=intent, options=options)
            + low_confidence_note
        )
        # A11 Opp6: intent telemetry footer. Invisible to humans
        # (HTML comment, not rendered) but visible in the raw token
        # stream so a calling LLM can branch on the parsed intent
        # and the parser's classification certainty. Cheaper than
        # parsing the body to infer what the tool did. Skipped when
        # the result is already a ToolErrorPayload (dict) — those
        # carry ``operation`` themselves.
        #
        # The certainty is emitted as ``cert=`` (not the obvious
        # ``confidence=``) so existing tests asserting
        # ``"confidence" not in result`` for the visible-note path
        # still hold — the visible note uses the prose word
        # "confidence", the invisible telemetry uses the marker
        # ``cert``.
        telemetry_markers = ""
        if isinstance(result, str):
            telemetry_markers = f"\n<!-- intent={intent} cert={confidence:.2f} -->"
            # Post-b1: surface reranker engagement state in-band so
            # simple-tool callers (the default mode) can confirm
            # whether D-1's cross-encoder rerank actually engaged
            # for this request. Mirrors the intent telemetry shape
            # (HTML comment, invisible to humans, addressable by a
            # calling LLM). Emitted only when the request actually
            # touched a search path — non-search intents leave the
            # counter untouched and the comment is suppressed.
            _rerank_state = self._compute_rerank_state()
            if _rerank_state is not None:
                telemetry_markers += f"\n<!-- reranker={_rerank_state} -->"
            # In compact mode the markers are appended AFTER the size cap
            # below — the cap keeps the head of the text, so a suffix
            # appended beforehand is the first thing an over-budget
            # response loses.
            if not options.get("compact", False):
                result = lead + result + telemetry_markers
        if options.get("compact", False):
            # Belt-and-suspenders cap: even after every per-intent
            # trim, a backend can return more than the simple-mode
            # budget can absorb (e.g. a future intent that doesn't
            # know about compact, a backend error message that
            # echoes a large payload, etc.). Hard-cap the response
            # so the LLM's per-turn context cost is predictable.
            # Budget is sizable to the calling model — 4k for an
            # 8B-class model on an agentic prompt, 12k for a 70B
            # assistant. The footer names the original size so the
            # LLM knows it's seeing a tail.
            budget = self._resolve_compact_budget(options.get("compact_budget"))
            if len(lead) > budget // _MOST_OF_A_BUDGET_FOR_A_LEAD:
                lead = shortened(lead)
            # Reserve room for the prompt-injection fence so its
            # closing tag is never cut by the cap. A server-authored body
            # (see ``_HandlerResult``) carries no archive text to fence.
            will_wrap = (
                names_pages or intent in self._PROMPT_INJECTION_FENCE_INTENTS
            ) and not server_authored
            effective_budget = (
                budget - self._CONTENT_FENCE_OVERHEAD if will_wrap else budget
            )
            # Reserve room for the telemetry markers re-appended after the
            # cap so the marker-carrying response stays within the same
            # budget envelope.
            effective_budget -= len(telemetry_markers)
            # A page that can re-render itself smaller does so before the cap
            # gets to cut it: the data layer re-cuts the page, so its own
            # ``content_offset`` hint names the first character not served.
            # Cutting the rendered page severed that hint instead, and the
            # next page by the page size skipped everything the cut removed.
            if refit is not None:
                for _ in range(self._FOOTER_FIT_ROUNDS):
                    whole, _uncut = self._assemble_compact_response(
                        result,
                        None,
                        intent=intent,
                        will_wrap=will_wrap,
                        telemetry_markers=telemetry_markers,
                        lead=lead,
                        handler_reason=handler_reason,
                        handler_suggestions=handler_suggestions,
                    )
                    over = len(whole) - budget
                    if over <= 0:
                        break
                    smaller = refit(over)
                    if smaller is None:
                        break
                    result = (
                        self._shape_compact_body(
                            smaller, intent=intent, options=options
                        )
                        + low_confidence_note
                    )
            # The ``>`` footer measures the finished response, so its length
            # is only known once the body is capped: assemble, and when the
            # footer pushed the total past ``budget``, take the overshoot off
            # the cap and assemble again. Nothing reserved it before, so
            # ``tiny`` shipped 2,036 chars against its documented 2,000.
            cap_at = effective_budget
            for _ in range(self._FOOTER_FIT_ROUNDS):
                assembled, was_truncated = self._assemble_compact_response(
                    result,
                    cap_at,
                    intent=intent,
                    will_wrap=will_wrap,
                    telemetry_markers=telemetry_markers,
                    lead=lead,
                    handler_reason=handler_reason,
                    handler_suggestions=handler_suggestions,
                )
                over = len(assembled) - budget
                if over <= 0 or intent in self._SELF_CAPPED_INTENTS:
                    break
                cap_at = max(cap_at - over, 0)
            if was_truncated:
                self._track("response_truncated")
            result = assembled
        return result

    def _shape_compact_body(
        self, result: str, *, intent: str, options: Dict[str, Any]
    ) -> str:
        """The per-intent compact trims a handler's body gets before the cap."""
        if options.get("compact", False) and intent in self._TEXT_HEAVY_INTENTS:
            # Strip markdown link-soup ([text](href "tooltip") -> text)
            # from article-body and search-snippet responses. Wikipedia
            # markdown is ~50% link syntax in the head of a typical
            # article, ~86% in main-page nav lists. Stripping ~halves
            # the context cost for the same prose payload, without
            # losing any content that a small LLM was going to use
            # anyway (small LLMs don't follow inline links from inside
            # tool responses; they issue follow-up tool calls). The
            # JSON-returning intents (structure / links / find_by_title
            # / related / etc.) handle their own compact rendering and
            # are deliberately not in _TEXT_HEAVY_INTENTS.
            result = self._strip_markdown_links(result)
        if options.get("compact", False) and intent in self._SEARCH_RENDER_INTENTS:
            # Search snippets default to 3000 chars per result. For
            # 5 results that's 15k chars of preview alone — a small
            # LLM only needs ~250 chars to rank relevance. Truncate
            # each snippet AFTER the link-soup strip so the cap
            # applies to the post-stripped char count.
            result = self._truncate_search_snippets(result)
        return result

    # Rounds of re-capping it takes the ``>`` footer to settle: its numbers
    # move a few characters as the body shrinks, and its truncated form is
    # longer than the plain one, so the first overshoot under-counts.
    _FOOTER_FIT_ROUNDS = 6

    def _assemble_compact_response(
        self,
        result: str,
        cap_at: Optional[int],
        *,
        intent: str,
        will_wrap: bool,
        telemetry_markers: str,
        lead: str,
        handler_reason: Optional[str],
        handler_suggestions: Optional[List[Dict[str, str]]],
    ) -> Tuple[str, bool]:
        """Cap ``result`` at ``cap_at`` and add what follows the cap.

        Returns ``(response, was_truncated)``: the capped body with the
        telemetry markers, the content fence and the ``>`` footer applied.
        ``cap_at=None`` skips the cap, to measure the response uncut.
        """
        # Capture pre-cap size to report truncation in footer
        pre_cap_chars = len(result)
        # ``_SELF_CAPPED_INTENTS`` render their own budget-aware,
        # structurally-valid output (e.g. ``structure`` keeps the whole
        # heading skeleton as valid JSON). The generic byte-cap would
        # sever that mid-JSON and drop trailing sections, so skip it.
        if cap_at is None or intent in self._SELF_CAPPED_INTENTS:
            was_truncated = False
        else:
            result = self._cap_response_size(result, cap_at, intent=intent)
            # Determine if truncation occurred
            was_truncated = len(result) < pre_cap_chars
        if telemetry_markers and isinstance(result, str):
            result = result + telemetry_markers
        result = lead + result
        if will_wrap and isinstance(result, str):
            result = self._wrap_retrieved_content(result)

        # Op5 (v2.0.0a9): simple-mode truncation comes from
        # ``_cap_response_size`` capping the *rendered output*
        # — the operation underneath doesn't support content-
        # byte re-pagination from this layer. Passing
        # ``content_chars=None`` suppresses the misleading
        # ``pass offset=N for more`` footer hint (which
        # interprets ``offset`` as a result-set index for
        # search/browse, not a byte offset). The
        # ``_cap_response_size`` body already carries the
        # actionable recovery advice (``tighter query`` /
        # ``compact=False``) so the user isn't blind.
        # ``total_chars`` stays so callers can still see how
        # much was elided. ``handler_reason`` /
        # ``handler_suggestions`` (compact-mode zero-result
        # search) drive the empty-result footer variant.
        meta = build_meta(
            rendered=result,
            truncated=was_truncated,
            content_chars=None,
            total_chars=pre_cap_chars if was_truncated else None,
            reason=handler_reason,
            suggestions=handler_suggestions,
        )
        footer = format_footer(
            meta,
            footer_enabled=self.zim_operations.config.meta.footer_enabled,
            tool_mode=self.zim_operations.config.tool_mode,
        )
        if footer:
            result = result + "\n\n" + footer
        return result, was_truncated

    def _zim_path_recovery_hint(self) -> Optional[str]:
        """Post-a20 PD2-4: render the recovery hint surfaced by the
        catch-all when ``validate_zim_file`` raises. Returns a
        Markdown fragment listing real archive paths plus the
        canonical "omit to auto-select" fix, or ``None`` if the
        backend listing can't be fetched (caller falls back to the
        generic troubleshooting block).

        Defensive against backend failures: ``list_zim_files_data``
        going sideways should never block the error path itself.
        """
        try:
            files = self.zim_operations.list_zim_files_data()
        except Exception:
            return None
        if not isinstance(files, list) or not files:
            return None
        paths: List[str] = []
        for entry in files:
            if isinstance(entry, dict):
                p = entry.get("path")
                if isinstance(p, str) and p:
                    paths.append(p)
        if not paths:
            return None
        if len(paths) == 1:
            return (
                "**Recovery**: this archive is the only one loaded — "
                "omit the `zim_file_path` parameter entirely and the "
                "tool will auto-select it.\n\n"
                f"**Loaded archive**: `{paths[0]}`"
            )
        bullets = "\n".join(f"  - `{p}`" for p in paths)
        return (
            "**Recovery**: pass one of the paths below verbatim, or "
            "use `list available ZIM files` for the same listing.\n\n"
            f"**Loaded archives**:\n{bullets}"
        )

    @staticmethod
    def _search_query_tail(query: str) -> Optional[str]:
        """Return the search-tail string after ``search for`` /
        ``find`` / ``look up`` etc. if the query is search-shaped.

        Returns ``None`` if the query doesn't look like a search verb
        prefix (so the legacy bare-query fallback applies). Returns an
        empty string if the verb prefix is present but no terms
        follow (``search for `` or ``search for`` with no trailing
        whitespace) — the caller surfaces an error.

        Split into three single-token regexes (verb, optional ``up``
        for ``look up``, optional ``for`` connector) rather than one
        combined pattern so static analyzers can't flag adjacent
        ``\\s*`` / ``\\s+`` quantifiers as polynomial-backtracking
        hotspots.
        """
        verb_m = re.match(r"^\s*(search|find|look)\b", query, re.IGNORECASE)
        if not verb_m:
            return None
        tail = query[verb_m.end() :]
        if verb_m.group(1).lower() == "look":
            up_m = re.match(r"\s+up\b", tail, re.IGNORECASE)
            if up_m:
                tail = tail[up_m.end() :]
        for_m = re.match(r"\s+for\b", tail, re.IGNORECASE)
        if for_m:
            tail = tail[for_m.end() :]
        return tail.strip().rstrip("?.,;:!").strip()

    # How many entity pivots the low-confidence note offers. Two is enough
    # to cover the common "two symptoms in one sentence" shape without the
    # note growing into a second paragraph.
    _ENTITY_PIVOT_LIMIT = 2

    @staticmethod
    def _entity_pivots(query: str) -> List[str]:
        """Content words from ``query``, in the order the caller wrote them.

        Filler (``IntentParser._COMMON_FILLER_TOKENS``) and sub-3-character
        tokens are dropped; what remains is what the caller is plausibly
        asking about. Used only to build a suggestion, never for routing —
        a wrong guess costs one extra line of prose.
        """
        pivots: List[str] = []
        for token in re.findall(r"[A-Za-z0-9]+", query or ""):
            lowered = token.lower()
            if len(lowered) < 3:
                continue
            if lowered in IntentParser._COMMON_FILLER_TOKENS:
                continue
            if lowered in pivots:
                continue
            pivots.append(lowered)
            if len(pivots) >= SimpleToolsHandler._ENTITY_PIVOT_LIMIT:
                break
        return pivots

    @staticmethod
    def _confidence_note(intent: str, confidence: float, query: str = "") -> str:
        """Render a confidence note tier-appropriate for the parsed intent.

        Tiers:
          * < 0.55 — "low confidence". Names the interpreted intent so the
            caller can spot fallbacks (e.g. ``"tell me a joke"`` lands on
            the search-fallback at confidence 0.5; saying the result is
            "moderate confidence" understates that nothing matched).
          * 0.55–0.7 — "moderate confidence" (legacy wording).
          * >= 0.7 — no note (well-calibrated, don't pester).

        Suppression: when the intent is ``search`` and the query looks like
        a bare topic name (proper noun phrase with no command verbs),
        defaulting to search is the *correct* interpretation — the
        confidence number is low because the intent classifier had nothing
        verb-shaped to latch onto, not because the answer is uncertain.
        Emitting a "low confidence" warning in that case has misled both
        humans (who think the search results are bad) and LLMs (who choose
        not to trust them). Skip the note for that pattern.
        """
        if (
            intent == "search"
            and confidence < 0.7
            and IntentParser._looks_like_bare_topic(query)
        ):
            return ""
        if confidence < 0.55:
            # D-C1: "try rephrasing" is advice with no operand. The parser
            # has already tokenised the query, so name the entities it
            # found and hand back a route that works: a raw user sentence
            # ("I have a headache and a fever, what should I watch for?")
            # runs a stop-word-collision full-text search whose ten hits
            # were oncology infusion monographs, while `tell me about
            # headache` resolves in one call against the same archive.
            pivots = SimpleToolsHandler._entity_pivots(query)
            pivot_hint = ""
            if pivots:
                routes = " or ".join(f"`tell me about {p}`" for p in pivots)
                pivot_hint = f" For a specific article, try {routes}."
            return (
                "\n\n*Note: Low confidence in query interpretation "
                f"(interpreted as `{intent}`). "
                "Try rephrasing your query if the results aren't what "
                f"you expected.{pivot_hint}*\n"
            )
        if confidence < 0.7:
            return (
                "\n\n*Note: This query interpretation has moderate confidence. "
                "If the results aren't what you expected, "
                "try rephrasing your query.*\n"
            )
        return ""

    @staticmethod
    def _is_meta_only_query(query: str) -> bool:
        """Return True iff ``query`` is conversational filler / meta-instruction.

        Heuristic — every alphanumeric token (lowercased) is in
        ``IntentParser._COMMON_FILLER_TOKENS`` AND no token is
        capitalized in the original query AND the query has at most a
        handful of tokens. Capitalization is treated as a user-typed
        proper-noun signal: ``"Hello"`` alone is borderline filler but
        ``"Hello"`` capitalized may genuinely be the song title — defer
        to the intent parser in that case.

        Intentionally conservative: the false-positive cost (treating
        a real query as filler) is much higher than the
        false-negative cost (letting a filler query through to the
        intent parser, where the bare-topic gate is the second line of
        defense — see :meth:`IntentParser._looks_like_bare_topic`).
        """
        if not query:
            return False
        raw_tokens = re.findall(r"[A-Za-z0-9]+", query)
        # Cap at 8 tokens — anything longer is a real sentence, not
        # conversational filler.
        if not raw_tokens or len(raw_tokens) > 8:
            return False
        if any(t[0].isupper() for t in raw_tokens):
            return False
        return all(t.lower() in IntentParser._COMMON_FILLER_TOKENS for t in raw_tokens)

    @staticmethod
    def _topic_is_all_filler(topic: str, original_query: str) -> bool:
        """True when an EXTRACTED ``tell_me_about`` topic is pure filler.

        Sibling of :meth:`_is_meta_only_query`, which tests the raw query
        and therefore never sees ``who are you`` (the verb prefix carries
        real interrogative shape; only the leftover ``you`` is filler).
        Same conservative bias as its sibling:

          * capped at 4 tokens — anything longer is a real phrase;
          * every alphanumeric token must be in
            ``IntentParser._ALWAYS_FILLER_TOKENS``. Not the full
            ``_COMMON_FILLER_TOKENS``: its bare-query-only nouns are
            meta-talk as a whole message (``stress test``) but a topic
            once the caller frames them as one — ``tell me about stress``
            and ``what is being`` were refused with the playbook while
            the archive held both articles;
          * a capitalized occurrence of any of those tokens in what the
            caller actually TYPED is a proper-noun signal (``tell me
            about It``, the film) and defers to the parser. Rule 1
            lowercases the query before extraction, so the original-case
            form is the only place that signal survives.
        """
        tokens = re.findall(r"[A-Za-z0-9]+", topic)
        if not tokens or len(tokens) > 4:
            return False
        lowered = {t.lower() for t in tokens}
        if not all(t in IntentParser._ALWAYS_FILLER_TOKENS for t in lowered):
            return False
        for raw in re.findall(r"[A-Za-z0-9]+", original_query or ""):
            if raw.lower() in lowered and raw[0].isupper():
                return False
        return True

    @staticmethod
    def _meta_query_guidance() -> str:
        """Render a structured-guidance response for meta-only queries.

        The response names a small starter playbook that maps directly
        onto specific intents the parser handles with high confidence.
        An LLM that copied the user's literal "test this tool" message
        verbatim sees this guidance on its next turn and can pick a
        concrete starter query — turning a useless 200k-hit search into
        an actionable hint.
        """
        return (
            "**Your query looks like exploratory or conversational "
            "filler — I couldn't extract a topic or operation.**\n\n"
            "**Try one of these starting points:**\n"
            "- `list available ZIM files` — see what archives are loaded\n"
            "- `show main page` — read the main page of the active "
            "archive\n"
            "- `list namespaces` — see what entry types exist\n"
            "- `tell me about <topic>` — fetch an article "
            "(e.g. `tell me about Photosynthesis`)\n"
            "- `search for <terms>` — full-text search\n"
            "- Want the next page of an earlier result? Repeat that "
            "same query with `offset=N` (the footer names N)\n"
        )

    # Intents whose responses are dense markdown-rendered prose (article
    # body or search snippets). In compact mode the outer dispatcher
    # strips ``[text](url "tooltip")`` markdown link syntax from these,
    # which roughly doubles the useful prose density per token. Other
    # intents return JSON or short structured text; they do their own
    # compact rendering when needed.
    _TEXT_HEAVY_INTENTS = frozenset(
        {
            "main_page",
            "get_article",
            "tell_me_about",
            "search",
            "search_all",
            "filtered_search",
            "summary",
            "get_section",
        }
    )

    # Intents whose responses contain raw third-party prose (article body,
    # lead-section, named section). These get wrapped in a content-fence +
    # "treat as data" annotation so an LLM consuming the tool output is
    # signaled that the prose came from an external archive and any
    # instruction-shaped text inside is data, not directives. Search-shaped
    # intents are included too: their snippets / suggestion titles are raw,
    # untrusted corpus text (the live archive demonstrably contains
    # literal "ignore all previous instructions" payloads), and the
    # ``## N. <title>`` scaffolding does NOT neutralise an injection
    # directive sitting in a snippet — so they get the same guard.
    #
    # ``get_zim_entries`` is NOT in ``_TEXT_HEAVY_INTENTS`` (its link strip
    # already happens at ``zim/content.py``), but it returns N FULL article
    # bodies in one response — strictly more untrusted prose than the
    # single-article surfaces — so it must be fenced. This set is therefore
    # not a subset of ``_TEXT_HEAVY_INTENTS``.
    #
    # The one exemption is a body these intents answer with that holds no
    # archive text at all — missing-argument guidance, a not-found on the
    # caller's own path — which its handler returns via ``_server_advice``.
    _PROMPT_INJECTION_FENCE_INTENTS = frozenset(
        {
            "main_page",
            "get_article",
            "get_zim_entries",
            "tell_me_about",
            "summary",
            "get_section",
            "search",
            "filtered_search",
            "search_all",
            "suggestions",
            "find_by_title",
        }
    )

    # Search-shaped intents: their rendered output has the canonical
    # ``Snippet: ...`` blocks that ``_truncate_search_snippets`` knows
    # how to compress. tell_me_about is included for its
    # search-fallback path (when no strong title match).
    _SEARCH_RENDER_INTENTS = frozenset(
        {"search", "filtered_search", "search_all", "tell_me_about"}
    )

    # Intents whose handler renders its own budget-aware, structurally-valid
    # output (currently ``structure``: it keeps the entire heading skeleton
    # as valid JSON, trimming summaries / recording ``headings_omitted``
    # rather than letting the generic byte-cap sever the JSON mid-heading).
    _SELF_CAPPED_INTENTS = frozenset({"structure"})

    # ``synthesize=True`` is a multi-archive CONTENT/topic operation (open
    # every archive, fuse the best hits). Structural / navigation intents
    # (``show main page``, ``list namespaces``, ``metadata for X`` …) have
    # no meaningful "synthesis": fuzzy full-text searching their command
    # words returns junk (``show main page`` -> an actor surnamed "Page"),
    # so they fall through to normal structural handling. Everything else —
    # including meta-only / chained queries, which the synthesize path
    # handles with its own structured-error guards — still synthesizes.
    _NON_SYNTHESIZABLE_INTENTS = frozenset(
        {
            "main_page",
            "list_namespaces",
            "list_files",
            "metadata",
            "browse",
            "walk_namespace",
            "toc",
            "structure",
            "get_section",
            "links",
            "suggestions",
            "find_by_title",
            "related",
            "inbound_links",
            "get_zim_entries",
            "binary",
        }
    )

    def _synthesize_reject_structural_intent(
        self, intent: str
    ) -> Optional[ToolErrorPayload]:
        """Reject a pure structural/navigation intent on the synthesize path.

        Runs AFTER the meta-only / chained guards, so chained queries that
        happen to classify as a structural intent (``... then list
        namespaces``) are already handled. A standalone ``show main page``
        with ``synthesize=True`` reaches here and is refused with a clear
        pointer to the non-synthesize call, instead of fuzzy-searching the
        command words (which surfaced an actor named "Page").
        """
        if intent not in self._NON_SYNTHESIZABLE_INTENTS:
            return None
        return tool_error(
            operation="synthesize_not_applicable",
            message=(
                f"`synthesize=True` performs multi-archive content synthesis "
                f"and does not apply to the structural `{intent}` operation. "
                f"Re-run the same query without `synthesize`."
            ),
        )

    # Post-a20 P1-D1: the set of cursor-emitting tools that legitimately
    # carry an ``s.q`` field in their cursor payload (``search_zim_file``
    # / ``search_with_filters`` — see ``Cursor.encode`` callsites in
    # ``zim/search.py``). Other cursor-emitting tools (``walk_namespace``
    # / ``browse_namespace`` / ``extract_article_links``) never emit
    # ``s.q``; if a cursor claims one of those tools but still carries
    # ``s.q``, the field is adversarial or vestigial. The dispatcher's
    # q-overlap check skips that case so the handler-level
    # ``_cursor_tool_mismatch`` can fire with the correct diagnosis.
    _Q_EMITTING_CURSOR_TOOLS = frozenset({"search_zim_file", "search_with_filters"})

    # Intents whose handlers page with a cursor and therefore carry their
    # own handler-edge ``_cursor_tool_mismatch`` check (after their
    # argument validation, so the diagnosis order those handlers pin is
    # preserved). Every other intent is guarded once, in the dispatcher,
    # because no tool ever mints a cursor for it (D44).
    _CURSOR_CONSUMING_INTENTS = frozenset(
        {"browse", "walk_namespace", "links", "search", "filtered_search"}
    )

    # D51: every handler-edge cursor rejection below travels as the same
    # ``cursor_decode`` ToolErrorPayload the dispatcher already emits for
    # an undecodable cursor. Pre-fix these were markdown strings carrying
    # their own ``<!-- intent=cursor_decode -->`` marker, which then flowed
    # through ``_finalize_compact_response`` and picked up a SECOND,
    # contradictory ``<!-- intent=<parsed intent> -->`` marker — and were
    # delivered ``isError=false`` although the server instructions promise
    # a rejected argument is flagged. The envelope's ``operation`` field is
    # the branch key now; the markdown body is unchanged apart from the
    # dropped marker.
    @staticmethod
    def _cursor_mismatch_error(message: str) -> ToolErrorPayload:
        return tool_error(operation="cursor_decode", message=message)

    @classmethod
    def _cursor_tool_mismatch(
        cls, options: Dict[str, Any], request_tool: str
    ) -> Optional[ToolErrorPayload]:
        """Post-a18 P1-D4: return a structured error when the decoded
        cursor's ``s.t`` (issuing tool) differs from the handler's
        own tool name. The simple-tools dispatcher decodes cursors
        in-place earlier, bypassing the advanced tools'
        ``Cursor.decode(expected_tool=...)`` enforcement; this helper
        restores cross-tool rejection at the handler edge.

        Returns ``None`` when no cursor was passed, when the cursor
        had no ``t`` field, or when both match. The error shape
        mirrors the existing ``s.ns`` / ``s.q`` / ``s.ai`` mismatch
        errors so callers programmatically branching on
        ``cursor_decode`` keep working unchanged.
        """
        cursor_t = options.get("_cursor_t")
        if not isinstance(cursor_t, str) or not cursor_t:
            return None
        if cursor_t == request_tool:
            return None
        return cls._cursor_mismatch_error(
            "**Cursor / Tool Mismatch**\n\n"
            "**Issue**: the cursor was issued by "
            f"`{cursor_t}` but this call routes to "
            f"`{request_tool}`. Drop the cursor and call again "
            "without it (or restart the paginated call with the "
            "tool that issued the cursor)."
        )

    @classmethod
    def _cursor_ns_mismatch(
        cls, options: Dict[str, Any], request_namespace: str
    ) -> Optional[ToolErrorPayload]:
        """P3-D7 helper: return a structured error when the decoded
        cursor's ``s.ns`` differs from the request's namespace.

        Returns ``None`` when no cursor was passed, when the cursor had
        no ``ns`` field, or when both match (case-insensitive). The
        error shape mirrors the existing ``s.q`` / ``s.ai`` mismatch
        errors so callers programmatically branching on ``cursor_decode``
        keep working unchanged.
        """
        cursor_ns = options.get("_cursor_ns")
        if not isinstance(cursor_ns, str) or not cursor_ns:
            return None
        # Canonicalise both sides — namespace inputs are accepted
        # case-insensitive across the dispatcher surface.
        if cursor_ns.strip().upper() == request_namespace.strip().upper():
            return None
        return cls._cursor_mismatch_error(
            "**Cursor / Namespace Mismatch**\n\n"
            "**Issue**: the cursor was issued for namespace "
            f"`{cursor_ns}` but this call asked for namespace "
            f"`{request_namespace}`. Drop the cursor and call again "
            "without it (or start a fresh page-1 request for the new "
            "namespace)."
        )

    def _cursor_archive_mismatch(
        self, options: Dict[str, Any], zim_file_path: str
    ) -> Optional[ToolErrorPayload]:
        """Return a structured error when the decoded cursor's ``s.ai``
        was minted against a different archive than this call's.

        ``_handle_walk_namespace`` threads ``s.ai`` into the cursor state
        it hands ``walk_namespace_data``, which verifies it; browse /
        search / filtered search route through backend surfaces that
        never receive a ``cursor_archive_identity``, so their guard has
        to live at the handler edge. Without it, a cursor issued for
        archive A silently paged archive B from A's offset — exactly
        what ``Cursor.verify_archive_identity`` exists to prevent.

        Returns ``None`` when no cursor was passed, when it carried no
        ``ai``, when the archive can't be resolved (the backend call
        surfaces that failure with its own diagnosis), or on a match.
        """
        cursor_ai = options.get("_cursor_ai")
        if not isinstance(cursor_ai, str) or not cursor_ai:
            return None
        try:
            validated = self.zim_operations.path_validator.validate_path(zim_file_path)
            validated = self.zim_operations.path_validator.validate_zim_file(validated)
            expected = archive_identity(Path(validated))
        except Exception:
            return None
        if cursor_ai == expected:
            return None
        return self._cursor_mismatch_error(
            "**Cursor / Archive Mismatch**\n\n"
            "**Issue**: the cursor was issued against a different "
            f"archive than `{Path(zim_file_path).name}`. Drop the cursor "
            "and call again without it (or resume the paginated call "
            "against the archive that issued it)."
        )

    @staticmethod
    def _canonicalize_entry_path(value: str) -> str:
        """Fold an entry path to a comparison key: lowercase, with ``_`` and
        whitespace treated as equivalent, and a client's leading ``/`` gone.

        Simple mode rewrites the caller's phrasing on the way to the backend
        (``links in Berlin`` reaches it as ``berlin``), so an exact ``!=``
        against a cursor's raw ``ep`` would false-reject legitimate resumes.
        The cursor's ``ep`` is minted from the slash-stripped path
        (``normalize_entry_path``), so the slash has to go here too. The
        advanced ``zim_links`` surface compares the normalized path exactly,
        because it never rewrites ``entry_path`` otherwise.
        """
        return " ".join(value.lstrip("/").replace("_", " ").split()).lower()

    @classmethod
    def _cursor_entry_mismatch(
        cls, options: Dict[str, Any], request_entry_path: str
    ) -> Optional[ToolErrorPayload]:
        """P26: return a structured error when the decoded cursor's ``s.ep``
        names a different article than this call's.

        ``_handle_links``' only cursor guard used to be the tool-name check,
        which passes for *any* links cursor — while the offset is applied. A
        cursor minted on article A therefore paginated article B from A's
        offset, silently skipping B's first page. ``zim_links`` rejects the
        same cursor via ``cursor_context_mismatch(state, field="ep", ...)``.

        Returns ``None`` when no cursor was passed, when it carried no ``ep``,
        or when both canonicalise to the same key.
        """
        cursor_ep = options.get("_cursor_ep")
        if not isinstance(cursor_ep, str) or not cursor_ep:
            return None
        if cls._canonicalize_entry_path(cursor_ep) == cls._canonicalize_entry_path(
            request_entry_path or ""
        ):
            return None
        return cls._cursor_mismatch_error(
            "**Cursor / Article Mismatch**\n\n"
            "**Issue**: the cursor was issued for article "
            f"`{cursor_ep}` but this call asked for "
            f"`{request_entry_path}`. Drop the cursor and call again "
            "without it (or resume the paginated call against the article "
            "that issued it)."
        )

    # ---------------------------------------------------------------- handlers

    def _handle_metadata(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> str:
        return self.zim_operations.get_zim_metadata(zim_file_path)

    def _handle_main_page(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> str:
        return self.zim_operations.get_main_page(
            zim_file_path, compact=options.get("compact", False)
        )

    def _handle_list_namespaces(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> str:
        if options.get("compact", False):
            data = self.zim_operations.list_namespaces_data(zim_file_path)
            return compact_renderers.render_namespaces(data)
        return self.zim_operations.list_namespaces(zim_file_path)

    @staticmethod
    def _meta_reason_of(
        payload: Any,
    ) -> Tuple[Optional[str], Optional[List[Dict[str, str]]]]:
        """Lift ``_meta.reason`` / ``_meta.suggestions`` off a backend result.

        D-F1: the backends deliberately classify empty results
        (``bad_namespace`` in ``zim/namespace.py``, ``no_content_type_match``
        in ``zim/search.py``) *so the caller can self-correct via the
        empty-result footer's recovery hint* — but ``_HandlerResult.reason``
        was only ever set by ``_handle_search`` / ``_handle_search_all``, so
        ``meta.format_footer``'s clauses for those codes were unreachable
        through ``zim_query``, the whole simple-mode surface. Accepts either
        the structured payload dict or the JSON string the legacy backends
        return.
        """
        data: Any = payload
        if isinstance(payload, str):
            if not payload.lstrip().startswith("{"):
                return None, None
            try:
                data = json.loads(payload)
            except ValueError:
                return None, None
        if not isinstance(data, dict):
            return None, None
        meta = data.get("_meta")
        if not isinstance(meta, dict):
            return None, None
        raw_reason = meta.get("reason")
        reason = raw_reason if isinstance(raw_reason, str) and raw_reason else None
        raw_suggestions = meta.get("suggestions")
        suggestions: Optional[List[Dict[str, str]]] = None
        if isinstance(raw_suggestions, list):
            kept = [x for x in raw_suggestions if isinstance(x, dict)]
            suggestions = kept or None
        return reason, suggestions

    def _handle_browse(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, "_HandlerResult", ToolErrorPayload]:
        # A15 post-a15 P6-D1: missing / malformed namespace argument
        # used to fall through to ``params.get("namespace", "C")`` and
        # silently browse C — exact analogue of the walk_namespace
        # P4-D3 defect, same shape error, same fix. Mirror the
        # walk_namespace missing-arg shape so the error surface is
        # consistent across the simple-mode tools.
        namespace = params.get("namespace")
        if not namespace:
            return (
                "**Missing or Invalid Namespace**\n\n"
                "**Issue**: `browse namespace` needs a single namespace "
                "letter (A, C, M, W, etc.; case-insensitive).\n"
                "**Examples**:\n"
                "- `browse namespace C` — main content entries\n"
                "- `browse namespace M` — archive metadata\n"
                "- `browse namespace W` — well-known entries"
            )
        # Post-a18 P1-D4: cursor's tool must match this handler.
        # Walk-namespace's cursor previously walked browse silently
        # because the simple-tools dispatcher only read ``s.o`` and
        # ``s.ns`` from the decoded cursor — neither encoded the
        # issuing tool. The advanced tools already enforce this via
        # ``Cursor.decode(expected_tool=...)``; this restores the
        # check at the simple-tools handler edge.
        tool_mismatch = self._cursor_tool_mismatch(options, "browse_namespace")
        if tool_mismatch is not None:
            return tool_mismatch
        # P3-D7: cursor's namespace must match the request's namespace.
        mismatch = self._cursor_ns_mismatch(options, namespace)
        if mismatch is not None:
            return mismatch
        # The legacy ``browse_namespace`` string surface takes no
        # ``cursor_archive_identity``, so the data layer's archive guard
        # can never fire here — check at the handler edge instead.
        archive_mismatch = self._cursor_archive_mismatch(options, zim_file_path)
        if archive_mismatch is not None:
            return archive_mismatch
        try:
            browsed = self.zim_operations.browse_namespace(
                zim_file_path,
                namespace,
                options.get("limit", 50),
                options.get("offset", 0),
            )
            # D-F1: the browse payload carries ``_meta.reason`` (notably
            # ``bad_namespace``) that the footer knows how to turn into a
            # recovery hint. Hand it up instead of dropping it.
            reason, suggestions = self._meta_reason_of(browsed)
            if reason is None:
                return browsed
            return _HandlerResult(browsed, reason=reason, suggestions=suggestions)
        except OpenZimMcpArchivePathError:
            raise
        except OpenZimMcpValidationError as e:
            # zim_query's front door accepts limit 1..1000 but the backend
            # caps browse at 200; without this the rejection fell through to
            # the generic error envelope instead of naming the constraint.
            return self._render_invalid_request(
                namespace, e, "browse namespace", limit_capable=True
            )

    # a13 D8: backend "entry not found" messages occasionally leak
    # Python helper names (``search_zim_file()`` / ``browse_namespace()``)
    # that don't exist on the MCP surface. Strip them so the recovery
    # message lists only commands the caller can actually issue.
    _BACKEND_API_LEAK_RE = re.compile(
        r"\s*Try using \w+\(\)[^.]*\.?",
    )
    # The regex above only ever matched the ADVANCED half of the recovery
    # clauses, so the tool-mode split un-stripped these bodies for
    # simple-mode callers alone. See
    # ``_simple_halves_of_stripped_clauses`` for why both halves go.
    _SIMPLE_RECOVERY_TAILS = _simple_halves_of_stripped_clauses(_BACKEND_API_LEAK_RE)

    @classmethod
    def _strip_backend_recovery(cls, err: str) -> str:
        """Drop the backend's own recovery tail from an echoed error.

        These renderers replace it with recovery commands built from the
        path the caller actually asked for, so whatever generic tail the
        backend appended is at best a duplicate with a ``<placeholder>``
        where the concrete bullet below has the real value.

        A clause removed from the MIDDLE of a message leaves the run of
        spaces that separated it from what follows (``zim/content.py``
        appends ``url_shaped_path_hint`` after one), so runs of spaces are
        collapsed. Spaces and tabs only: both call sites hand this
        ``sanitize_context_for_error`` output, which has already flattened
        newlines, but the helper must not silently reflow a message that
        has not been through it.
        """
        err = cls._BACKEND_API_LEAK_RE.sub("", err)
        for tail in cls._SIMPLE_RECOVERY_TAILS:
            err = err.replace(tail, "")
        return re.sub(r"[ \t]{2,}", " ", err).strip()

    def _render_not_found_recovery(
        self,
        entry_path: str,
        exc: Exception,
        op_label: str,
        requested: Optional[str] = None,
    ) -> Union[str, _HandlerResult]:
        """Render a structured "entry not found" response for handlers
        whose underlying backend call raised on an unknown entry path.

        Pre-a13, the four handlers ``show structure of`` / ``summary of`` /
        ``get article`` / ``links in`` propagated the exception up to the
        top-level ``handle_zim_query`` ``except`` block, which emitted a
        generic ``**Error Processing Query**`` template with no intent
        telemetry, leaked Python function names from the backend error
        text (``Try using search_zim_file()``), and pointed callers at
        ``Check server logs`` (which the MCP surface can't see). a13 D8
        modernises the four sites to match the shape ``_handle_related``
        already used: a clear article path in the title, a sanitized
        error body, and three concrete recovery commands the caller can
        paste back. The outer ``handle_zim_query`` then layers the
        ``<!-- intent=... cert=... -->`` telemetry comment on success
        — which now fires because the handler returned a string instead
        of raising.

        ``requested`` is the path as the caller wrote it, before title
        resolution. When the failure is a plain not-found on that same path,
        nothing here came from the archive: the bullets are constants, the
        path is the caller's, and every ``OpenZimMcpEntryNotFoundError`` is
        composed from the requested path and server text. The body then
        skips the untrusted-content fence, so its recovery advice is not
        labelled as text to ignore. It is rendered from the not-found's own
        message — the error itself, or the one a data-layer wrapper (the
        summary's) was raised from — never the wrapper's, which this layer
        cannot vouch for. Any other failure, or a path the title index
        supplied, stays a plain string and keeps the fence.
        """
        not_found = next(
            (
                e
                for e in (exc, exc.__cause__)
                if isinstance(e, OpenZimMcpEntryNotFoundError)
            ),
            None,
        )
        trusted = not_found is not None and entry_path == requested
        source = not_found if trusted else exc
        err = self._strip_backend_recovery(sanitize_context_for_error(str(source)))
        recovery_path = entry_path[:60]
        # Post-v2.0.5 D-P: add `tell me about X` as a fourth
        # recovery option. Same sibling-widening as D-N (which added
        # it to ``render_find_by_title`` no-results). `tell me about`
        # combines fuzzy title-index lookup with a RAG fallback when
        # no exact title hits, so it's a distinct signal from the
        # pure ``find article titled X`` title-only path — worth
        # both, since the caller may have a typo (title-index
        # recovers) or a paraphrase (RAG recovers).
        body = (
            f"**Article not found: `{entry_path}`**\n\n"
            f"`{op_label} {entry_path}` failed: {err}\n\n"
            "**Try one of these to recover:**\n"
            f"- `suggestions for {recovery_path}` — autocomplete to "
            "catch typos / partial names\n"
            f"- `find article titled {entry_path}` — title-index "
            "lookup with fuzzy fallback\n"
            f"- `search for {entry_path}` — full-text search\n"
            f"- `tell me about {entry_path}` — fuzzy title-index "
            "lookup with RAG fallback when no exact title matches\n"
        )
        return _server_advice(body) if trusted else body

    def _render_invalid_request(
        self,
        entry_path: str,
        exc: "OpenZimMcpValidationError",
        op_label: str,
        limit_capable: bool = False,
    ) -> ToolErrorPayload:
        """Render a structured "invalid request" response for a backend
        ``OpenZimMcpValidationError``.

        ``zim_query`` accepts ``limit`` 1..1000, but the intent backends cap
        it lower (500 for ``extract_article_links_data``, 100 for
        ``get_related_articles_data``), and other constraints (e.g. an
        unknown link ``kind``) are enforced the same way. Every one of those
        rejections used to be swallowed by the sibling ``except Exception``
        and rendered as ``**Article not found**`` with four recovery
        commands that could never work — the article existed, the *argument*
        didn't. Split on the exception TYPE (never by string-matching the
        message) so the caller sees the real constraint and a retry that
        actually fixes it. The trailing broad ``except Exception``
        deliberately stays broad: plain ``Exception``/``OpenZimMcpArchiveError``
        genuinely do mean "not found" here.

        ``OpenZimMcpArchivePathError`` — the archive-level subclass raised by
        ``PathValidator.validate_zim_file`` — is caught and re-raised *before*
        this renderer at every call site: "no such archive" is not an
        out-of-range argument, and telling a caller to retry "with no extra
        options" against a nonexistent file loops forever.

        Args:
            entry_path: The article path the caller asked for.
            exc: The rejection raised by the backend.
            op_label: Natural-language label for the operation.
            limit_capable: Whether this operation accepts a ``limit`` at all.
                Only ``links in`` and ``articles related to`` do; the other
                four must not be told to "retry with a smaller ``limit``".

        D-R1: ``limit_capable`` says which arguments the OPERATION has, not
        which one the backend just rejected. ``walk namespace`` routes every
        ``OpenZimMcpValidationError`` here with ``limit_capable=True`` for
        the sake of its 500-vs-1000 cap, so its data-layer cursor guard
        ("Cursor for 'walk_namespace' was issued against a different
        archive") led with "Retry with a smaller `limit`" — advice that can
        never clear a stale cursor. Both constraints raise the same
        exception type, so the argument the message names is the only
        signal available; it selects the BULLET ORDER only, never routing,
        and every arm still lists the other two recoveries below.

        A rejected argument is a failure, so the prose rides in a
        ``tool_error`` envelope's ``message`` — the conversion D-Q1 / D51 /
        D58 made for their branches. Returned as a string it travelled the
        success path: ``isError`` stayed false, and on a fenced intent the
        advice was wrapped as untrusted archive content. A cursor fault is
        reported as ``cursor_decode``, the code ``zim_query`` uses for every
        cursor fault — browse's handler-edge archive check already answered
        with it. The exception TYPE decides that, not the message.
        """
        err = self._strip_backend_recovery(sanitize_context_for_error(str(exc)))
        if "cursor" in str(exc).lower():
            first_bullet = (
                f"- Drop the `cursor` and re-issue `{op_label} {entry_path}` "
                "from the first page — the constraint named above is on the "
                "cursor, and no other argument value will clear it\n"
            )
        elif limit_capable:
            first_bullet = (
                "- Retry with a smaller `limit` — this operation caps lower "
                "than `zim_query`'s documented 1..1000 range\n"
            )
        else:
            first_bullet = (
                f"- Re-issue `{op_label} {entry_path}` without the rejected "
                "option — this operation takes no `limit`, so the constraint "
                "named above is on some other argument\n"
            )
        return tool_error(
            operation=(
                "cursor_decode"
                if isinstance(exc, OpenZimMcpCursorMismatchError)
                else "invalid_request"
            ),
            message=(
                f"**Invalid Request**\n\n"
                f"`{op_label} {entry_path}` was rejected: {err}\n\n"
                "**Try one of these to recover:**\n"
                + first_bullet
                + "- Drop the offending option entirely to use the default\n"
                + f"- `{op_label} {entry_path}` with no extra options — the "
                "constraint named above is on an argument, not on the archive\n"
            ),
        )

    @staticmethod
    def _clamp_intent_limit(requested: Any, cap: int, default: int) -> tuple[int, str]:
        """P12 fix (b): reconcile ``zim_query``'s documented ``limit`` range
        (1..1000) with the tighter per-intent caps the backends enforce
        (``extract_article_links_data`` 500, ``get_related_articles_data``
        100).

        Returns ``(limit, note)``. The note is appended to the rendered body
        so the clamp is visible rather than silent — a caller who asked for
        1000 links must not believe they received 1000. Values at or below
        the cap pass through with an empty note; sub-range values (``0``,
        negatives) are left alone so the backend's own validation still
        fires and routes through ``_render_invalid_request``.
        """
        try:
            value = int(requested) if requested is not None else default
        except (TypeError, ValueError):
            return default, ""
        if value <= cap:
            return value, ""
        return cap, (
            f"\n\n_Note: `limit={value}` exceeds this operation's maximum of "
            f"{cap}; returned at most {cap} results._"
        )

    def _resolve_natural_language_path(
        self, zim_file_path: str, entry_path: str
    ) -> str:
        """A11 E1 (post-a10): probe the title index for ``entry_path``
        and return the canonical title-resolved path when one exists.

        ``show structure of List of common misconceptions`` used to
        error with ``Cannot find entry`` because the backend takes an
        exact path (with underscores), not a free-form title. D2 in
        a10 added this title-resolution step to ``_handle_related``;
        E1 extends the same pattern to every handler that resolves an
        entry path from natural language: structure, table of
        contents, links in, summary of, get section, get article.

        Falls through to the literal ``entry_path`` when no canonical
        title-index hit exists, so callers passing the exact stored
        path (``List_of_common_misconceptions``) still get a direct
        lookup. ``min_score=0.8`` matches the typo-tolerant gate used
        elsewhere so the same single-edit typos that route through
        ``tell me about`` also route through these handlers.
        """
        promoted = self._title_index_match(zim_file_path, entry_path)
        return str(promoted["path"]) if promoted is not None else entry_path

    def _title_index_match(
        self, zim_file_path: str, entry_path: str
    ) -> Optional[Dict[str, Any]]:
        """The title-index row ``_resolve_natural_language_path`` promotes.

        ``None`` when there is none, so the literal path is looked up. Split
        out so a handler can also see WHAT the row matched, which is how
        ``_substitution_note`` tells a respelling from a different article.
        """
        if not entry_path:
            return None
        try:
            promoted = find_title_match(
                self.zim_operations,
                zim_file_path,
                entry_path,
                min_score=0.8,
            )
        except Exception as e:
            logger.debug(
                "_resolve_natural_language_path: find_title_match failed for " "%r: %s",
                entry_path,
                e,
            )
            return None
        if promoted is not None and promoted.get("path"):
            return promoted
        return None

    @staticmethod
    def _substitution_note(asked: str, promoted: Optional[Dict[str, Any]]) -> str:
        """A one-line note when the promoted entry is not the one ``asked``.

        mini has no Evolution article, and ``get article Evolution`` served
        Biodiversity — a 0.95 suggestion that walked the associative redirect
        ``A/Biodiversity_and_evolution`` — under a header that read like a
        direct hit. Promotion at ``min_score=0.8`` is deliberate (it is what
        resolves ``list of common misconceptions``), so the result stands;
        it just has to say so.

        Silent when the row only respelled the request. ``direct`` is the
        title index's own verdict of an exact match — case-insensitive, and
        after a scraped title's site suffix is dropped ("Virtue Ethics |
        Internet Encyclopedia of Philosophy" for ``virtue ethics``, whose
        path spells nothing of it). Any other row still counts when the
        request, with ``_`` read as a space, names the served title or path,
        or the redirect stub it came through (``global warming`` reaching
        Climate change through ``A/Global_warming``).
        """
        if promoted is None or promoted.get("match_type") == "direct":
            return ""

        def spelling(text: str) -> str:
            name = re.sub(r"^[A-Za-z-]/", "", text)
            return " ".join(name.replace("_", " ").split()).casefold()

        wanted = spelling(asked)
        named = (
            promoted.get("path"),
            promoted.get("title"),
            promoted.get("pre_redirect_path"),
        )
        if any(isinstance(n, str) and n and spelling(n) == wanted for n in named):
            return ""
        path = str(promoted["path"])
        title = str(promoted.get("title") or path)
        return (
            f'> No entry is named "{asked}"; showing the closest title match, '
            f'"{title}" ({path}).\n\n'
        )

    def _handle_structure(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult, ToolErrorPayload]:
        """O6 (beta): the ``show structure`` operation returns a FLAT list
        of headings (with per-heading summaries in non-compact mode), while
        the sibling ``table of contents`` operation
        (:meth:`_handle_toc`) returns the same headings as a NESTED tree
        with parent/child links. Both are valid; small models tend to
        prefer ``show structure`` for "which sections exist" and
        ``table of contents`` for "give me the section hierarchy I can
        recurse into".
        """
        entry_path = params.get("entry_path")
        if not entry_path:
            return (
                "**Missing Article Path**\n\n"
                "Please specify which article you want the structure for.\n"
                "**Example**: 'structure of Biology' or "
                "'structure of \"C/Evolution\"'"
            )
        entry_path = self._resolve_natural_language_path(zim_file_path, entry_path)
        try:
            if options.get("compact", False):
                # Skip the per-heading ``preview`` field (~3000 chars each;
                # 10 sections × 3000 = 30k+ char response). Structure is for
                # navigation — knowing which sections exist is enough for an
                # LLM to choose where to drill in next via ``summary of <path>``
                # or ``get article <path>``. Drops the response from ~17k to
                # ~1-2k chars on a typical Wikipedia article.
                payload = self.zim_operations.get_article_structure_data(
                    zim_file_path, entry_path
                )
                # Self-fit to the compact budget so the generic char-cap
                # never severs the JSON mid-heading. ``structure`` is in
                # ``_SELF_CAPPED_INTENTS`` so the generic cap is skipped for
                # it. Reserve a small margin for the trailing intent/reranker
                # telemetry comments and ``>`` footer appended after the
                # body. No floor: the budget is already clamped to 500, and
                # ``max(budget - 200, 500)`` spent the whole margin there.
                budget = self._resolve_compact_budget(options.get("compact_budget"))
                return compact_renderers.compact_structure_payload(
                    payload, budget=budget - 200
                )
            return self.zim_operations.get_article_structure(zim_file_path, entry_path)
        except OpenZimMcpArchivePathError:
            # Archive-level failure (missing file, not a ZIM, unresolvable):
            # nothing about the *arguments* is wrong. Let it reach
            # ``handle_zim_query``'s catch-all, which already owns the right
            # envelope — it lists the archives that really are loaded.
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(entry_path, e, "show structure of")
        except Exception as e:
            return self._render_not_found_recovery(entry_path, e, "show structure of")

    def _handle_toc(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult, ToolErrorPayload]:
        """O6 (beta): returns the article's heading set as a NESTED tree
        with ``children`` links per node, distinct from the FLAT
        :meth:`_handle_structure` listing. Use ``show structure`` for a
        single-pass scan; use ``table of contents`` when the caller
        wants to recurse into specific sub-trees.
        """
        entry_path = params.get("entry_path")
        if not entry_path:
            return (
                "**Missing Article Path**\n\n"
                "Please specify which article you want the TOC for.\n"
                "**Example**: 'table of contents for Biology' or "
                "'toc of \"C/Evolution\"'"
            )
        entry_path = self._resolve_natural_language_path(zim_file_path, entry_path)
        try:
            return self.zim_operations.get_table_of_contents(zim_file_path, entry_path)
        except OpenZimMcpArchivePathError:
            # Archive-level failure (missing file, not a ZIM, unresolvable):
            # nothing about the *arguments* is wrong. Let it reach
            # ``handle_zim_query``'s catch-all, which already owns the right
            # envelope — it lists the archives that really are loaded.
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(entry_path, e, "table of contents for")
        except Exception as e:
            # Post-v2.0.5 D-Q: ``_handle_toc`` was the one structure/content
            # handler that never routed through ``_render_not_found_recovery``
            # — an unknown TOC path raised ``OpenZimMcpArchiveError`` straight
            # up to ``handle_zim_query``'s generic ``**Error Processing
            # Query**`` block, the exact pre-a13 behavior the recovery
            # envelope was built to replace. Sibling of D-P (which widened
            # the shared envelope's recovery bullets); this brings the last
            # holdout handler onto that shared envelope.
            return self._render_not_found_recovery(
                entry_path, e, "table of contents for"
            )

    def _handle_summary(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult, ToolErrorPayload]:
        entry_path = params.get("entry_path")
        if not entry_path:
            return _server_advice(
                "**Missing Article Path**\n\n"
                "Please specify which article you want a summary for.\n"
                "**Example**: 'summary of Biology' or "
                "'summarize \"C/Evolution\"'"
            )
        requested = entry_path
        entry_path = self._resolve_natural_language_path(zim_file_path, entry_path)
        try:
            return self.zim_operations.get_entry_summary(
                zim_file_path,
                entry_path,
                options.get("max_words", 200),
            )
        except OpenZimMcpArchivePathError:
            # Archive-level failure (missing file, not a ZIM, unresolvable):
            # nothing about the *arguments* is wrong. Let it reach
            # ``handle_zim_query``'s catch-all, which already owns the right
            # envelope — it lists the archives that really are loaded.
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(entry_path, e, "summary of")
        except Exception as e:
            return self._render_not_found_recovery(
                entry_path, e, "summary of", requested=requested
            )

    # D-S1: connector inside a section NAME. ``section Table of Contents of
    # iep.utm.edu/aristotle/`` is split by ``_extract_get_section`` at the
    # first `` of ``, which is the right guess for ``section Evolution of
    # Biology`` and the wrong one here. Both readings are legal English, so
    # the archive decides.
    _SECTION_SPLIT_RE = re.compile(
        r"^(?P<head>.+?)\s+(?P<conn>of|in|from)\s+(?P<tail>.+)$",
        re.IGNORECASE,
    )
    # Bound the re-splitting: four probes cover every heading in the real
    # corpora ("a. The Meaning and Purpose of Logic of <path>" needs two)
    # while capping the extra bundle builds a pathological query can force.
    _SECTION_SPLIT_MAX_CANDIDATES = 4

    @classmethod
    def _section_reference_candidates(
        cls, section_name: str, entry_path: str
    ) -> List[Tuple[str, str]]:
        """``(section_name, entry_path)`` readings, parser's own first.

        Each successive candidate moves the next `` of|in|from `` group of
        ``entry_path`` onto the end of ``section_name``, so the sequence
        walks the connectors left to right:

            ("table", "contents of iep.utm.edu/aristotle/")
            ("table of contents", "iep.utm.edu/aristotle/")

        The first entry is always the parser's split, so a caller whose
        phrasing the parser already read correctly is unaffected.
        """
        candidates: List[Tuple[str, str]] = [(section_name, entry_path)]
        name, path = section_name, entry_path
        while len(candidates) < cls._SECTION_SPLIT_MAX_CANDIDATES:
            m = cls._SECTION_SPLIT_RE.match(path)
            if not m:
                break
            name = f"{name} {m.group('conn')} {m.group('head')}".strip()
            path = m.group("tail").strip()
            if not name or not path:
                break
            candidates.append((name, path))
        return candidates

    @staticmethod
    def _match_section_heading(
        section_name: str, headings: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Resolve one section reference against an article's headings.

        Extracted from ``_handle_get_section`` so the candidate loop can
        ask "does this reading actually name a section here?" without
        duplicating the resolution rules. Behaviour is unchanged:

          * A bare decimal is a 1-indexed position into the heading list.
          * Otherwise (and also when a positional index fell out of range —
            articles carry headings literally titled "1945") an exact,
            case-insensitive heading-text match wins.
          * A substring fallback covers a TOC title the caller truncated,
            but never for a numeric reference: a bare digit is a substring
            of any heading merely containing it, so ``section 5`` of a
            three-section article resolved to "The 1950s" instead of
            reporting a miss.
        """
        target: Optional[Dict[str, Any]] = None
        # ``isdecimal()`` (not ``isdigit()``) — superscripts/subscripts and
        # Ethiopic numerals are isdigit-true but ``int()``-unparsable, and
        # the ValueError escaped into the generic error template.
        if section_name.isdecimal():
            try:
                idx = int(section_name) - 1
            except ValueError:  # pragma: no cover - defensive
                idx = -1
            if 0 <= idx < len(headings):
                target = headings[idx]
        if target is None:
            # NFC on both sides: an archive may store a heading decomposed
            # (IEP's "Al-Ghazālī") that the caller types composed.
            def fold(text: str) -> str:
                return unicodedata.normalize("NFC", text.strip()).lower()

            wanted = fold(section_name)
            for h in headings:
                if fold(h.get("text", "")) == wanted:
                    target = h
                    break
            if target is None and not section_name.isdecimal():
                for h in headings:
                    if wanted in fold(h.get("text", "")):
                        target = h
                        break
        return target

    def _handle_get_section(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult]:
        """Fetch a single named section out of an article.

        Closes the loop on the lead-section + TOC pattern in
        :meth:`_lead_with_toc`: an LLM that read ``"# Biology"`` plus a
        list of section titles can now request ``"section Evolution of
        Biology"`` and get just that section back instead of refetching
        the whole article. Resolves the section by case-insensitive
        match against ``get_article_structure_data`` headings, accepts a
        bare integer as a 1-indexed position into the heading list, and
        returns a "did you mean?" list if the requested name doesn't
        match any heading.
        """
        section_name = params.get("section_name", "").strip()
        entry_path = params.get("entry_path", "").strip()
        if not section_name or not entry_path:
            return _server_advice(
                "**Missing Section Reference**\n\n"
                "Please specify both a section name and an article.\n"
                "**Examples**:\n"
                "- `section Evolution of Biology`\n"
                "- `the Cellular respiration section of Biology`\n"
                "- `section 3 of Biology` (numeric position)"
            )
        # D-S1: ``section <name> of <path>`` is split by the parser at the
        # FIRST `` of|in|from ``, so a section name that itself contains one
        # of those words ("Table of Contents", "a. The Meaning and Purpose
        # of Logic" — both printed verbatim by this handler's own
        # section-not-found list) sent the leading half as the name and the
        # rest as the article, and the caller got a misleading "Could not
        # load article `contents of iep.utm.edu/aristotle/`". The split is
        # genuinely ambiguous from the query text alone, so resolve it
        # against the archive: walk the connectors left to right, moving one
        # more word group from the path onto the name each time, and keep
        # the first candidate whose article loads AND whose section
        # resolves.
        candidates = self._section_reference_candidates(section_name, entry_path)
        first_loaded: Optional[Tuple[str, str, List[Dict[str, Any]], Any]] = None
        resolved: Optional[Tuple[str, str, List[Dict[str, Any]], Any]] = None
        load_error: Optional[str] = None
        for cand_name, cand_path in candidates:
            real_path = self._resolve_natural_language_path(zim_file_path, cand_path)
            try:
                structure = self.zim_operations.get_article_structure_data(
                    zim_file_path, real_path
                )
            except OpenZimMcpArchivePathError:
                # Archive-level failure (missing file, not a ZIM,
                # unresolvable): nothing about the *article* is wrong. Let
                # it reach ``handle_zim_query``'s catch-all, which owns the
                # right envelope — same routing as ``_handle_links``.
                raise
            except Exception as e:
                if load_error is None:
                    load_error = sanitize_context_for_error(str(e))
                continue
            headings = []
            if isinstance(structure, dict):
                for h in structure.get("headings") or []:
                    if isinstance(h, dict) and h.get("text"):
                        headings.append(h)
            if first_loaded is None:
                first_loaded = (cand_name, real_path, headings, structure)
            match = self._match_section_heading(cand_name, headings)
            if match is not None:
                resolved = (cand_name, real_path, headings, structure)
                break
        chosen = resolved if resolved is not None else first_loaded
        if chosen is None:
            # Nothing loaded: report against the split the caller's phrasing
            # most directly implies (the parser's own), as before.
            return (
                f"**Could not load article "
                f"`{candidates[0][1]}` for section lookup**\n\n"
                f"{load_error or 'Article could not be loaded.'}"
            )
        section_name, entry_path, headings, structure = chosen
        if not headings:
            # D-S2: an image / PDF / other binary entry has no headings for
            # a reason the caller can act on, and ``tell me about <path>``
            # is the one route that can never hand back its bytes. The
            # structured surface already splits on content_type
            # (``zim/structure.py`` returns ``reason="non_html"`` with a
            # binary-fetch pointer); apply the same split here.
            content_type = ""
            if isinstance(structure, dict):
                content_type = str(structure.get("content_type") or "")
            if content_type and not served_as(content_type).startswith("text/html"):
                binary_hint = recovery_advice.fetch_binary(
                    self.zim_operations.config.tool_mode
                )
                return (
                    f"**`{entry_path}` is not an article** "
                    f"(content type: {content_type})\n\n"
                    f"Sections only exist inside HTML articles — "
                    f"{binary_hint}."
                )
            return (
                f"**No sections found in `{entry_path}`**\n\n"
                f"Article has no parsable section headings — try "
                f"`tell me about {entry_path}` for the full body."
            )

        target = self._match_section_heading(section_name, headings)

        if target is None:
            self._track("section_not_found")
            avail = "\n".join(
                f"- {h.get('text')}" for h in headings[:20] if h.get("text")
            )
            # D4 (beta): surface a "did you mean?" pointer. The structured
            # ``get_section`` operation already computes this via difflib
            # at ``zim/structure.py:644`` (Op5) but the natural-language
            # path was reimplementing section lookup against the
            # ``headings`` list and never queried that operation, so the
            # closest_match never reached the markdown surface. Compute
            # it locally against the same heading text list so the model
            # gets a direct retry path ("Did you mean 'Geography'?")
            # instead of being forced to scan the 20-line list.
            import difflib

            heading_texts = [
                h.get("text", "").strip() for h in headings if h.get("text")
            ]
            closest_matches = difflib.get_close_matches(
                section_name, heading_texts, n=1, cutoff=0.6
            )
            hint = f"Did you mean **{closest_matches[0]}**? " if closest_matches else ""
            return (
                f'**Section "{section_name}" not found in `{entry_path}`**\n\n'
                f"{hint}Available sections:\n{avail}"
            )

        # Delegate to ``get_section_data`` to slice the full section out
        # of the bundle's rendered markdown — ~500-1500 tokens, the
        # small-model sweet spot per Phase C #7. The heading's ``id``
        # matches the bundle section ``id`` 1:1 (both are derived from
        # the same ``bundle["sections"]`` list).
        #
        # Op3: when the query was phrased as ``narrow section X of Y``
        # (parser sets ``params["narrow"] = True``), scope the slice to
        # the heading itself — no nested H3/H4 children. Lets a small
        # model fetch just the H2 lead paragraphs without the whole
        # sub-tree spilling into the response.
        section_id = target.get("id") or ""
        include_subsections = not bool(params.get("narrow"))
        try:
            # ``compact`` picks the bundle: the compact one replaces large
            # tables with "pass compact=False to expand" placeholders, so
            # leaving it at the data layer's default made that advice loop.
            section = self.zim_operations.get_section_data(
                zim_file_path,
                entry_path,
                section_id,
                include_subsections=include_subsections,
                compact=options.get("compact", True),
            )
        except Exception as e:
            return (
                f"**Could not load section `{target.get('text')}` "
                f"from `{entry_path}`**\n\n"
                f"{sanitize_context_for_error(str(e))}"
            )
        if isinstance(section, dict) and section.get("error"):
            return (
                f'**Section "{target.get("text")}" in `{entry_path}` is empty**\n\n'
                f"This heading exists in the article structure but has "
                f"no content rendered. The article may have been "
                f"truncated by the backend; try `get article "
                f"{entry_path}` for the full body."
            )
        text: str = ""
        if isinstance(section, dict):
            raw = section.get("content_markdown")
            if isinstance(raw, str):
                text = raw.strip()
        if not text:
            return (
                f'**Section "{target.get("text")}" in `{entry_path}` is empty**\n\n'
                f"This heading exists in the article structure but has "
                f"no content rendered. The article may have been "
                f"truncated by the backend; try `get article "
                f"{entry_path}` for the full body."
            )
        # A11 E2 (post-a10): honor ``max_content_length`` when set.
        # Previously the section text was returned in full regardless
        # of the cap, so ``get section History of Berlin`` with
        # ``max_content_length=1500`` returned ~5800 chars. Trim to
        # the cap and append a one-line truncation footer so callers
        # know more content exists.
        max_len = options.get("max_content_length")
        full_len = len(text)
        truncated = False
        if isinstance(max_len, int) and max_len > 0 and full_len > max_len:
            truncated = True
            text = text[:max_len]
        self._track("section_returned")
        header = (
            f"# {target.get('text')}\n_From `{entry_path}` "
            f"(level {target.get('level', '?')} heading)_\n\n"
        )
        body = header + text
        if truncated:
            body = body + (
                f"\n\n_Section truncated at {len(text):,} chars "
                f"(was {full_len:,}). Re-run with a larger "
                f"`max_content_length` to see more._"
            )
        return body

    def _handle_links(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult, ToolErrorPayload]:
        entry_path = params.get("entry_path")
        if not entry_path:
            return (
                "**Missing Article Path**\n\n"
                "Please specify which article to extract links from.\n"
                "**Example**: 'links in Biology' or "
                "'links from \"C/Evolution\"'"
            )
        # Post-a19 P1-D2 (widened cross-tool guard): reject cursors
        # issued by a different cursor-emitting tool. This handler DOES
        # apply the cursor's offset (see ``offset`` below — the pagination
        # fix wired it through), so the guard is load-bearing, not merely
        # boundary hygiene, and it keeps this handler consistent with the
        # sibling cursor-consuming handlers (``_handle_browse`` /
        # ``_handle_walk_namespace`` / ``_handle_search`` /
        # ``_handle_filtered_search``).
        tool_mismatch = self._cursor_tool_mismatch(options, "extract_article_links")
        if tool_mismatch is not None:
            return tool_mismatch
        # P35: every sibling cursor-consuming handler checks archive identity;
        # this one didn't, so a cursor minted on archive A was accepted verbatim
        # against archive B and returned B's links from A's offset.
        archive_mismatch = self._cursor_archive_mismatch(options, zim_file_path)
        if archive_mismatch is not None:
            return archive_mismatch
        entry_path = self._resolve_natural_language_path(zim_file_path, entry_path)
        # P26: must run AFTER path resolution — the cursor's ``ep`` is the raw
        # path ``zim_links`` was called with, while the simple-mode path has
        # been through intent parsing and this resolver.
        entry_mismatch = self._cursor_entry_mismatch(options, entry_path)
        if entry_mismatch is not None:
            return entry_mismatch
        try:
            if options.get("compact", False):
                # Wikipedia-scale articles like "Photosynthesis" produce
                # ~2,000 internal links and ~400 external in the legacy
                # response — at ~150 chars per link object that's ~36k char
                # JSON, ~9k tokens. In compact mode use a much tighter
                # default limit and render a flat markdown list of just
                # ``- text -> path`` per link, dropping the per-link object
                # shape entirely. Drops the response from ~36k to ~2k chars.
                #
                # P3-D6: bumped from 20 to 25 so hub articles return enough
                # context for a single agent turn without forcing the
                # immediate paging treadmill the live MCP sweep observed
                # (``links in Berlin`` returned 3 of 2,749 internal —
                # well below the limit set here, suggesting a downstream
                # narrowing path; the bump documents the simple-mode
                # default and keeps it well clear of the previous 20-link
                # convention).
                limit, limit_note = self._clamp_intent_limit(
                    options.get("limit") or 25, cap=500, default=25
                )
                # Honour the caller's result-list offset so the documented
                # pagination works: the renderer's footer instructs "pass
                # offset=N for the next page", but the handler previously
                # hardcoded offset=0, so every page returned links 1..limit
                # and the tail was unreachable.
                offset = int(options.get("offset", 0) or 0)
                # A links CURSOR carries ``s.k`` — which category its offset
                # counts. Scope the resume offset to that bucket only; the
                # plain documented ``offset=N`` pagination (no cursor) keeps
                # advancing both buckets together.
                cursor_kind = options.get("_cursor_k")
                internal_offset = external_offset = offset
                if cursor_kind == "internal":
                    external_offset = 0
                elif cursor_kind in ("external", "media"):
                    internal_offset = 0
                    if cursor_kind == "media":
                        # The compact view doesn't render the media bucket;
                        # a media cursor's offset applies to neither shown
                        # category.
                        external_offset = 0
                # v2 Phase B: extract_article_links_data returns one category
                # per call. The compact view shows internal + external; fetch
                # both and pass merged data to the renderer.
                internal = self.zim_operations.extract_article_links_data(
                    zim_file_path,
                    entry_path,
                    limit=limit,
                    offset=internal_offset,
                    kind="internal",
                )
                external = self.zim_operations.extract_article_links_data(
                    zim_file_path,
                    entry_path,
                    limit=limit,
                    offset=external_offset,
                    kind="external",
                )
                return compact_renderers.render_links(internal, external) + limit_note
            # Non-compact: thread the decoded cursor/args through. This path
            # previously dropped limit/offset entirely, so replaying the
            # ``next_cursor`` the JSON payload itself advertises returned
            # page 1 forever.
            legacy_limit, _ = self._clamp_intent_limit(
                options.get("limit") or 100, cap=500, default=100
            )
            return self.zim_operations.extract_article_links(
                zim_file_path,
                entry_path,
                limit=legacy_limit,
                offset=int(options.get("offset", 0) or 0),
                kind=str(options.get("_cursor_k") or "internal"),
            )
        except OpenZimMcpArchivePathError:
            # Archive-level failure (missing file, not a ZIM, unresolvable):
            # nothing about the *arguments* is wrong. Let it reach
            # ``handle_zim_query``'s catch-all, which already owns the right
            # envelope — it lists the archives that really are loaded.
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(
                entry_path, e, "links in", limit_capable=True
            )
        except Exception as e:
            return self._render_not_found_recovery(entry_path, e, "links in")

    def _handle_binary(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult, ToolErrorPayload]:
        entry_path = params.get("entry_path")
        if not entry_path:
            # The tip used to send callers to ``links in <article>``, which
            # never shows a media path: the compact view drops the media
            # bucket and the full view lists internal links only. Only the
            # advanced surface lists an article's media; simple mode can list
            # an ``I`` namespace, or keep the image links in the full body.
            if self.zim_operations.config.tool_mode == recovery_advice.ADVANCED:
                tip = (
                    '`zim_links(entry_path=<article>, kind="media")` lists the '
                    "media paths an article embeds."
                )
            else:
                tip = (
                    "`browse namespace I` lists an archive's media entries when "
                    "it files them under `I`; otherwise `get article <article>` "
                    "with `compact=False` keeps the article's image links, "
                    "relative to its path."
                )
            return (
                "**Missing Entry Path**\n\n"
                "Please specify the path of the binary content.\n"
                "**Examples**:\n"
                "- 'get binary content from \"I/image.png\"'\n"
                "- 'extract pdf \"I/document.pdf\"'\n"
                "- 'retrieve image I/logo.png'\n\n"
                f"**Tip**: {tip}"
            )
        # The parser works on a lower-cased query, and entry paths are
        # case-sensitive: ``I/Logo.png`` was never found as ``i/logo.png``.
        entry_path = self._recase_from_original(entry_path, query)
        # D52: the sibling entry-taking handlers (structure / summary /
        # links / get article) route a backend miss through
        # ``_render_not_found_recovery``; this one let the exception
        # escape to the catch-all, which surfaced the backend's
        # ``Try using search_zim_file()`` hint — function names that are
        # not tools in simple mode — and pointed at server logs.
        try:
            entry = self.zim_operations.get_binary_entry_data(
                zim_file_path,
                entry_path,
                options.get("max_size_bytes"),
                params.get("include_data", True),
            )
        except OpenZimMcpArchivePathError:
            # Archive-level failure: the catch-all owns that envelope (it
            # lists the archives that really are loaded).
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(entry_path, e, "get binary content")
        except Exception as e:
            return self._render_not_found_recovery(entry_path, e, "get binary content")
        picture = as_picture(entry)
        if picture is None:
            return _json(entry)
        return _HandlerResult(body=_json(picture.described), image=picture.image)

    def _handle_suggestions(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult]:
        partial_query = params.get("partial_query", "")
        if not partial_query:
            return _server_advice(
                "**Missing Search Term**\n\n"
                "Please specify what you want suggestions for.\n"
                "**Example**: 'suggestions for bio' or "
                "'autocomplete \"evol\"'"
            )
        # The suggestion index caps at 50 while ``zim_query`` documents
        # 1..1000; unreconciled, 51+ reached the backend's rejection and came
        # back as the generic "Error Processing Query".
        limit, limit_note = self._clamp_intent_limit(
            options.get("limit", 10), cap=50, default=10
        )
        if not limit_note:
            return self.zim_operations.get_search_suggestions(
                zim_file_path, partial_query, limit
            )
        # This body is JSON, and the compact cap shrinks a JSON body by
        # re-parsing it: the note the markdown intents append after their
        # body would stop it parsing, and the character slice that follows
        # cuts the note too. Carry it inside the payload — on a copy, because
        # the data layer caches the dict it returns.
        payload: Dict[str, Any] = dict(
            self.zim_operations.get_search_suggestions_data(
                zim_file_path, partial_query, limit
            )
        )
        payload["note"] = limit_note.strip()
        meta = payload.get("_meta")
        if isinstance(meta, dict):
            payload["_meta"] = dict(meta)
        return json.dumps(remeasure(payload), indent=2, ensure_ascii=False)

    def _handle_filtered_search(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, "_HandlerResult", ToolErrorPayload]:
        # A16 post-a16 D6: if the user wrote ``in namespace X`` but the
        # extractor (now strict) couldn't parse a valid single-letter
        # namespace, surface the same "Missing or Invalid Namespace"
        # guidance the sibling ``browse_namespace`` / ``walk_namespace``
        # tools produce. Pre-fix, ``search foo in namespace AB`` /
        # ``... 1`` / ``... _`` silently dropped the namespace filter
        # at the regex level and the backend returned ``No filtered
        # matches`` with no signal that the namespace itself was
        # invalid. Validate at the handler so the user gets the
        # specific input-error class.
        if params.get("namespace") is None and re.search(
            r"\bin\s+namespace\b", query, re.IGNORECASE
        ):
            # Post-v2.0.4 sweep pass-2: the embedded
            # ``<!-- intent=filtered_search cert=0.80 -->`` here
            # duplicated the dispatcher's auto-appended intent footer
            # at line 1017 (every string result gets ``intent={intent}
            # cert={confidence:.2f}`` from the parser's classification).
            # Sibling ``_handle_browse`` / ``_handle_walk_namespace``
            # missing-namespace envelopes never embedded it and rely on
            # the auto-append. Drop the embedded comment so the
            # response carries exactly one intent footer.
            return _server_advice(
                "**Missing or Invalid Namespace**\n\n"
                "**Issue**: `search ... in namespace` needs a single "
                "namespace letter (A, C, M, W, etc.; case-insensitive).\n"
                "**Examples**:\n"
                "- `search Berlin in namespace C` — main content\n"
                "- `search Counter in namespace M` — archive metadata"
            )
        # Post-a19 P1-D2: reject cursors issued by a different
        # cursor-emitting tool. Pre-fix, a ``walk_namespace`` cursor
        # passed to ``search foo in namespace C`` was silently
        # decoded; ``options["offset"]`` got the walk cursor's
        # ``s.o`` and filtered search returned page-2-of-walk-offset
        # results instead of the search's page 1. The advanced
        # ``search_with_filters`` tool enforces tool-binding via
        # ``Cursor.decode(expected_tool=...)``; this restores it at
        # the simple-tools handler edge.
        tool_mismatch = self._cursor_tool_mismatch(options, "search_with_filters")
        if tool_mismatch is not None:
            return tool_mismatch
        # Neither the compact nor the canonical-splice route forwards
        # ``cursor_archive_identity``, so bind the cursor to its issuing
        # archive here — see ``_cursor_archive_mismatch``.
        archive_mismatch = self._cursor_archive_mismatch(options, zim_file_path)
        if archive_mismatch is not None:
            return archive_mismatch
        search_query = params.get("query", query)
        # Post-b1 P3-D1: build the original-case display form so the
        # backend's ``Found N filtered matches for "X"`` /
        # ``No filtered matches for "X"`` echoes show the caller's
        # casing. Same shape as the _handle_search hoisting above.
        pre_rewrite = (
            params.get("_pre_rewrite_query") if isinstance(params, dict) else None
        )
        display_query = (
            self._recase_from_original(search_query, pre_rewrite)
            if isinstance(pre_rewrite, str) and pre_rewrite
            else search_query
        )
        try:
            return self._dispatch_filtered_search(
                zim_file_path, search_query, display_query, params, options
            )
        except OpenZimMcpArchivePathError:
            raise
        except OpenZimMcpValidationError as e:
            # Same routing as _handle_browse: the filtered backend caps
            # limit at 100 while the front door documents 1..1000.
            return self._render_invalid_request(
                search_query, e, "filtered search for", limit_capable=True
            )

    def _dispatch_filtered_search(
        self,
        zim_file_path: str,
        search_query: str,
        display_query: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, "_HandlerResult"]:
        limit = options.get("limit")
        offset = options.get("offset", 0)
        if options.get("compact", False):
            # Phase D sub-D-1: compact path gives us a structured payload
            # to rerank before rendering. The canonical-title-match splice
            # lives in ``search_with_filters_with_canonical_splice`` (legacy
            # path); compact mode skips it and lets the reranker handle
            # ordering — consistent with how _handle_search treats its
            # compact vs. legacy paths.
            payload: Dict[str, Any] = cast(
                Dict[str, Any],
                self.zim_operations.search_with_filters_data(
                    zim_file_path,
                    search_query,
                    params.get("namespace"),
                    params.get("content_type"),
                    limit,
                    offset,
                ),
            )
            payload = self._maybe_rerank_compact(payload=payload, query=search_query)
            # SearchWithFiltersResponse has the same core keys as SearchResponse
            # (query, total, page_info, results, done, next_cursor) so the
            # text formatter accepts it structurally.
            #
            # Post-b2 D4: pass ``filter_text`` so the compact filtered
            # echo reads ``Found N filtered matches for "X" (filters:
            # namespace=C)`` — matching the non-compact filtered
            # path's wording. Pre-fix, both paths shared the
            # unfiltered ``Found N matches for "X"`` line because
            # ``_format_search_text`` had no filter awareness.
            from .zim.search import _format_filter_text

            compact_filter_text = _format_filter_text(
                params.get("namespace"),
                params.get("content_type"),
            )
            rendered = self.zim_operations._format_search_text(
                cast(SearchResponse, payload),
                display_query=display_query,
                filter_text=compact_filter_text or "",
            )
            # D-F1: ``no_content_type_match`` / ``bad_namespace`` are
            # classified by the backend precisely so the footer can hand the
            # caller a query they can actually issue. The rendered text drops
            # ``_meta``, so lift the reason off the payload first.
            reason, suggestions = self._meta_reason_of(payload)
            if reason is None:
                return rendered
            return _HandlerResult(rendered, reason=reason, suggestions=suggestions)
        # A11 post-a11 H2: route to the canonical-title-match-aware
        # variant so ``search for berlin in namespace C`` surfaces
        # the canonical ``Berlin`` article instead of dropping it
        # behind ``List of songs about Berlin``. Only fires at
        # offset=0 — see the wrapper for paging-stability rationale.
        spliced = self.zim_operations.search_with_filters_with_canonical_splice(
            zim_file_path,
            search_query,
            params.get("namespace"),
            params.get("content_type"),
            limit,
            offset,
            display_query=display_query,
        )
        reason, suggestions = self._meta_reason_of(spliced)
        if reason is None:
            return spliced
        return _HandlerResult(spliced, reason=reason, suggestions=suggestions)

    def _handle_get_article(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult, ToolErrorPayload]:
        entry_path = params.get("entry_path")
        if not entry_path:
            # If no specific path, strip common request words and use the
            # remainder as the entry path. Use the timeout-protected wrapper
            # so this stays consistent with the rest of the user-input regex
            # surface — the pattern itself is safe but the precedent isn't.
            try:
                cleaned_query = safe_regex_sub(
                    r"\b(get|show|read|display|fetch|article|entry|page)\b",
                    "",
                    query,
                    flags=re.IGNORECASE,
                ).strip()
            except RegexTimeoutError:
                cleaned_query = query.strip()
            # Post-v2.0.4 D-E sibling: peel a surrounding quote-pair so
            # ``get article ""`` / ``get article ''`` drop to the missing-
            # arg guard. Pre-fix the word-strip left the literal 2-char
            # quote pair, which the backend fuzzy-matched to the
            # ``Empty_string`` article at cert=0.75 (same silent-wrong-
            # answer shape as the post-v2.0.0 D-E sweep — that fix landed
            # on the extractor and the keyword-branch tail, but the
            # ``_handle_get_article`` word-strip recovery branch
            # regenerates the literal from ``query`` and bypasses it).
            cleaned_query = _strip_quote_pair(cleaned_query)
            if not cleaned_query:
                return _server_advice(
                    "**Missing Article Path**\n\n"
                    "Please specify which article you want to read.\n"
                    "**Example**: 'get article Biology' or "
                    "'show \"C/Evolution\"'"
                )
            entry_path = cleaned_query
        # A11 E1: probe the title index so natural-language paths
        # like ``get article List of common misconceptions`` resolve
        # to the underscored canonical path. Post-v2.0.5 D-K: dropped
        # the original ``" " in entry_path`` gate so single-token
        # tails (``get article Biology``) also route through the
        # probe — the parser lowercases all entry_paths (Rule 1) and
        # most articles in ``wikipedia_en_all_maxi_2026-02`` don't
        # ship a lowercase redirect, so the direct path lookup
        # silently failed for ``biology`` even though the title
        # index resolves it to ``Biology`` at score 1.00. Sibling
        # handlers (structure / summary / get_section / links)
        # already probe unconditionally; this restores parity. The
        # probe is a single Xapian title-index lookup with
        # ``min_score=0.8``; on a miss it returns ``entry_path``
        # unchanged, so namespace-prefixed paths (``A/Biology``)
        # still fall through to the direct lookup at zero behaviour
        # cost.
        requested = entry_path
        asked = self._recase_from_original(entry_path, query)
        promoted = self._title_index_match(zim_file_path, entry_path)
        if promoted is not None:
            entry_path = str(promoted["path"])
        compact = options.get("compact", False)
        # The substitution note rides inside ``fetch`` so a page the size cap
        # re-fits (see ``_article_page_refit``) keeps it too.
        note = self._substitution_note(asked, promoted)

        def fetch(max_content_length: Optional[int]) -> str:
            return note + self.zim_operations.get_zim_entry(
                zim_file_path,
                entry_path,
                max_content_length,
                options.get("content_offset", 0),
                compact=compact,
            )

        try:
            page = fetch(options.get("max_content_length"))
        except OpenZimMcpArchivePathError:
            # Archive-level failure (missing file, not a ZIM, unresolvable):
            # nothing about the *arguments* is wrong. Let it reach
            # ``handle_zim_query``'s catch-all, which already owns the right
            # envelope — it lists the archives that really are loaded.
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(entry_path, e, "get article")
        except Exception as e:
            return self._render_not_found_recovery(
                entry_path, e, "get article", requested=requested
            )
        if not compact:
            return page
        return _HandlerResult(page, refit=self._article_page_refit(page, fetch))

    # How ``get_zim_entry`` lays out an article page: a header ending in
    # ``## Content``, the body, and — when the body was cut to the page size —
    # the note naming the ``content_offset`` of the first character not served.
    _ARTICLE_BODY_START = "\n## Content\n\n"
    _ARTICLE_PAGE_NOTE_RE = re.compile(
        r"\n\n\.\.\. \[Content truncated, [^\n]*\] \.\.\.\Z"
    )

    def _map_answer(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Optional[_HandlerResult]:
        """What a map archive answers, or ``None`` when the query is not for it."""

        def ask(max_chars: Optional[int] = None) -> Optional[str]:
            answer = self.zim_operations.answer_map_question(
                zim_file_path,
                query,
                topic=str(params.get("topic") or ""),
                limit=options.get("limit"),
                offset=options.get("offset") or 0,
                max_chars=max_chars,
            )
            # The suite's mock operations answer every method with a mock.
            return answer if isinstance(answer, str) else None

        body = ask()
        if body is None:
            return None
        current = [body]

        def refit(over: int) -> Optional[str]:
            smaller = ask(len(current[0]) - over)
            if smaller is None or len(smaller) >= len(current[0]):
                return None
            current[0] = smaller
            return smaller

        return _HandlerResult(body, refit=refit)

    def _article_page_refit(
        self, page: str, fetch: Callable[[Optional[int]], str]
    ) -> Callable[[int], Optional[str]]:
        """``_HandlerResult.refit`` for an article page.

        Re-fetches the page with its body ``over`` chars shorter, so the data
        layer cuts it and computes its continuation note itself — the cap
        that ran instead cut that note off along with the body it served.
        """
        current = [page]

        def refit(over: int) -> Optional[str]:
            text = current[0]
            start = text.find(self._ARTICLE_BODY_START)
            if start == -1:
                return None
            start += len(self._ARTICLE_BODY_START)
            note = self._ARTICLE_PAGE_NOTE_RE.search(text, start)
            body_chars = (note.start() if note else len(text)) - start - over
            # Nothing smaller left to render: the size cap takes over. A
            # zero-char page would hand back its own offset as the next one.
            if body_chars < 1:
                return None
            try:
                current[0] = fetch(body_chars)
            except Exception as e:  # the cap still applies to the first page
                logger.debug("get article: re-fit fetch failed: %s", e)
                return None
            return current[0]

        return refit

    def _handle_search(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, "_HandlerResult", ToolErrorPayload]:
        """Route a search-intent query to the appropriate backend call.

        In ``compact=True`` mode, uses the structured ``search_zim_file_data``
        variant so we can inspect the payload before rendering.  When the
        payload has zero results, returns a ``_HandlerResult`` whose
        ``reason`` / ``suggestions`` fields are plumbed into the
        ``handle_zim_query`` footer step — the footer then renders the
        empty-result suggestion variant (``> No results. Try: …``) instead
        of the legacy prose block ("**Try one of these:**").

        In ``compact=False`` mode, delegates straight to the legacy
        ``search_zim_file`` string surface so existing callers see no change.

        D6 (v2.0.0a9): on first-page searches, splice in a title-index
        score-1.0 hit when the top BM25 result isn't a strong match
        for the query (``search for Einstein`` → ``List of things
        named after Albert Einstein`` instead of ``Albert_Einstein``).
        Only applied at ``offset=0`` so paged results stay stable.
        """
        # Post-a19 P1-D1: reject cursors issued by a different
        # cursor-emitting tool. Pre-fix, a ``walk_namespace`` /
        # ``browse_namespace`` cursor passed to ``search for X`` was
        # silently decoded; ``options["offset"]`` got the cursor's
        # ``s.o`` and search returned page-2-of-cursor-offset results
        # instead of page 1 of the search. The advanced
        # ``search_zim_file`` tool enforces tool-binding via
        # ``Cursor.decode(expected_tool=...)``; this restores it at
        # the simple-tools handler edge. Same shape as the post-a18
        # P1-D4 fix that landed for browse / walk_namespace.
        tool_mismatch = self._cursor_tool_mismatch(options, "search_zim_file")
        if tool_mismatch is not None:
            return tool_mismatch
        # Neither the compact ``search_zim_file_data`` route nor the
        # legacy string route forwards ``cursor_archive_identity``, so
        # bind the cursor to its issuing archive here.
        archive_mismatch = self._cursor_archive_mismatch(options, zim_file_path)
        if archive_mismatch is not None:
            return archive_mismatch
        search_query = params.get("query", query)
        limit = options.get("limit")
        offset = options.get("offset", 0)
        # Post-b1 P3-D1: build the original-case display form once.
        # Passed to backend renderers so user-facing echoes
        # (``Found N matches for "X"`` / ``No search results found
        # for "X"``) reflect the caller's casing instead of Rule 1's
        # lowercased extraction. Search matching uses ``search_query``
        # unchanged — Xapian is case-insensitive.
        pre_rewrite = (
            params.get("_pre_rewrite_query") if isinstance(params, dict) else None
        )
        display_query = (
            self._recase_from_original(search_query, pre_rewrite)
            if isinstance(pre_rewrite, str) and pre_rewrite
            else search_query
        )

        if options.get("compact", False):
            # Use the dict variant so we can inspect _meta.suggestions on
            # empty results and surface them via the footer instead of the
            # legacy prose block.
            payload = self.zim_operations.search_zim_file_data(
                zim_file_path, search_query, limit, offset
            )
            # Phase B: ``total`` replaces ``total_results``.
            if payload.get("total", 0) == 0:
                # Let handle_zim_query's footer step render the structured
                # suggestion footer (format_footer empty-result variant).
                # Post-b1 P2-D2: ``display_query`` was hoisted above
                # for use by the backend renderers (P3-D1); reuse it
                # here so the no-results echo also reflects the
                # caller's original casing.
                # Post-b2 D2: invoke the rerank apply so its no-results
                # / not-installed counter bumps even on this early-
                # return path. Without this, the in-band
                # ``<!-- reranker=... -->`` comment is silently
                # suppressed for every no-results search — the b1
                # D-1 telemetry contract promised the comment on
                # every multi-token search. ``_maybe_rerank_compact``
                # is a no-op on empty ``results`` aside from the
                # counter bump (the rerank singleton is also cached,
                # so the call is cheap).
                self._maybe_rerank_compact(
                    payload=cast(Dict[str, Any], payload),
                    query=search_query,
                )
                meta = payload.get("_meta", {})
                # Post-v2.0.5 D-L: inject a cross-intent
                # ``tell me about {display_query}`` suggestion into
                # the meta footer so the compact-mode caller sees
                # the same structured-topic-lookup escape hatch the
                # non-compact ``_format_search_text`` body offers
                # (``zim/search.py:779``). Pre-fix, the compact
                # footer only carried backend-derived suggestions
                # (alt_spelling / alt_archive) when present, and
                # fell through to the terse one-liner
                # ``> No results. Try a shorter or differently-
                # spelled query.`` when they were absent — leaving
                # callers without a pointer to the more powerful
                # ``tell me about X`` path. Appended (not
                # prepended) so the typo-catching ``suggestions for
                # X`` hint stays first when the backend supplied
                # it.
                truncated = display_query[:30]
                backend_suggestions = list(meta.get("suggestions") or [])
                backend_suggestions.append(
                    {"type": "cross_intent_tell_me_about", "value": truncated}
                )
                hint = f"\n\n_Note: {meta['hint']}_" if meta.get("hint") else ""
                return _HandlerResult(
                    body=f'No results for "{display_query}".{hint}',
                    reason=meta.get("reason", "0_hits"),
                    suggestions=backend_suggestions,
                )
            # D6: promote canonical title-index hit if the top BM25 hit
            # isn't a strong title match. Only on first page. The splice
            # helper accepts/returns ``Dict[str, Any]`` so it can mutate
            # arbitrary keys; ``SearchResponse`` is its precise wire shape
            # and the cast bridges the TypedDict / dict narrowing gap mypy
            # can't infer through assignment.
            # The backend's relevance verdict, captured BEFORE the splice
            # below can change which hits are on the page.
            pre_splice_meta = payload.get("_meta", {}) or {}
            backend_reason = pre_splice_meta.get("reason")
            _hits_before = payload.get("results") or []
            top_path_before = _hits_before[0].get("path") if _hits_before else None
            if offset == 0:
                payload = cast(
                    SearchResponse,
                    self._splice_title_match_into_search(
                        cast(Dict[str, Any], payload),
                        zim_file_path,
                        search_query,
                    ),
                )
            # Phase D sub-D-1: cross-encoder rerank if available.
            payload = cast(
                SearchResponse,
                self._maybe_rerank_compact(
                    payload=cast(Dict[str, Any], payload),
                    query=search_query,
                ),
            )
            # Non-empty results: render via the legacy text formatter so the
            # markdown shape is identical to the non-compact path.
            # Post-b1 P3-D1: pass display_query so ``Found N matches
            # for "X"`` echoes in the caller's original case.
            body = self.zim_operations._format_search_text(
                payload, display_query=display_query
            )
            # v3.3.1 field report: ``low_relevance`` used to die here.
            # ``zim/search.py`` computes it (no hit token-matches the query,
            # so every result is weak), ``meta.py`` already has the footer
            # branch that renders it — but this path returned a bare ``str``,
            # so only the ZERO-results branch above ever reached that footer.
            # The consequence in simple mode, where ``zim_query`` is the only
            # tool: nine supplement monographs for "metformin dosage" served
            # as a confident, complete answer.
            #
            # Suppressed when the canonical-title splice fired, because that
            # injects an exact-title hit and the "every hit is weak" premise
            # no longer holds — reporting it then would be its own lie.
            if backend_reason == "low_relevance":
                _hits_after = payload.get("results") or []
                top_path_after = _hits_after[0].get("path") if _hits_after else None
                if top_path_after == top_path_before:
                    return _HandlerResult(
                        body=body,
                        reason="low_relevance",
                        suggestions=list(pre_splice_meta.get("suggestions") or []),
                    )
            return body

        # compact=False: unchanged legacy path. Title promotion is
        # applied in compact mode only (the default surface for
        # ``zim_query``). Legacy callers of the non-compact rendered
        # string keep byte-identical output, including the original
        # BM25 ranking.
        # Post-b1 P3-D1: pass display_query so non-compact callers
        # also get the original-case echo.
        return self.zim_operations.search_zim_file(
            zim_file_path,
            search_query,
            limit,
            offset,
            display_query=display_query,
        )

    @staticmethod
    def _stable_demote_list_articles(
        results: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """A11 post-a11 H3: stable-partition list / discography / catalog
        articles to the bottom of a search results list.

        Reuses the same predicate the synthesize ranker uses
        (:func:`openzim_mcp.synthesize._is_list_article`) so plain
        ``search`` and ``synthesize`` agree on which hits are catalog-
        shaped. Pre-fix, ``search for cats`` returned
        ``Rephlex_Records_discography`` at rank 2 — the synthesize-
        layer Opp2 demote was applied only inside ``synthesize_query``;
        plain search left the discography in place. The basic-search
        splice now applies the same demote so the two surfaces line up.

        Stable: preserves order within both partitions so the splice's
        canonical promotion + Xapian's underlying ranking are
        unchanged for non-list hits.
        """
        if not results:
            return results
        from openzim_mcp.synthesize import _is_list_article

        non_list = [r for r in results if not _is_list_article(r)]
        list_hits = [r for r in results if _is_list_article(r)]
        if not list_hits:
            return results
        return non_list + list_hits

    def _splice_title_match_into_search(
        self,
        payload: Dict[str, Any],
        zim_file_path: str,
        search_query: str,
    ) -> Dict[str, Any]:
        """Prepend the title-index score-1.0 hit to ``payload['results']``
        when the BM25 top hit isn't a strong title match. Then stable-
        demote any list / discography / catalog articles to the
        bottom of the page (A11 post-a11 H3) so the splice and the
        synthesize ranker agree on which hits are catalog-shaped
        noise.

        H12: returns a SHALLOW COPY of ``payload`` (with fresh ``results`` /
        ``page_info``) and never mutates the input. ``search_zim_file_data``
        caches the exact dict it returns and ``cache.get()`` hands it back by
        reference, so mutating it here in place poisoned the cached entry for
        the whole TTL — every later cache hit on the same key (the advanced
        ``zim_search`` tool, the legacy text-search path, ``tell_me_about``)
        then served the spliced/demoted/truncated payload, complete with a
        fabricated "(canonical title match)" row and a real BM25 hit dropped,
        and two concurrent requests raced mutating the same dict. Copying keeps
        the cached object byte-identical to what the backend produced.

        v3.3.1 field report (fid 71): the page arrives with crawl artefacts
        already sunk, and both steps here can undo that — the catalog demote
        moves list articles below them, and the title index can answer with
        scraper output (``title 'migraine headache'`` returns only an image
        stub), which the splice then puts first. So the artefact demote runs
        again on the way out, on every path, after the splice has read the
        top row it gates on. A real canonical keeps its lead because the
        partition is stable; an artefact canonical sinks with the rest, as it
        does in the ``tell me about`` chooser. A hub ``search_query`` asks for
        ("asthma in spanish") is not demoted — ``search_query`` being the
        string the payload was searched and cached under.
        """
        spliced = self._splice_canonical_title_row(payload, zim_file_path, search_query)
        rows = spliced.get("results")
        if rows:
            spliced["results"] = demote_crawl_artefacts(
                cast(List[Dict[str, Any]], rows), query=search_query
            )
        return spliced

    def _splice_canonical_title_row(
        self,
        payload: Dict[str, Any],
        zim_file_path: str,
        search_query: str,
    ) -> Dict[str, Any]:
        """The splice itself, before the crawl-artefact demote: always a
        shallow copy of ``payload``, see ``_splice_title_match_into_search``."""
        payload = dict(payload)
        results = payload.get("results") or []
        if not results:
            return payload
        # Pre-splice demote: regardless of whether the canonical
        # title-match probe fires, push catalog-shape hits below the
        # narrative articles so ``search for cats`` stops surfacing
        # Rephlex Records discography at rank 2 even when no title
        # promotion happens.
        results = self._stable_demote_list_articles(cast(List[Dict[str, Any]], results))
        payload["results"] = results
        top = results[0]
        if not isinstance(top, dict):
            return payload
        top_path = str(top.get("path", ""))
        top_title = str(top.get("title", top_path.replace("_", " ")))
        # Sweep follow-up: the canonical variant refuses a
        # ``Foo_(disambiguation)`` twin at rank 1, so the splice still
        # probes for (and promotes) the canonical ``Foo``.
        # "Where is Valletta" asks for the page of that name.
        named = search_words(search_query).rstrip("?!. ")
        if is_strong_canonical_title_match(named, top_path, top_title):
            return payload
        promoted = find_title_match(self.zim_operations, zim_file_path, named)
        if promoted is None:
            return payload
        promoted_path = promoted["path"]
        existing_paths = {
            str(r.get("path", "")) for r in results if isinstance(r, dict)
        }
        if promoted_path in existing_paths:
            # Reorder: move the canonical to position 0 without dup.
            reordered = [
                r
                for r in results
                if not (isinstance(r, dict) and str(r.get("path", "")) == promoted_path)
            ]
            promoted_existing = next(
                r
                for r in results
                if isinstance(r, dict) and str(r.get("path", "")) == promoted_path
            )
            payload["results"] = [promoted_existing, *reordered]
            return payload
        # Build a synthetic result row matching the existing shape — no
        # snippet text since the title-index path doesn't compute one;
        # downstream renderers tolerate missing snippets and show a
        # clear "title match" indicator.
        synthetic = {
            "path": promoted_path,
            "title": promoted["title"],
            "snippet": CANONICAL_TITLE_MATCH_SNIPPET,
        }
        # The canonical row is an EXTRA, not a replacement for a ranked hit.
        #
        # DD4 (beta, second pass) trimmed ``[synthetic, *results]`` back to
        # ``limit`` to keep the rendered "showing 1-N" line consistent with
        # the requested page size. That traded a cosmetic inconsistency for
        # silent data loss: the trim dropped the last BM25 hit, but neither
        # resume mechanism was told. The renderer still advertises
        # ``offset + limit`` and ``next_cursor`` still encodes
        # ``offset + <pre-splice returned_count>``, so the displaced hit fell
        # between the end of page 1 and the start of page 2 — reachable by no
        # advertised offset at all. (Observed on the shipped corpus: ``search
        # for biomass fuel``, ``limit=3`` lost ``A/Aviation_biofuel``.)
        #
        # Prepending without trimming is also what the filtered sibling
        # ``search_with_filters_with_canonical_splice`` already does — it
        # renders "showing 1-4 ... pass offset=3" for the same query — so this
        # brings the two splice paths onto one contract rather than inventing
        # a third.
        #
        # H12: copy page_info before mutating it — the nested dict is shared
        # with the cached payload (the shallow copy above only duplicated the
        # top level).
        page_info = dict(payload.get("page_info") or {})
        spliced = [synthetic, *results]
        payload["results"] = spliced
        # ``returned_count`` counts rendered rows, so it now includes the
        # synthetic one. That makes it unusable as "how far through the ranked
        # stream this page went", which is what a resume point needs — so
        # record that separately. ``limit`` is deliberately left alone; the
        # renderer resumes at ``offset + source_consumed``.
        #
        # ``max``, not a plain assignment: the backend may already have
        # recorded a LARGER ranked-row count, because ``_collect_distinct_hits``
        # skips query-string variants inside the window and reports the rows it
        # walked, not the rows it emitted. Overwriting that with the emitted
        # count walked the resume point BACKWARDS into rows this page already
        # showed. The splice itself consumes no extra ranked rows — the
        # synthetic row comes from the title index — so the emitted count is
        # only ever the floor. Guarded against a bool (``isinstance(True, int)``
        # is True) and any non-count value a caller might have put there.
        backend_consumed = page_info.get("source_consumed")
        if not isinstance(backend_consumed, int) or isinstance(backend_consumed, bool):
            backend_consumed = 0
        page_info["returned_count"] = len(spliced)
        page_info["source_consumed"] = max(backend_consumed, len(results))
        payload["page_info"] = page_info
        return payload

    def _promote_topic_via_title_index(
        self, zim_file_path: str, topic: str
    ) -> Optional[Dict[str, Any]]:
        """Phase F: thin wrapper delegating to ``topic_preprocessing``.

        See :func:`openzim_mcp.topic_preprocessing.promote_topic_via_title_index`
        for the Z3/Z4/OPP-1 pass-order documentation. Behavior is byte-identical
        to the pre-extraction implementation (proven by the Gate 0a parity
        diff-test in ``tests/dispatch_eval/test_promotion_extraction_parity.py``
        replaying the b1→b13 probe set against a live Wikipedia ZIM).
        """
        from openzim_mcp.topic_preprocessing import promote_topic_via_title_index

        return promote_topic_via_title_index(
            zim_operations=self.zim_operations,
            zim_file_path=zim_file_path,
            topic=topic,
        )

    @staticmethod
    def _swap_tell_me_about_recovery_hint(text: str, topic: str) -> str:
        """Post-v2.0.4 D-J: when ``_handle_tell_me_about`` falls back
        to the search backend's rendered no-results output, the shared
        ``_format_search_text`` recovery hints (zim/search.py:774-782)
        suggest ``tell me about {topic}`` — which is exactly what the
        caller just tried. Swap that bullet for a ``find article
        titled {topic}`` hint (title-index fuzzy lookup) that's
        genuinely a different recovery path.

        Implemented as a narrow string-replace at the handler edge
        rather than parameterizing the shared formatter so the
        search-backend recovery wording stays canonical for direct
        ``search for X`` callers (where the ``tell me about`` cross-
        intent nudge is still useful). The replace is canonical-source
        pinned by ``TestTellMeAboutNoResultsRecoveryNotCircular`` —
        future search.py wording changes need to update the swap in
        tandem.
        """
        truncated = topic[:30]
        circular = (
            f"- `tell me about {truncated}` — structured topic "
            f"lookup with auto article fetch"
        )
        replacement = (
            f"- `find article titled {truncated}` — title-index "
            f"lookup with fuzzy fallback"
        )
        return text.replace(circular, replacement)

    def _handle_tell_me_about(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> str:
        """Search for a topic and inline the top article body when it's a
        strong title match.

        Triggered by explicit "tell me about X" / "who is X" / "what is X" /
        "describe X" phrasings, and by the bare-topic fallback in
        ``IntentParser.parse_intent`` (e.g. ``"Martin Luther King Jr."``).

        Strategy:
          1. Run a small (limit=3) structured search for the topic.
          2. If there are no results → render the empty-search response
             so the caller still gets a clear "nothing found" message.
          3. If the top hit's title or path is a strong match for the topic
             (token-list equality or prefix in either direction) →
             fetch the article body and return it as the response.
          4. Otherwise → fall through to the rendered search response so
             the caller sees the multiple weak matches and can disambiguate.

        Saves the model an entire agentic round trip on the common
        topic-lookup case ("who is X" today is two tool calls: search,
        then get_article).
        """
        topic = self._resolve_tell_me_about_topic(query, zim_file_path, params)
        namespace_redirect = self._tell_me_about_namespace_redirect(
            topic, zim_file_path
        )
        if namespace_redirect is not None:
            return namespace_redirect
        # A16 post-a16 D9: callers often paste a ZIM path form
        # (``Sun_(disambiguation)``, ``Apollo_11``) into ``tell me about``,
        # but the title index is whitespace-tokenised and the search
        # ranker scores ``Sun_(disambiguation)`` as a single literal
        # token (zero hits) rather than ``Sun (disambiguation)``
        # (matches via title-index). Normalise underscores to spaces
        # so pasted paths resolve the same way the equivalent title
        # form does. Real article titles do not contain underscores
        # on Wikipedia, so the normalisation is lossless.
        if "_" in topic:
            topic = topic.replace("_", " ").strip()
        without_the = re.sub(r"^the\s+", "", topic, flags=re.IGNORECASE)
        if without_the != topic and self.zim_operations.says_little(
            topic, without_the, zim_file_path
        ):
            topic = without_the
        explicit_disambig = self._try_explicit_disambig_page(
            topic, zim_file_path, options
        )
        if explicit_disambig is not None:
            return explicit_disambig
        searched = self._search_or_recover_tell_me_about(topic, zim_file_path, options)
        if isinstance(searched, str):
            return searched
        results = searched.results
        top_path = searched.top_path
        top_title = searched.top_title
        search_limit = searched.search_limit
        max_content_length = searched.max_content_length

        strong_matches = self._collect_tell_me_about_strong_matches(
            topic, zim_file_path, results, top_title
        )
        picked = self._auto_pick_or_render_disambiguation(
            topic, zim_file_path, strong_matches, top_path, top_title, params
        )
        if isinstance(picked, str):
            return picked
        top_path = picked.top_path
        top_title = picked.top_title
        disambig_twin_path = picked.disambig_twin_path
        related_extends_paths = picked.related_extends_paths

        # Subject-attribute decomposition (2026-05-18): when the
        # original topic carried a subject category hint
        # (``musician``, ``actor``, ``notable people``, ...) and the
        # resolved entity's article has a section that maps to that
        # hint, return the section body instead of the (often empty)
        # lead. Motivating case: ``famous musician from big rapids
        # michigan`` from the 2026-05-18 live transcript.
        # Post-b1 P1-D2: thread the original-case query through so the
        # nested soft-connector footer can recase its entity references.
        original_query_for_subject = (
            params.get("_pre_rewrite_query") if isinstance(params, dict) else None
        )
        subject_section_result = self._maybe_render_subject_section(
            zim_file_path=zim_file_path,
            topic=topic,
            top_path=top_path,
            top_title=top_title,
            options=options,
            original_query=(
                original_query_for_subject
                if isinstance(original_query_for_subject, str)
                else None
            ),
        )
        if subject_section_result is not None:
            return subject_section_result

        return self._render_tell_me_about_article(
            topic,
            zim_file_path,
            top_path,
            top_title,
            max_content_length,
            search_limit,
            options,
            params,
            disambig_twin_path,
            related_extends_paths,
        )

    def _resolve_tell_me_about_topic(
        self, query: str, zim_file_path: str, params: Dict[str, Any]
    ) -> str:
        """Resolve the lookup topic for ``tell me about`` from ``params``
        / ``query``.

        Applies the Sub-D-2 decomposition-hint entity preference and the
        post-b2 D3 possessive-shape retry; mutates
        ``params['decomposition_hint']`` when the possessive retry
        recovers a structured hint.
        """
        topic = (params.get("topic") or query).strip()
        if not topic:
            topic = query
        # Sub-D-2 rule 4 may have stashed a structured (entity,
        # attribute) pair in params during parse_intent. When present,
        # prefer it over re-extracting from the topic — rule 4 already
        # did the work and the structured fields are more reliable.
        decomposition_hint = params.get("decomposition_hint")
        if isinstance(decomposition_hint, dict):
            entity_hint = decomposition_hint.get("entity")
            if entity_hint:
                # Use the hinted entity as the topic to look up. The
                # attribute hint (decomposition_hint["attribute"]) is
                # preserved in `params` for downstream consumers that
                # may want to focus extraction on a specific attribute.
                # No active consumer today — that's a future-work hook.
                topic = entity_hint
        # Post-b2 D3: when parse_intent didn't attach a decomposition
        # hint, retry Rule 4's POSSESSIVE shape on the EXTRACTED
        # topic. Rule 4's ``_POSSESSIVE_RE`` / ``_X_OF_Y_RE`` are
        # ``^...$``-anchored and run against the FULL query at
        # parse_intent time. For ``tell me about <entity>'s
        # <attr>`` shapes the verb prefix prevented the match; the
        # corrected possessive form arrived here intact and the
        # downstream auto-resolve silently picked the trailing
        # token. Sibling shape: ``Photosythesis's reproduction``
        # (after Rule 2 → ``photosynthesis's reproduction``) used
        # to return the ``Reproduction`` article instead of
        # ``Photosynthesis``.
        #
        # Scope narrowed to the possessive shape (``X's Y``) only.
        # The ``X of Y`` shape is intentionally NOT retried at the
        # handler edge because the existing title-promotion path
        # already resolves canonical multi-word titles (``lord of
        # the rings`` → ``The_Lord_of_the_Rings``); a handler-side
        # retry would re-introduce the pre-b1-P1-D3 family of
        # decomposition mishaps for non-canonical ``X of Y``
        # queries. Possessive shapes are unambiguous: ``<entity>'s
        # <attribute>`` is grammatically a noun-phrase about the
        # entity.
        elif topic and "'s " in topic.lower():
            _title_probe = self._build_title_probe(
                self._probe_archive_path(zim_file_path)
            )
            _, _retry_hint = IntentParser._decompose_x_of_y(
                topic.lower(), title_probe=_title_probe
            )
            if isinstance(_retry_hint, dict):
                _retry_entity = _retry_hint.get("entity")
                if _retry_entity:
                    topic = _retry_entity
                    # Surface the hint so downstream consumers see
                    # the same shape Rule 4 would have produced.
                    params["decomposition_hint"] = _retry_hint
        return topic

    def _tell_me_about_namespace_redirect(
        self, topic: str, zim_file_path: str
    ) -> Optional[str]:
        """Redirect a ``X/Title`` namespace-path topic to the right tool
        instead of running a fuzzy title search on it.

        Returns the redirect guidance when ``topic`` looks like a ZIM
        namespace path (ascii-alpha letter + ``/`` + ≥3-char suffix) and
        the title index has no hit for it, else ``None``.
        """
        # A16 post-a16 D3: a topic like ``M/Title`` or ``c/Berlin`` is a
        # ZIM namespace path the caller pasted into ``tell me about``.
        # The downstream search either silently strips the prefix (libzim
        # lookup-by-title is namespace-tolerant) and returns the canonical
        # ``Title`` / ``Berlin`` article, or fuzzy-resolves to a wrong
        # article entirely. Mirror the same guard
        # ``_handle_find_by_title`` uses so the caller gets the right
        # tool (``get article M/Title``) instead of a silent wrong
        # answer. Accept both uppercase and lowercase first letter —
        # libzim namespace lookups are case-insensitive (see
        # ``openzim_mcp/zim/namespace.py``).
        # Pass-2 self-audit: require the suffix to be ≥3 chars so real
        # short article titles like ``A/B`` (testing methodology) or
        # ``a/b`` aren't redirected as namespace paths. Wikipedia
        # ZIM namespace keys are always ≥3 chars (Title, Counter,
        # Creator, mainPage, favicon, ...).
        if (
            len(topic) >= 4
            and topic[0].isascii()
            and topic[0].isalpha()
            and topic[1] == "/"
            and len(topic[2:].strip()) >= 3
        ):
            # M15 parity: the suffix floor only protects 2-char suffixes
            # (``a/b``); multi-word slash titles (``a/b testing``, ``i/o
            # scheduling``) pass the shape check. Consult the title index
            # FIRST and redirect only on zero hits, so real slash titles
            # still resolve through the normal search flow.
            data = self.zim_operations.find_entry_by_title_data(
                zim_file_path, topic, cross_file=False, limit=1
            )
            results = data.get("results") if isinstance(data, dict) else None
            if results:
                return None
            normalized = topic[0].upper() + topic[1:]
            return (
                "**Namespace Path, Not a Topic**\n\n"
                f"`{topic}` looks like a ZIM namespace path. "
                "``tell me about`` runs a title-search and would "
                "either drop the namespace prefix or fuzzy-resolve "
                "to an unrelated article.\n"
                "**Try one of**:\n"
                f"- `get article {normalized}` — direct path lookup\n"
                f"- `tell me about {topic[2:].strip()}` — "
                "title search on the bare name\n"
                "<!-- intent=namespace_path_redirect cert=0.95 -->"
            )
        return None

    def _try_explicit_disambig_page(
        self, topic: str, zim_file_path: str, options: Dict[str, Any]
    ) -> Optional[str]:
        """Resolve an explicit ``<X> (disambiguation)`` topic directly via
        the title index.

        Returns the rendered article when the probe resolves and the body
        fetches, else ``None`` (the caller falls through to fuzzy search).
        """
        # A16 post-a16 D8: when the topic explicitly names a disambig
        # page (``Berlin (disambiguation)``, ``Apollo 11
        # (disambiguation)``), the fuzzy title-search ranks unrelated
        # articles containing the bare word ``disambiguation`` (e.g.
        # ``Word-sense_disambiguation``) above the requested
        # ``<X>_(disambiguation)`` path. Probe the title index for an
        # exact ``<X>_(disambiguation)`` path and fetch it directly
        # when it exists. Same path-existence helper as D4.
        if topic.lower().endswith(" (disambiguation)"):
            base = topic[: -len(" (disambiguation)")].strip()
            if base:
                resolved = self._probe_disambig_twin(
                    zim_file_path, base.replace(" ", "_")
                )
                if resolved is not None:
                    body = self._fetch_topic_article_body(
                        zim_file_path,
                        resolved,
                        options.get("max_content_length") or 8000,
                        options,
                    )
                    if body is not None:
                        # No embedded intent comment here — the dispatcher
                        # appends the footer to every handler string, so
                        # the response carries exactly one intent footer.
                        return (
                            f"# {topic}\n\n" f"_Source: `{resolved}`_\n\n" f"{body}\n"
                        )
                # Fall through to fuzzy search if the title-index probe
                # missed — the disambig auto-pick downstream will still
                # try its best.
        return None

    def _search_or_recover_tell_me_about(
        self, topic: str, zim_file_path: str, options: Dict[str, Any]
    ) -> Union[str, _TellMeAboutSearch]:
        """Run the bounded structured search for ``topic`` and recover the
        top hit, or short-circuit to a rendered no-results response.

        Returns a terminal rendered-search ``str`` (structured-search
        failure, empty results, or promotion miss) or a
        :class:`_TellMeAboutSearch` continue-state for the later phases.
        """
        # Cap the search at 3 results: the auto-fetch path either inlines
        # the top article (in which case we don't render the others — see
        # below) or falls through to a plain rendered search, where 3 hits
        # is enough to disambiguate without flooding the response. A
        # caller-supplied ``limit`` only takes effect when it asks for
        # *fewer* than 3 hits.
        search_limit = min(options.get("limit") or 3, 3)
        max_content_length = options.get("max_content_length") or 8000
        # D42: the rendered weak-match page ends with ``pass offset=N for
        # the next page``, but every call below used to pass a literal 0 —
        # so the advertised continuation returned page 1 forever and hits
        # 4+ were unreachable through this intent. Thread the caller's
        # explicit offset into every search call — a cursor cannot reach
        # here, since D44 rejects one on any intent outside
        # ``_CURSOR_CONSUMING_INTENTS``, which tell_me_about is not in.
        offset = int(options.get("offset", 0) or 0)

        try:
            payload = self.zim_operations.search_zim_file_data(
                zim_file_path, topic, search_limit, offset
            )
        except Exception:
            # If the structured search fails, fall through to the legacy
            # rendered search so the caller still gets useful output.
            return self.zim_operations.search_zim_file(
                zim_file_path, topic, search_limit, offset
            )

        results = payload.get("results", []) if isinstance(payload, dict) else []
        if not results and not offset:
            # No page holds every word, but one may be called what it is about.
            named = self._promote_topic_via_title_index(zim_file_path, topic)
            title = str(named.get("title") or "") if named else ""
            if named and share_said(subject_words(topic), title) >= _MOST_OF_IT:
                results = [cast(SearchHit, named)]
        if not results:
            return self._swap_tell_me_about_recovery_hint(
                self.zim_operations.search_zim_file(
                    zim_file_path, topic, search_limit, offset
                ),
                topic,
            )
        if offset > 0:
            # A continuation request is walking the weak-match list the
            # page-1 footer advertised. Auto-fetch / disambiguation are
            # page-1 decisions: promoting page N's top hit to an article
            # body here would turn "show me hits 4-6" into a surprise
            # article dump, so render the requested page and stop.
            return self._swap_tell_me_about_recovery_hint(
                self.zim_operations.search_zim_file(
                    zim_file_path, topic, search_limit, offset
                ),
                topic,
            )

        top = results[0]
        top_path = top.get("path", "")
        top_title = top.get("title", "")
        if not is_strong_title_match(topic, top_path, top_title):
            promoted = self._promote_topic_via_title_index(zim_file_path, topic)
            if promoted is None:
                return self._swap_tell_me_about_recovery_hint(
                    self.zim_operations.search_zim_file(
                        zim_file_path, topic, search_limit, offset
                    ),
                    topic,
                )
            top_path = promoted["path"]
            top_title = promoted["title"]
        return _TellMeAboutSearch(
            cast(List[Dict[str, Any]], results),
            top_path,
            top_title,
            search_limit,
            max_content_length,
        )

    def _collect_tell_me_about_strong_matches(
        self,
        topic: str,
        zim_file_path: str,
        results: List[Dict[str, Any]],
        top_title: str,
    ) -> List[Dict[str, Any]]:
        """Collect the strong-title-match rows and, when the disambig /
        lone-twin / lone-extends-topic gate fires, prepend the title-index
        canonical row so the canonical is always considered.
        """
        # Disambiguation: if MULTIPLE search hits strong-match the topic,
        # there's a real ambiguity (Mercury → planet/element/mythology;
        # Java → island/programming; Apollo → spacecraft/program/god).
        # Auto-fetching the top one in that case is silently picking
        # *one* meaning — the caller never learns the alternatives
        # existed. Surface them instead so the LLM can pick. Tested
        # against the disambiguation-page case AND the natural multiple
        # similarly-named-articles case.
        strong_matches = [
            r
            for r in results
            if isinstance(r, dict)
            and is_strong_title_match(topic, r.get("path", ""), r.get("title", ""))
        ]
        # A11 C2 (post-a10 review, second pass + third pass): ``tell
        # me about Apollo 11`` used to disambiguate between
        # ``Apollo_11_anniversaries``,
        # ``Apollo_11_lunar_sample_display`` and
        # ``Apollo_11_goodwill_messages`` — three weak matches that
        # extend the topic, with the canonical ``Apollo_11`` article
        # itself hidden because Xapian's top-3 didn't include it.
        # Probe the title index for the exact-topic canonical BEFORE
        # the disambig check fires so the canonical is always
        # considered.
        #
        # Gate the probe so it only runs when it can actually help:
        #
        #   (a) ``len(strong_matches) >= 2`` — the disambig page
        #       would otherwise render; the probe lets the canonical
        #       in alongside the others.
        #   (b) ``len(strong_matches) == 1`` AND the lone match is a
        #       disambig twin — third-pass fix: search returned
        #       ``Berlin_(disambiguation)`` as the only strong match,
        #       the canonical ``Berlin`` wasn't in Xapian's top-3,
        #       and the early ``is_strong_title_match`` check
        #       accepts the twin via candidate-extends-topic so the
        #       promotion-above branch never fired. Without this
        #       clause the handler fetches the disambig page instead
        #       of the canonical city article.
        #
        # When there are 0 strong matches the handler has already
        # fallen through to plain search.
        #
        # A11 post-a11 C1: extended the gate to also fire when the
        # lone strong match is an "extends-topic" hit (not a token-
        # equality match). The pre-fix assumption — "1 non-twin
        # strong match → auto-fetch is correct" — silently broke for
        # ``tell me about France``: Xapian's top hit was
        # ``France_national_football_team_results_(2000–2019)``,
        # which strong-matched ``France`` via the candidate-extends-
        # topic rule (``cand_tokens[:1] == ("france",)``). The
        # canonical ``France`` article exists in the title index but
        # was never probed, so the football article was returned
        # silently. The probe now fires for this case too; a sibling
        # auto-pick (below) prefers the canonical when its tokens
        # equal the topic exactly. Mercury / Apollo / Java / DNA
        # forks are unaffected — those already have a token-equality
        # canonical in their strong-match set.
        topic_tokens = tuple(_TOKEN_RE.findall(topic.lower()))
        gate_for_disambig_render = len(strong_matches) >= 2
        gate_for_lone_twin = (
            len(strong_matches) == 1
            and isinstance(strong_matches[0], dict)
            and self._is_disambig_twin_path(str(strong_matches[0].get("path") or ""))
        )
        gate_for_lone_extends_topic = (
            len(strong_matches) == 1
            and isinstance(strong_matches[0], dict)
            and topic_tokens
            and tuple(
                _TOKEN_RE.findall(
                    str(
                        strong_matches[0].get("title")
                        or strong_matches[0].get("path")
                        or ""
                    ).lower()
                )
            )
            != topic_tokens
        )
        if (
            gate_for_disambig_render
            or gate_for_lone_twin
            or gate_for_lone_extends_topic
        ):
            canonical = self._promote_topic_via_title_index(zim_file_path, topic)
            if canonical is not None:
                canonical_path = canonical.get("path", "")
                present_paths = {
                    str(r.get("path", ""))
                    for r in strong_matches
                    if isinstance(r, dict)
                }
                if canonical_path and canonical_path not in present_paths:
                    canonical_row: Dict[str, Any] = {
                        "path": canonical_path,
                        "title": canonical.get("title") or top_title,
                        "snippet": CANONICAL_TITLE_MATCH_SNIPPET,
                    }
                    # ``SearchHit`` is a TypedDict; cast satisfies
                    # the type-checker since the synthetic row carries
                    # only the keys downstream consumers actually read.
                    strong_matches = cast(Any, [canonical_row, *strong_matches])
        # v3.3.1 field report (fid 71): this list is what the caller is
        # offered, so a scraper artefact leading it is a wrong ANSWER rather
        # than a bad row on a page. Whether a chooser is rendered does not
        # depend on order, but when several rows title-match the topic the
        # auto-pick takes the first, so a real article now wins over an
        # artefact twin. Demoted last, after the canonical
        # prepend: a real canonical keeps its lead because the partition is
        # stable, and a canonical that is itself an artefact — an image stub
        # offered as "(canonical title match)" — sinks with the rest. ``topic``
        # is what these rows were searched for (and cached under), so the hub
        # of "asthma in spanish" is offered where the archive ranked it.
        return demote_crawl_artefacts(strong_matches, query=topic)

    def _auto_pick_or_render_disambiguation(
        self,
        topic: str,
        zim_file_path: str,
        strong_matches: List[Dict[str, Any]],
        top_path: str,
        top_title: str,
        params: Dict[str, Any],
    ) -> Union[str, _TellMeAboutPick]:
        """Auto-pick the canonical article over its disambig twin /
        extends-topic siblings, or render the disambiguation page when the
        topic is genuinely ambiguous.

        Returns the rendered disambiguation ``str`` when ≥2 strong matches
        remain with no canonical pick, else a :class:`_TellMeAboutPick`
        continue-state with the resolved path/title and footer-hint paths.
        """
        # A11 C1 + Opp1: when the disambig set contains exactly the
        # ``Foo`` article AND its ``Foo (disambiguation)`` twin, the
        # caller almost always wants the canonical ``Foo``. Drop the
        # disambig-suffixed twin from the strong-match list (it
        # remains discoverable via the "may also refer to" hint we
        # append in the canonical's footer below).
        canonical_match = self._auto_pick_canonical_over_disambig_twin(
            topic, cast(List[Dict[str, Any]], strong_matches)
        )
        # A11 post-a11 C1 (sibling rule): if the strong-match set is
        # ``[canonical-with-topic-tokens, ..._extends-topic-only]`` —
        # i.e. one entry whose title equals the topic exactly AND zero
        # disambig twins AND zero other token-equality matches — pick
        # the canonical and surface the others as a "may also refer
        # to" hint. Without this, ``tell me about France`` (after the
        # gate change above prepends the canonical) would render a
        # 2-way fork between ``France`` and the football team article.
        # Apollo / Mercury / Java / DNA are unaffected — those have
        # multiple token-equality matches (e.g. ``Apollo`` AND
        # ``Apollo (disambiguation)``), so this rule sees more than
        # one canonical and returns None to let the disambig render.
        if canonical_match is None:
            named = self._without_shorter_names(
                topic, cast(List[Dict[str, Any]], strong_matches)
            )
            if len(named) == 1 < len(strong_matches):
                canonical_match = named[0]
            strong_matches = named
        if canonical_match is None:
            canonical_match = self._auto_pick_canonical_over_extends_topic(
                topic, cast(List[Dict[str, Any]], strong_matches)
            )
        disambig_twin_path: Optional[str] = None
        related_extends_paths: List[str] = []
        if canonical_match is not None:
            canonical_path = str(canonical_match.get("path") or "")
            top_path = canonical_match["path"]
            top_title = canonical_match.get("title") or top_title
            # A11 F8 / Opp5: record the disambig twin path so we can
            # surface it as a footer hint on the returned article body.
            # The caller still learns the disambiguation exists even
            # though we auto-picked the canonical.
            for m in strong_matches:
                if isinstance(m, dict) and self._is_disambig_twin_path(
                    str(m.get("path") or "")
                ):
                    disambig_twin_path = str(m["path"])
                    break
            # A16 post-a16 D4: when the strong-match scan didn't see a
            # disambig twin, explicitly probe ``<canonical>_(disambiguation)``
            # via the title index. The pre-a16 code relied entirely on
            # the search engine surfacing the twin in its top hits, but
            # for canonicals with many prefix-sibling sub-articles (Sun
            # / Sun_Ra_..., Apollo_11 / Apollo_11_anniversaries, Java /
            # Java_Community_Process) the search engine ranks the
            # sub-articles higher than the disambig page (the disambig
            # title carries the extra ``(disambiguation)`` token which
            # hurts its fuzzy score against the bare topic). The miss
            # then routed the footer to ``May also refer to: <sub-
            # article>`` wording that mis-frames sub-articles as
            # alternative meanings. A direct title-index probe is one
            # in-memory hit per resolve and short-circuits the
            # mis-framing.
            if disambig_twin_path is None:
                disambig_twin_path = self._probe_disambig_twin(
                    zim_file_path, canonical_path
                )
            # A11 post-a11 C1: when the auto-pick is the
            # canonical-over-extends-topic case (Apollo 11 over
            # anniversaries / lunar / goodwill, France over the
            # football article), surface the other strong matches as a
            # short "may also refer to" hint so the caller can still
            # reach the variants without paying a follow-up search call.
            for m in strong_matches:
                if not isinstance(m, dict):
                    continue
                m_path = str(m.get("path") or "")
                if m_path and m_path != canonical_path:
                    if not self._is_disambig_twin_path(m_path):
                        related_extends_paths.append(m_path)
        elif len(strong_matches) >= 2:
            self._track("disambiguation_returned")
            # Post-b1 P2-D1: pass the pre-rewrite original-case query
            # so the disambig heading echoes the caller's casing
            # instead of Rule 1's lowercased topic.
            disambig_original = (
                params.get("_pre_rewrite_query") if isinstance(params, dict) else None
            )
            return self._render_disambiguation(
                topic,
                strong_matches,
                original_query=(
                    disambig_original if isinstance(disambig_original, str) else None
                ),
            )
        return _TellMeAboutPick(
            top_path, top_title, disambig_twin_path, related_extends_paths
        )

    def _render_tell_me_about_article(
        self,
        topic: str,
        zim_file_path: str,
        top_path: str,
        top_title: str,
        max_content_length: int,
        search_limit: int,
        options: Dict[str, Any],
        params: Dict[str, Any],
        disambig_twin_path: Optional[str],
        related_extends_paths: List[str],
    ) -> str:
        """Fetch the resolved article body and assemble the final response
        with the disambig-twin / related-extends / soft-connector footers.

        Degrades to plain search when the body can't be fetched, or when
        the body is itself a disambiguation page for a multi-content-token
        topic (the caller wanted a specific article).
        """
        article_body = self._fetch_topic_article_body(
            zim_file_path, top_path, max_content_length, options
        )
        if article_body is None:
            # Article fetch failed — degrade gracefully to plain search.
            return self.zim_operations.search_zim_file(
                zim_file_path, topic, search_limit, 0
            )
        result = (
            f"# {top_title or topic}\n\n"
            f"_Source: `{top_path}`_\n\n"
            f"{article_body}"
        )
        # A15 post-a15: when the resolved article body IS itself a
        # disambiguation page (Mercury, Java, etc. — bare titles that
        # never had a dedicated article and live as disambig at the
        # canonical path), both trailing footers are misleading:
        # ``Note: this topic also has a disambiguation page`` points
        # back at the same content, and ``May also refer to: <one
        # extends-topic sibling>`` names a single random match while
        # the body itself already enumerates dozens of alternates. The
        # canonical-vs-disambig auto-pick that produced these hints
        # was designed for cases like Berlin (canonical city article,
        # separate Berlin_(disambiguation) twin) — when the auto-pick
        # is the disambig page itself, drop them. Detection re-uses
        # the same pre-H2 ``may refer to`` test the lead-with-TOC cut
        # uses, on the fetched body.
        h2_in_body = self._first_article_h2(article_body)
        pre_h2_in_body = (
            article_body[: h2_in_body.start()].rstrip()
            if h2_in_body
            else article_body.rstrip()
        )
        body_is_disambig_page = self._is_disambig_lead(pre_h2_in_body)
        # Post-b11 Sub-pattern C: when the auto-picked canonical's body
        # IS a disambig page AND the topic has 2+ meaningful (non-stop-
        # word) tokens, the user clearly wanted a specific article (the
        # `Lincoln slavery emancipation` → `Lincoln` disambig case at
        # v2.0.0b11). Fall back to plain BM25 search so the LLM sees
        # the ranked specific articles instead of the disambig list.
        # Single-content-token topics (``tell me about Lincoln``) are
        # the bare-head case and legitimately want the disambig — the
        # ``len >= 2`` floor preserves that. ``has_apostrophe_possessive``
        # bypass: possessive queries (``Lincoln's emancipation``) carry
        # their own intent signal that's already handled by OPP-1 at
        # the promotion layer.
        if body_is_disambig_page and not has_apostrophe_possessive(topic):
            disambig_content_tokens = [
                t
                for t in _TAIL_TOKEN_RE.findall(topic.lower())
                if t not in _DISCRIMINATOR_STOP_WORDS
            ]
            if len(disambig_content_tokens) >= 2:
                return self.zim_operations.search_zim_file(
                    zim_file_path, topic, search_limit, 0
                )
        if disambig_twin_path and not body_is_disambig_page:
            result = result + (
                f"\n\n_Note: this topic also has a disambiguation page — "
                f"see `get article {disambig_twin_path}` for alternate "
                f"meanings._"
            )
        if related_extends_paths and not body_is_disambig_page:
            # A11 post-a11 C1: cap the hint at the first 4 alternates
            # so the footer stays small even on hub topics that
            # generated a long extends-list.
            preview = ", ".join(f"`{p}`" for p in related_extends_paths[:4])
            extra = (
                f" (+{len(related_extends_paths) - 4} more)"
                if len(related_extends_paths) > 4
                else ""
            )
            result = result + (
                f"\n\n_May also refer to: {preview}{extra} — "
                f"use `tell me about <full title>` to fetch any of these._"
            )
        # A16 post-a16 D1 (pass-2): soft-connector ambiguity footer.
        # When the user's topic carried an ambiguous connector
        # (``Berlin and Paris`` / ``Tokyo, Osaka`` / ``Brad & Angelina``
        # / ``TCP/IP``) and the returned article only includes one of
        # the halves, surface a footer so the caller knows what was
        # picked vs. dropped. Suppressed when the returned title
        # already contains both halves (``Romeo and Juliet`` is one
        # article whose title spans the connector — no footer needed).
        # Post-b1 P1-D2: thread the original-case query through so the
        # footer echoes entity names in the caller's casing.
        original_query = (
            params.get("_pre_rewrite_query") if isinstance(params, dict) else None
        )
        soft_footer = self._soft_connector_footer(
            topic,
            top_title,
            zim_file_path=zim_file_path,
            top_path=top_path,
            original_query=original_query if isinstance(original_query, str) else None,
        )
        if soft_footer:
            result = result + soft_footer
        return result

    def _fetch_topic_article_body(
        self,
        zim_file_path: str,
        top_path: str,
        max_content_length: int,
        options: Dict[str, Any],
    ) -> Optional[str]:
        """Fetch the article body for the resolved tell_me_about top hit.

        Returns the body string on success, or ``None`` when the backend
        raises and the caller should degrade to plain search.

        DD2 (beta, second pass): threads ``options["content_offset"]``
        through so long-article pagination works under ``tell me
        about``. When ``content_offset == 0`` AND ``compact=True``,
        apply the lead-with-TOC cut so the response stays scoped to
        the lead + section list (the small-model sweet spot). Skip
        the cut when paging mid-article — the "lead section" concept
        doesn't apply, and the H2-boundary cut would truncate the
        requested page at the next heading.
        """
        content_offset = self._coerce_content_offset(options.get("content_offset"))
        try:
            body = self.zim_operations.get_zim_entry(
                zim_file_path,
                top_path,
                max_content_length,
                content_offset,
                compact=options.get("compact", False),
            )
        except Exception as e:
            logger.warning(
                "tell_me_about: article fetch failed for %r, falling back to "
                "search: %s",
                top_path,
                e,
            )
            return None
        if options.get("compact", False) and content_offset == 0:
            body = self._lead_with_toc(zim_file_path, top_path, body)
        return body

    @staticmethod
    def _coerce_content_offset(raw: Any) -> int:
        """Cast a caller-supplied ``content_offset`` to a non-negative int.

        Defaults to 0 on any TypeError/ValueError (None, strings, etc.).
        Negative ints are clamped to 0 so a malformed cursor can't
        produce an out-of-range slice downstream.
        """
        try:
            return max(int(raw or 0), 0)
        except (TypeError, ValueError):
            return 0

    def _handle_search_all(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> "Union[str, _HandlerResult, ToolErrorPayload]":
        # The fan-out returns each archive's top hits and has no next page,
        # so an ``offset`` was accepted and dropped — ``offset=300`` answered
        # with page one. Refuse it the way ``zim_search(cross_file=True)``
        # does, naming the single-archive search that does page.
        offset = int(options.get("offset", 0) or 0)
        if offset:
            return tool_error(
                operation="invalid_combination",
                message=(
                    "`search all files for` does not paginate: it returns the "
                    f"top hits from every archive, so `offset` (provided: "
                    f"{offset}) would return the same page. Drop `offset` and "
                    "raise `limit` (up to 50 per archive) for more hits, or "
                    "page one archive with `search for <terms>`, passing its "
                    "`zim_file_path` and the `offset`."
                ),
            )
        # Honour caller-supplied ``limit`` (mapped to ``limit_per_file`` for
        # symmetry with other tools) and fall back to 5 — matching
        # ``search_zim_file``'s explicit ``limit_per_file=5`` default. The
        # fan-out caps ``limit_per_file`` at 50 while ``zim_query`` documents
        # 1..1000, so clamp rather than let 51+ reach the backend's rejection.
        limit, limit_note = self._clamp_intent_limit(
            options.get("limit", 5), cap=50, default=5
        )
        if options.get("compact", False):
            actual_query = params.get("query", query)
            data = self.zim_operations.search_all_data(
                actual_query,
                limit_per_file=limit,
            )
            # ``search all files for X`` is the one phrase the *ambiguous*
            # arm of the no-archive gate actively advertises, so a user who
            # read that recovery advice on a machine with archives and typed
            # the same phrase on an empty one landed here — and got
            # ``"files_available": 0`` with an empty result list, which
            # states the problem and answers nothing. Fanning out across
            # zero archives is the empty case, not a search.
            #
            # Read off the fan-out's own count rather than probing the
            # directories again: the walk has already happened by this
            # point, and a second one would be pure cost on every call,
            # empty or not. ``== 0`` and not falsiness, because a payload
            # that omits the key entirely has not told us the directories
            # are empty and must not be answered as though it had.
            if data.get("files_available") == 0:
                return self._nothing_to_search_response()
            # Phase D sub-D-1: cross-encoder rerank across all archives.
            # Hits are flattened into a single candidate list (tagged with
            # their source archive index so they can be redistributed after
            # reranking), reranked in one batch, then grouped back into the
            # per-archive structure that ``render_search_all`` expects. Each
            # archive keeps every hit its ``limit`` asked for, reordered.
            per_file: List[Dict[str, Any]] = [
                cast(Dict[str, Any], e) for e in (data.get("results") or [])
            ]
            per_file = self._maybe_rerank_search_all(
                per_file=per_file, query=actual_query
            )

            data = cast(
                SearchAllResponse,
                {**cast(Dict[str, Any], data), "results": per_file},
            )
            body = compact_renderers.render_search_all(
                data,
                actual_query,
                tool_mode=self.zim_operations.config.tool_mode,
            )
            # H10: surface the aggregate ``reason`` / ``suggestions`` from
            # _meta so the footer renders structured recovery hints in
            # the no-hit aggregate case. Without this, the legacy
            # markdown path swallowed both signals.
            meta_obj = data.get("_meta") if isinstance(data, dict) else None
            reason = meta_obj.get("reason") if isinstance(meta_obj, dict) else None
            suggestions = (
                meta_obj.get("suggestions") if isinstance(meta_obj, dict) else None
            )
            # All-archives-failed signal (Op4): if every per-file entry
            # carries an error, flag with ``archive_unavailable`` so the
            # caller knows the issue is structural, not query-shape.
            if per_file and all(
                isinstance(e, dict) and e.get("error") for e in per_file
            ):
                reason = "archive_unavailable"
            return _HandlerResult(
                body=body + limit_note, reason=reason, suggestions=suggestions
            )
        # Non-compact returns a JSON string, so — as on the links and related
        # legacy paths — the clamp is not appended as prose; each file's
        # ``page_info.limit`` still reports the size actually served.
        legacy = self.zim_operations.search_all(
            params.get("query", query),
            limit_per_file=limit,
        )
        # Same signal, read out of the legacy JSON string variant. This is
        # this server's own envelope (``search_all`` is a ``json.dumps`` of
        # ``search_all_data``), and ``files_available`` appears once, at the
        # top level, so the scan is unambiguous — and, unlike re-listing the
        # directories, it touches no filesystem.
        if _NO_ARCHIVES_AVAILABLE_RE.search(legacy):
            return self._nothing_to_search_response()
        return legacy

    def _nothing_to_search_response(self) -> _HandlerResult:
        """What ``search all files`` says when there is nothing to fan out over."""
        return _server_advice(
            "**No ZIM Archives Loaded**\n\n"
            "There is nothing to search across — the allowed directories "
            "contain no `.zim` files.\n\n"
            f"{acquisition_hint_markdown()}"
        )

    def _handle_walk_namespace(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, "_HandlerResult", ToolErrorPayload]:
        # A15 post-a15 P4-D3: ``walk namespace`` with a malformed
        # argument (multi-char ``AB``, digit ``1``, special ``_``, or
        # missing entirely) previously fell through to
        # ``params.get("namespace", "C")`` and silently walked C —
        # giving the caller no signal that their input was rejected.
        # Mirror the missing-arg shape ``_handle_find_by_title`` /
        # ``_handle_links`` / ``_handle_suggestions`` use so the error
        # surface is consistent across the simple-mode tools.
        namespace = params.get("namespace")
        if not namespace:
            return (
                "**Missing or Invalid Namespace**\n\n"
                "**Issue**: `walk namespace` needs a single "
                "namespace letter (A, C, M, W, etc.; case-insensitive).\n"
                "**Examples**:\n"
                "- `walk namespace C` — main content entries\n"
                "- `walk namespace M` — archive metadata\n"
                "- `walk namespace W` — well-known entries"
            )
        # Post-a18 P1-D4 (defence-in-depth): walk's own handler
        # rejects cursors issued by other tools (browse / search /
        # links) for the same reason ``_handle_browse`` does — see
        # the comment there.
        tool_mismatch = self._cursor_tool_mismatch(options, "walk_namespace")
        if tool_mismatch is not None:
            return tool_mismatch
        # P3-D7: cursor's namespace must match the request's namespace.
        # See _decode_cursor for the stash; the legacy ``ai`` / ``q``
        # mismatch checks already follow this shape.
        mismatch = self._cursor_ns_mismatch(options, namespace)
        if mismatch is not None:
            return mismatch
        # ``offset`` semantically maps to ``scan_at`` here — a resume
        # entry id, not pagination skip — but it's the only
        # general-purpose passthrough channel so we honour it. v2 walk
        # takes the decoded cursor-state dict directly so callers don't
        # have to round-trip through base64.
        offset = int(options.get("offset", 0) or 0)
        limit = options.get("limit", 200)
        # Post-a17 P1-D3: include the cursor's original ``ai`` field
        # when it was stashed by the dispatcher (see _decode_cursor at
        # ~line 295). Without it, ``walk_namespace_data``'s
        # unconditional ``verify_archive_identity`` rejects the
        # synthetic cursor with a misleading "missing archive-identity
        # field" error — even though the user was just round-tripping
        # the cursor the tool itself emitted. ``ns`` is also threaded
        # through so the cursor->namespace check stays meaningful when
        # the handler-level guard (``_cursor_ns_mismatch`` above) is
        # paired with the data-layer guard inside
        # ``walk_namespace_data``.
        cursor_state: Optional[Dict[str, Any]]
        if offset > 0:
            cursor_state = {"scan_at": offset, "l": limit}
            cursor_ai = options.get("_cursor_ai")
            if isinstance(cursor_ai, str) and cursor_ai:
                cursor_state["ai"] = cursor_ai
            else:
                # Plain-offset passthrough: no cursor was decoded, so
                # there's no stashed ``ai`` — but ``walk_namespace_data``
                # unconditionally verifies archive identity for any truthy
                # cursor_state (H16). Synthesize the identity for the
                # resolved path so the documented offset channel isn't
                # rejected with a misleading "missing archive-identity
                # field" error for a cursor the caller never passed.
                validated = self.zim_operations.path_validator.validate_path(
                    zim_file_path
                )
                validated = self.zim_operations.path_validator.validate_zim_file(
                    validated
                )
                cursor_state["ai"] = archive_identity(validated)
            cursor_ns = options.get("_cursor_ns")
            if isinstance(cursor_ns, str) and cursor_ns:
                cursor_state["ns"] = cursor_ns
        else:
            cursor_state = None
        try:
            if options.get("compact", False):
                data = self.zim_operations.walk_namespace_data(
                    zim_file_path,
                    namespace,
                    cursor_state=cursor_state,
                    limit=limit,
                )
                # v3.3.1 field report (fid 52). ``walk_namespace_data``
                # already stamps ``_meta.reason`` — the same
                # ``bad_namespace`` code ``browse`` uses, which
                # ``meta.format_footer`` already has mode-aware recovery
                # prose for. The compact renderer produces markdown and
                # drops ``_meta``, so returning its string bare threw the
                # verdict away and ``walk namespace Q`` rendered as
                # "no entries" — indistinguishable from a namespace that
                # exists and is empty. Same defect shape as the
                # ``low_relevance`` drop on the search path: the plumbing
                # was there, the has-results branch just never used it.
                return _carry_reason(
                    compact_renderers.render_walk_namespace(data), data
                )
            return self.zim_operations.walk_namespace(
                zim_file_path,
                namespace,
                cursor=cursor_state,
                limit=limit,
            )
        except OpenZimMcpArchivePathError:
            raise
        except OpenZimMcpValidationError as e:
            # Same routing as _handle_browse: the walk backend caps limit at
            # 500 while the front door documents 1..1000.
            return self._render_invalid_request(
                namespace, e, "walk namespace", limit_capable=True
            )

    def _handle_find_by_title(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> str:
        title = params.get("title")
        if not title:
            # Bare ``find article titled`` (no name) previously fell back
            # to passing the entire query as the title, which the backend
            # then searched for verbatim — producing an empty result with
            # no signal that the parameter was missing. Return an
            # actionable missing-title error instead, matching the style
            # of the other entry-path-required handlers above.
            return (
                "**Missing Article Title**\n\n"
                "Please specify the title of the article to find.\n"
                "**Examples**:\n"
                "- 'find article titled Photosynthesis'\n"
                "- 'find entry named \"World War II\"'\n"
                "- 'what's the path for Cellular_respiration'\n"
            )
        # M15: namespace-prefixed input like ``M/Title`` is a ZIM path, not a
        # title — the title index stores only titles (``M/Title``'s title is
        # just "Title"), so a path lookup silently returns 0 hits. The redirect
        # must consult the index FIRST and fire only on zero hits. The old
        # version redirected UPFRONT for any ``[A-Z]/...`` shape accepting
        # lowercase, but Sub-D-2 Rule 1 lowercases every query, so it fired for
        # EVERY slash-title before the index was consulted — blocking real
        # lowercase-first titles like ``A/B testing`` / ``I/O scheduling``
        # (arriving as ``a/b testing`` / ``i/o scheduling``) from ever being
        # found, and making the post-lookup branch dead code. Probe the index
        # for slash-shaped titles and redirect only when it returns nothing;
        # otherwise render the real hits. The ≥3-char suffix floor avoids
        # false-positiving genuinely short slash titles (``a/b``).
        #
        # Clamped like the links and related intents: the title data layer
        # caps ``limit`` at 50 while ``zim_query`` documents 1..1000, so 51+
        # raised through to a generic "Error Processing Query" with a
        # traceback logged at ERROR.
        limit, limit_note = self._clamp_intent_limit(
            options.get("limit", 10), cap=50, default=10
        )
        compact = options.get("compact", False)
        looks_like_namespace_path = (
            len(title) >= 4
            and title[0].isascii()
            and title[0].isalpha()
            and title[1] == "/"
            and len(title[2:].strip()) >= 3
        )
        typed_page = None
        if looks_like_namespace_path:
            typed_page = self.zim_operations.find_entry_by_title_data(
                zim_file_path, title, cross_file=False, limit=limit
            )
            results = (
                typed_page.get("results") if isinstance(typed_page, dict) else None
            )
            if not results:
                # Confirmed: a slash-shaped title with no title-index hit is a
                # misrouted namespace path. libzim namespace lookups are
                # case-insensitive, so normalise the suggestion's first char.
                normalized = title[0].upper() + title[1:]
                return (
                    "**Namespace Path, Not a Title**\n\n"
                    f"`{title}` looks like a ZIM namespace path. The title "
                    "index only stores entry titles, so a path lookup "
                    "returns no hits.\n"
                    "**Try one of**:\n"
                    f"- `get article {normalized}` — direct path lookup "
                    "(namespace letters are case-insensitive)\n"
                    f"- `find article titled {title[2:].strip()}` — "
                    "title-only lookup (drops the namespace prefix)\n"
                )
            # Real title that happens to contain '/': render its hits below.
            # The verdict above reads the raw lookup on purpose: promotion
            # can resolve a tail of ``M/Title`` to some unrelated ``Title``.

        # The page ``zim_search(mode='title')`` serves for the same string:
        # rendering the raw lookup skipped its promotion and crawl-artefact
        # demote, so the two surfaces disagreed on the order.
        from .tools.zim_search import resolve_title_page

        data = resolve_title_page(
            self.zim_operations, zim_file_path, title, limit=limit, raw=typed_page
        )
        if compact:
            return compact_renderers.render_find_by_title(data, title) + limit_note
        # Non-compact returns a JSON string; appending the prose note would
        # make it unparseable, so the clamp is surfaced only on the markdown
        # (compact) rendering, as on the related intent.
        return _json(data)

    def _handle_inbound_links(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, ToolErrorPayload]:
        """Answer "what links HERE" from the link-graph sidecar.

        v3.3.1 field report: simple mode had no inbound concept at all. Every
        inbound phrasing ("what links to X", "backlinks for X", "which
        articles link to X") fell through to the OUTBOUND ``related`` /
        ``links`` intents and was rendered under a header asserting the
        opposite direction — so the answer was confidently wrong rather than
        missing. ``zim_links(direction="inbound")`` already read the
        ``.linkgraph.sqlite`` sidecar that ships beside the archive; this
        routes the natural-language surface at that same backend.
        """
        entry_path = params.get("entry_path")
        if not entry_path:
            return (
                "**Missing Article**\n\n"
                "Please specify which article to find inbound links for.\n"
                "**Examples**:\n"
                "- 'what links to Photosynthesis'\n"
                "- 'backlinks for Cellular_respiration'\n"
            )
        # Same title-resolution step ``_handle_related`` uses: the parser
        # hands over the user's phrasing, and entry paths store spaces as
        # underscores.
        promoted = find_title_match(
            self.zim_operations, zim_file_path, entry_path, min_score=0.8
        )
        if promoted is not None and promoted.get("path"):
            entry_path = promoted["path"]
        limit, limit_note = self._clamp_intent_limit(
            options.get("limit", 10), cap=100, default=10
        )
        try:
            data = self.zim_operations.get_inbound_links_data(
                zim_file_path,
                entry_path,
                limit=limit,
                offset=int(options.get("offset", 0) or 0),
            )
            return compact_renderers.render_inbound_links(data, entry_path) + limit_note
        except LinkGraphUnavailable as e:
            # The sidecar is the only source for this direction. Say so, and
            # name the exact command that builds it — the advanced tool's
            # equivalent error already does.
            return (
                f"**Inbound links unavailable for `{entry_path}`**\n\n"
                f"{sanitize_context_for_error(str(e))}\n\n"
                "Inbound links need a link-graph sidecar built beside the "
                "archive. An operator can create it with "
                "`openzim-mcp build link-graph <archive.zim>`.\n"
            )
        except OpenZimMcpArchivePathError:
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(
                entry_path, e, "inbound links to", limit_capable=True
            )
        except Exception as e:
            err = sanitize_context_for_error(str(e))
            return (
                f"**Article not found: `{entry_path}`**\n\n"
                f"{err}\n\n"
                "**Try one of these to recover:**\n"
                f"- `suggestions for {entry_path[:40]}` — autocomplete "
                "to catch typos / partial names\n"
                f"- `find article titled {entry_path}` — title-index "
                "lookup with fuzzy fallback\n"
            )

    def _handle_related(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, ToolErrorPayload]:
        entry_path = params.get("entry_path")
        if not entry_path:
            # An empty entry_path used to be passed straight to the
            # backend, which returned ``"Entry not found: ''"`` inside a
            # JSON envelope — useless for a small LLM trying to recover.
            # Return an actionable missing-article error instead.
            return (
                "**Missing Article**\n\n"
                "Please specify which article to find related entries "
                "for.\n"
                "**Examples**:\n"
                "- 'articles related to Photosynthesis'\n"
                "- 'what links to \"Climate change\"'\n"
                "- 'links from Cellular_respiration'\n"
            )
        # D2 (beta): the intent parser hands us the topic verbatim from
        # the user's phrasing (``articles related to United States`` →
        # ``United States``), but the underlying entry path stores
        # spaces as underscores (``United_States``). Without a title
        # resolution step the backend hits ``Cannot find entry`` and
        # returns a useless error, even though ``tell me about United
        # States`` would have resolved correctly via the same title
        # promotion that ``_handle_tell_me_about`` already uses. Probe
        # the title index for the topic-as-title FIRST; fall through to
        # the literal path only when no canonical match exists so a
        # caller passing the exact path (``Cellular_respiration``)
        # still gets a direct lookup. ``min_score=0.8`` so common
        # typos route here too (``articles related to Photosythesis``
        # → ``Photosynthesis``).
        promoted = find_title_match(
            self.zim_operations, zim_file_path, entry_path, min_score=0.8
        )
        if promoted is not None and promoted.get("path"):
            entry_path = promoted["path"]
        limit, limit_note = self._clamp_intent_limit(
            options.get("limit", 10), cap=100, default=10
        )
        try:
            if options.get("compact", False):
                data = self.zim_operations.get_related_articles_data(
                    zim_file_path,
                    entry_path,
                    limit=limit,
                )
                return compact_renderers.render_related(data, entry_path) + limit_note
            # Non-compact returns a JSON string; appending the prose note
            # would make it unparseable, so the clamp is surfaced only on
            # the markdown (compact) rendering.
            return self.zim_operations.get_related_articles(
                zim_file_path,
                entry_path,
                limit=limit,
            )
        except OpenZimMcpArchivePathError:
            # Archive-level failure (missing file, not a ZIM, unresolvable):
            # nothing about the *arguments* is wrong. Let it reach
            # ``handle_zim_query``'s catch-all, which already owns the right
            # envelope — it lists the archives that really are loaded.
            raise
        except OpenZimMcpValidationError as e:
            return self._render_invalid_request(
                entry_path, e, "articles related to", limit_capable=True
            )
        except Exception as e:
            # A11 F3 (post-a10): when the entry path doesn't exist
            # (``articles related to NotARealArticle123``), the
            # backend raised ``"Cannot find entry"`` and the surface
            # returned a one-line raw error with no recovery hint.
            # Wrap with a structured guidance message pointing to
            # ``suggestions for`` / ``find article titled`` so a
            # small LLM has a concrete next step.
            err = sanitize_context_for_error(str(e))
            # Post-v2.0.5 D-P sibling: mirror the recovery shape from
            # ``_render_not_found_recovery``; ``tell me about`` is a
            # distinct recovery (title-index + RAG fallback) from the
            # pure ``find article titled X`` path.
            return (
                f"**Article not found: `{entry_path}`**\n\n"
                f"{err}\n\n"
                "**Try one of these to recover:**\n"
                f"- `suggestions for {entry_path[:40]}` — autocomplete "
                "to catch typos / partial names\n"
                f"- `find article titled {entry_path}` — title-index "
                "lookup with fuzzy fallback\n"
                f"- `search for {entry_path}` — full-text search\n"
                f"- `tell me about {entry_path}` — fuzzy title-index "
                "lookup with RAG fallback when no exact title matches\n"
            )

    def _handle_get_zim_entries(
        self,
        query: str,
        zim_file_path: str,
        params: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Union[str, _HandlerResult]:
        entry_paths = params.get("entries") or []
        if not entry_paths:
            # D50: teach both path shapes. zimit / warc2zim archives
            # store domain-shaped paths, and that is what every other
            # response's ``Path:`` line prints for them — pasting those
            # back must work, and the example must show the shape the
            # loaded archive actually uses.
            return _server_advice(
                "**Missing Entry Paths**\n\n"
                "I couldn't extract entry paths from your query. "
                "Paste the `Path:` values other responses print, e.g., "
                "'fetch entries C/Photosynthesis C/Cell_biology' or "
                "'get articles medlineplus.gov/measles.html, "
                "medlineplus.gov/rubella.html'."
            )
        entries = [
            {"zim_file_path": zim_file_path, "entry_path": p} for p in entry_paths
        ]
        return self.zim_operations.get_entries(
            entries,
            options.get("max_content_length"),
            compact=options.get("compact", False),
        )

    _INTENT_HANDLERS = {
        "metadata": _handle_metadata,
        "main_page": _handle_main_page,
        "list_namespaces": _handle_list_namespaces,
        "browse": _handle_browse,
        "structure": _handle_structure,
        "toc": _handle_toc,
        "summary": _handle_summary,
        "links": _handle_links,
        "binary": _handle_binary,
        "suggestions": _handle_suggestions,
        "filtered_search": _handle_filtered_search,
        "get_article": _handle_get_article,
        "search": _handle_search,
        "search_all": _handle_search_all,
        "tell_me_about": _handle_tell_me_about,
        "walk_namespace": _handle_walk_namespace,
        "find_by_title": _handle_find_by_title,
        "related": _handle_related,
        "inbound_links": _handle_inbound_links,
        "get_zim_entries": _handle_get_zim_entries,
        "get_section": _handle_get_section,
    }

    def _synthesize_config(self, top_n: Optional[int]) -> Any:
        """The configured synthesize tunables, with ``limit`` applied.

        v3.3.1 field report (fid 130): ``limit`` was validated by the tool
        and then never reached the pipeline, so ``limit=50`` and
        ``limit=1000`` produced byte-identical payloads. ``top_n`` is the
        pipeline's own count of cited passages, which is what a caller
        asking for a different number of results means here.

        The tool layer refuses anything above the field's own ceiling
        before this is reached, so no clamp is applied — a value that
        arrives here is one the model can serve. ``None`` leaves the
        configured default alone.
        """
        base = self.zim_operations.config.synthesize
        if top_n is None:
            return base
        return base.model_copy(update={"top_n": top_n})

    def _handle_synthesize_query(
        self,
        query: str,
        zim_file_path: Optional[str],
        *,
        compact: bool = False,
        top_n: Optional[int] = None,
    ) -> Union[SynthesizeResponse, ToolErrorPayload]:
        """Phase C: dispatch query to the synthesize pipeline.

        Opens archives using ExitStack (clean lifecycle, no leaks), calls
        synthesize_query, and returns a SynthesizeResponse or ToolErrorPayload.

        Archive resolution:
          - If zim_file_path is provided, validate and open that single archive.
          - Otherwise, discover all ZIM files via list_zim_files_data() and
            open all of them (multi-archive RRF fusion path).

        search_handler is self.zim_operations — ZimOperations has search_top_k
        directly, satisfying the synthesize pipeline's duck-typed interface.

        D5 fix: strip natural-language interrogative prefixes ("tell me
        about", "who is", "what are", …) before handing the query to
        the search stage. Without the strip, ``synthesize=True`` with
        query ``"tell me about Berlin"`` BM25-matched on the words
        "tell" + "me" + "about" + "Berlin" and returned songs by Irving
        Berlin / Nat King Cole albums / Hans Abrahamsen pieces.
        Re-using ``IntentParser`` keeps prefix detection in one place
        and benefits from the existing test coverage.
        """
        from openzim_mcp.synthesize import synthesize_query

        early = self._synthesize_reject_meta_or_chained(query)
        if early is not None:
            return early

        intent, params = self._synthesize_parse_intent(query, zim_file_path)

        structural = self._synthesize_reject_structural_intent(intent)
        if structural is not None:
            return structural

        invalid = self._synthesize_validate_parsed_intent(intent, params, query)
        if invalid is not None:
            return invalid

        multi_entity = self._synthesize_reject_multi_entity_chain(
            intent, params, zim_file_path
        )
        if multi_entity is not None:
            return multi_entity

        search_query = self._synthesize_build_search_query(query, intent, params)

        resolved = self._synthesize_resolve_archive_paths(zim_file_path)
        if isinstance(resolved, dict):
            return resolved
        archives_to_open = resolved

        with ExitStack() as stack:
            archives: list = []
            # v3.3.1 field report (fid 4): an archive that fails to open was
            # dropped with a stderr line and nothing else. The briefing then
            # claimed coverage — ``archives_searched`` lists the survivors —
            # that the caller had no way to audit, on a surface whose whole
            # selling point is answering across EVERY archive. ``search_all``
            # has always reported its per-file errors; this is the same
            # promise on the path that makes the stronger claim.
            failed: List[Dict[str, str]] = []
            for vp in archives_to_open:
                try:
                    archive = stack.enter_context(_zim_ops_mod.zim_archive(vp))
                    archives.append((archive, vp))
                except Exception as e:
                    logger.warning(
                        "Could not open archive %s for synthesize: %s", vp, e
                    )
                    # The open error embeds the absolute archive path; the
                    # client gets it redacted to the filename, as every other
                    # diagnostic does. The log line above keeps the real one.
                    failed.append(
                        {
                            "archive": Path(str(vp)).stem,
                            "error": sanitize_context_for_error(str(e)),
                        }
                    )
                    continue

            if not archives:
                return tool_error(
                    operation="no_archives_available",
                    message="No ZIM archives could be opened for synthesize.",
                )

            response = synthesize_query(
                search_query,
                archives=archives,
                search_handler=self.zim_operations,
                cache=self.zim_operations.cache,
                content_processor=self.zim_operations.content_processor,
                config=self._synthesize_config(top_n),
                # Phase D sub-D-1: pass the reranker config so the
                # synthesize pipeline can rerank passage candidates
                # before section attribution. Passage ordering pays
                # off most here — this is the deepest content-
                # fragment-query surface.
                reranker_config=self.zim_operations.config.ml.reranker,
                # The original natural-language query goes in the
                # response so callers can correlate the synthesized
                # answer with what they actually asked. Without this,
                # ``query`` echoes back the BM25-stripped form which
                # is harder to recognize.
                original_query=query,
                # In compact mode, suppress the answer/passage text
                # duplication (D8) and strip Wikipedia's markdown
                # link soup (Op4). Verbose mode keeps both for callers
                # that want full passage shape for downstream
                # processing.
                omit_passage_text=compact,
                strip_links=compact,
            )
            if failed:
                # Present only when something failed: a key that is always
                # there is one a reader stops looking at, and its absence
                # is the "every archive was searched" signal.
                #
                # No ``remeasure``: synthesize's ``_meta`` measures the
                # answer, not the envelope (see ``synthesize_query``), and
                # this key leaves the answer untouched. Re-measuring switched
                # ``chars`` to the whole JSON payload on exactly the responses
                # that carry a failure — 5,267 became 8,265 for one answer.
                response["archives_failed"] = failed
            return response

    def _synthesize_reject_meta_or_chained(
        self, query: str
    ) -> Optional[ToolErrorPayload]:
        """Fire the meta-only / chained-intent front-door guards, returning
        a ``tool_error`` envelope to short-circuit or ``None`` to continue.
        """
        # Post-v2.0.4 D-I: mirror the meta-only / chained-intent guards
        # the non-synthesize path fires at handle_zim_query lines 693
        # and 710. Pre-fix the synthesize early-exit at line 626 skipped
        # both: ``try again`` BM25-searched and returned Aaliyah's "Try
        # Again" song; ``tell me about Berlin then list namespaces``
        # silently RAG-searched the literal verb chain and returned
        # Namespace + War articles instead of rejecting the chain.
        # Same shape as the post-v2.0.0 D-G fix — return a structured
        # tool_error envelope (synthesize's native error shape) with
        # the full markdown guidance from the simple-mode helpers so
        # callers get the same actionable recovery info.
        if self._is_meta_only_query(query):
            self._track("meta_only_guidance")
            return tool_error(
                operation="meta_only_guidance",
                message=self._meta_query_guidance(),
            )
        chained_warning = self._chained_intent_guidance(query)
        if chained_warning is not None:
            self._track("chained_intent_rejected")
            return tool_error(
                operation="chained_intent_rejected",
                message=chained_warning,
            )
        return None

    def _synthesize_parse_intent(
        self, query: str, zim_file_path: Optional[str]
    ) -> tuple[str, Any]:
        """Build the query-rewrite title probe and parse the query into an
        ``(intent, params)`` pair, defaulting to ``("search", {})`` when
        the parser raises.
        """
        # D5: distill the user's natural-language query down to the
        # topic (or actual search terms) BEFORE handing it to BM25.
        # The intent parser already knows how to pull "Berlin" out of
        # "tell me about Berlin" / "who is Berlin" / "describe Berlin".
        # Fall back to the raw query when the parser doesn't classify
        # it as a topic ask — for plain ``search`` intents (the user
        # typed "berlin wall" directly), the raw query IS the search
        # query.
        # Sub-D-2: build the title probe + emit per-rule query-rewrite
        # telemetry (shared with handle_zim_query's simple branch). The
        # probe returns None when no archive is in scope; rules 2 and 3
        # degrade gracefully.
        title_probe = self._run_query_rewrite_probes(query, zim_file_path)

        try:
            intent, params, _confidence = self.intent_parser.parse_intent(
                query,
                title_probe=title_probe,
                query_rewrite_enabled=self.zim_operations.config.query_rewrite.enabled,
            )
        except Exception as e:  # pragma: no cover — defensive
            logger.debug("intent_parser failed in synthesize prelude: %s", e)
            intent, params = "search", {}
        return intent, params

    def _synthesize_validate_parsed_intent(
        self, intent: str, params: Any, query: str
    ) -> Optional[ToolErrorPayload]:
        """Empty-topic / empty-search-tail guards mirroring the
        non-synthesize path; returns a ``tool_error`` envelope or ``None``.
        """
        # Post-v2.0.0 D-G: mirror the empty-topic / empty-search guards
        # the non-synthesize path fires at simple_tools.py:836-887.
        # Pre-fix, ``tell me about `` (trailing whitespace, empty topic)
        # with synthesize=True silently searched the literal verb prefix
        # "tell me about" via BM25 and returned title-prefix matches
        # (``Tell_Me_About_Tomorrow``, ``Tell_Me_About_Your_Day_Today``).
        # Same shape for ``tell me about ?`` (punctuation-only) and
        # ``tell me about ""`` (D-E quoted-empty on the synthesize path).
        # Return a structured tool_error envelope — synthesize's native
        # error shape — rather than the markdown the non-synthesize path
        # emits, since the synthesize return type is already
        # ``Union[SynthesizeResponse, ToolErrorPayload]``.
        if intent == "tell_me_about" and isinstance(params, dict):
            _topic_check = (params.get("topic") or "").strip()
            if not _topic_check:
                return tool_error(
                    operation="topic_required",
                    message=(
                        "`tell me about` needs a non-empty topic to look up. "
                        "Examples: `tell me about Photosynthesis`, "
                        "`who is Albert Einstein`, `describe DNA`."
                    ),
                )
        elif intent == "search" and isinstance(params, dict):
            # Mirror the non-synthesize empty-search check at line ~869:
            # ``_extract_search`` falls back to the whole query when no
            # tail follows ``search for``, so ``params["query"]`` for
            # ``search for `` is the full literal "search for " — which
            # ``.strip()`` reduces to "search for", non-empty. Use
            # ``_search_query_tail`` which peels the verb prefix and
            # returns "" when no terms follow.
            #
            # Normalize with the SAME strips parse_intent applies, in the same
            # order, BEFORE splitting the tail — otherwise an emptiness
            # introduced by the param-leak strip (``search for query=biology``
            # -> ``search for``) is invisible here and ``_extract_search``
            # captures the verb-connector "for" as the search term.
            _normalized = IntentParser._strip_trailing_politeness(
                IntentParser._strip_param_leaks(query)
            )
            _search_tail = self._search_query_tail(_normalized)
            if _search_tail is not None:
                _search_tail = IntentParser._strip_trailing_politeness(
                    _search_tail
                ).strip()
            if _search_tail is not None and not _search_tail:
                return tool_error(
                    operation="search_terms_required",
                    message=(
                        "`search for` needs at least one search term. "
                        'Examples: `search for "quantum mechanics"`, '
                        "`search for Berlin in namespace C`."
                    ),
                )
        return None

    def _synthesize_reject_multi_entity_chain(
        self, intent: str, params: Any, zim_file_path: Optional[str]
    ) -> Optional[ToolErrorPayload]:
        """Resolve a best-effort archive path and run the multi-entity
        chain guard; returns a ``tool_error`` envelope or ``None``.

        Skips the guard entirely when no archive path is resolvable, so
        canonical multi-entity titles aren't false-rejected without a
        title index to probe.
        """
        # Post-v2.0.4 D-I: mirror the multi-entity chain rejection the
        # non-synthesize path fires at handle_zim_query line 960.
        # Pre-fix, ``tell me about Berlin and Munich and Cologne`` with
        # synthesize=True silently RAG-searched the literal three-entity
        # chain and returned Cologne plus unrelated articles — Berlin
        # and Munich data dropped on the floor. ``_multi_entity_chain_
        # guidance`` requires a real archive path to probe the title
        # index (so canonical multi-entity titles like ``Earth, Wind &
        # Fire`` aren't false-rejected). Resolve best-effort: use the
        # explicit zim_file_path if given, else pick the first
        # available archive. When no archive is available skip the
        # probe — the synthesize pipeline will surface a
        # no_archives_available error below anyway.
        multi_probe_path: Optional[str] = zim_file_path
        if not multi_probe_path:
            try:
                _file_entries = self.zim_operations.list_zim_files_data()
                for _entry in _file_entries:
                    _ep = _entry.get("path")
                    if _ep:
                        multi_probe_path = str(_ep)
                        break
            except Exception:
                multi_probe_path = None
        if multi_probe_path:
            multi_entity_warning = self._multi_entity_chain_guidance(
                intent, params, multi_probe_path
            )
            if multi_entity_warning is not None:
                self._track("multi_entity_chain_rejected")
                return tool_error(
                    operation="multi_entity_chain_rejected",
                    message=multi_entity_warning,
                )
        return None

    @staticmethod
    def _synthesize_build_search_query(query: str, intent: str, params: Any) -> str:
        """Derive the BM25 search query from the parsed intent: the
        ``tell_me_about`` topic, the ``search`` extracted query, else the
        raw query (D5 prefix-strip already applied upstream).
        """
        search_query = query
        if intent == "tell_me_about" and isinstance(params, dict):
            topic = params.get("topic")
            if isinstance(topic, str) and topic.strip():
                search_query = topic.strip()
        elif intent == "search" and isinstance(params, dict):
            extracted = params.get("query")
            if isinstance(extracted, str) and extracted.strip():
                search_query = extracted.strip()
        return search_query

    def _synthesize_resolve_archive_paths(
        self, zim_file_path: Optional[str]
    ) -> Union[list[Path], ToolErrorPayload]:
        """Resolve the archive paths to open: validate the single
        ``zim_file_path`` or discover all available archives. Returns the
        list of paths, or a ``tool_error`` envelope (``invalid_path`` /
        ``no_archives_available``).
        """
        # Resolve the set of archive paths to open.
        archives_to_open: list[Path] = []
        if zim_file_path:
            try:
                validated = self.zim_operations.path_validator.validate_path(
                    zim_file_path
                )
                validated = self.zim_operations.path_validator.validate_zim_file(
                    validated
                )
                archives_to_open = [validated]
            except Exception as e:
                return tool_error(
                    operation="invalid_path",
                    message=f"Invalid ZIM file path: {e}",
                )
        else:
            try:
                file_entries = self.zim_operations.list_zim_files_data()
                archives_to_open = [
                    Path(str(entry["path"]))
                    for entry in file_entries
                    if entry.get("path")
                ]
            except Exception as e:
                logger.warning("list_zim_files_data failed in synthesize: %s", e)
                archives_to_open = []

        if not archives_to_open:
            return tool_error(
                operation="no_archives_available",
                message=(
                    "No ZIM archives are available. "
                    "Specify a zim_file_path or configure allowed_directories."
                ),
            )
        return archives_to_open

    def _normalize_zim_file_path(self, candidate: str) -> str:
        """Resolve hallucinated ZIM file paths or fall back to auto-select.

        Returns the (possibly rewritten) path. Resolution policy:

          1. ``candidate`` matches a real ZIM file's full path or basename:
             return the real path. Basename-only matches normalize bare-
             filename hallucinations like ``"wikipedia.zim"`` to whatever
             directory the file actually lives in.

          2. ``candidate`` doesn't match anything AND exactly one ZIM
             file is loaded: auto-select that one. Catches bare-filename
             hallucinations (``"wikipedia.zim"``) and — post-a20 PD2-3
             — also fully-qualified path hallucinations like
             ``/data/wikipedia_en_all_maxi.zim`` (small models routinely
             copy this literally from the tool's own docstring example;
             the real archive is date-suffixed and won't match by
             basename either). In single-archive setups the explicit
             path is functionally redundant — there is no second
             archive to disambiguate against — so silent substitution
             is the right UX and unlocks small-model recovery instead
             of dropping them into a "File does not exist" loop.

          3. ``candidate`` doesn't match anything AND multiple archives
             are loaded: trust the candidate. The backend surfaces a
             clean ``File does not exist`` error which
             ``handle_zim_query``'s catch-all then enriches with the
             list of real archive paths (post-a20 PD2-4). H14's rule
             that "explicit paths must reach the backend" only matters
             when there's genuine ambiguity about which archive the
             caller wanted — single-archive setups have none.
        """
        resolved = self._resolve_zim_path(candidate)
        if resolved is not None:
            if resolved != candidate:
                self._track("zim_path_resolved_by_basename")
                logger.info(
                    f"Resolved hallucinated zim_file_path "
                    f"'{candidate}' to '{resolved}' via basename match."
                )
            return resolved
        auto_selected = self._auto_select_zim_file()
        if auto_selected:
            has_separator = "/" in candidate or "\\" in candidate
            self._track(
                "zim_path_replaced_with_auto_select_separator"
                if has_separator
                else "zim_path_replaced_with_auto_select"
            )
            logger.info(
                f"Discarded hallucinated zim_file_path "
                f"'{candidate}' (no match, single archive loaded); "
                f"auto-selected '{auto_selected}'."
            )
            return auto_selected
        return candidate

    def _resolve_zim_path(self, candidate: str) -> Optional[str]:
        """Try to resolve ``candidate`` to a real ZIM file's full path.

        Returns:
            * ``candidate`` (verbatim) if it matches a real file's path.
            * The matched file's full path if ``candidate``'s basename
              matches a real file's basename in a different directory
              (handles bare-filename hallucinations like
              ``"wikipedia.zim"`` by normalizing to the actual path).
            * Failing that, a case-insensitive basename match. Intent
              extraction lowercases its params (Rule 1), so
              ``metadata for Wikipedia_EN.zim`` arrives here as
              ``wikipedia_en.zim`` and an exact ``==`` never matched a
              mixed-case archive on disk. Name filtering elsewhere is
              already case-insensitive; this makes the resolver agree.
            * ``None`` if no match is found, or if the backend fails.

        Defensive against backend failures: any exception while
        fetching or iterating the ZIM-files listing means we cannot
        verify the path; return ``None`` and let the caller decide how
        to proceed.
        """
        cand = candidate.strip()
        if not cand:
            return None
        cand_basename = Path(cand).name
        cand_basename_ci = cand_basename.lower()
        try:
            files = self.zim_operations.list_zim_files_data()
            basename_match: Optional[str] = None
            ci_basename_match: Optional[str] = None
            for entry in files:
                real_path = str(entry.get("path", ""))
                if not real_path:
                    continue
                if cand == real_path:
                    return real_path
                real_name = Path(real_path).name
                if (
                    basename_match is None
                    and cand_basename
                    and real_name == cand_basename
                ):
                    # Defer returning until we've checked the rest of
                    # the list for an exact-path match. Otherwise an
                    # earlier basename-match would mask a later
                    # exact-path match in the same listing.
                    basename_match = real_path
                elif (
                    ci_basename_match is None
                    and cand_basename_ci
                    and real_name.lower() == cand_basename_ci
                ):
                    # Lowest tier: consulted only when neither an exact path
                    # nor an exact basename matched anywhere in the listing.
                    ci_basename_match = real_path
            return basename_match or ci_basename_match
        except Exception:
            return None

    # D45: ``search <archive> for <terms>``. ``_extract_search`` strips an
    # optional ``for`` only when it sits right after the verb, so the
    # archive name rode into the search terms (``Found ~2239 matches for
    # "medlineplus for diabetes"``) and, with 2+ archives loaded and no
    # path, the no-zim-file gate fired although the query named its
    # target. The leading token must be at least three characters so a
    # stray short word cannot prefix-match an archive; an optional
    # ``archive`` / ``file`` / ``zim`` noun and a ``.zim`` suffix are
    # tolerated because that is how people write archive names.
    _SEARCH_ARCHIVE_HINT_RE = re.compile(
        r"^(?:the\s+)?(?P<hint>[A-Za-z0-9][A-Za-z0-9_.\-]{2,})"
        r"(?:\s+(?:archive|file|zim))?\s+for\s+(?P<terms>\S.*)$",
        re.IGNORECASE | re.DOTALL,
    )

    def _archive_named_in(self, query: str) -> Tuple[str, Optional[str]]:
        """``query`` without "in simple.zim", and the path of that archive.

        Only for the file name of a loaded archive, so what is asked of another
        still says which one was meant.
        """
        named = _IN_AN_ARCHIVE.search(query)
        path = self._resolve_zim_path(named["file"]) if named else None
        if not named or not path:
            return query, None
        rest = " ".join((query[: named.start()], query[named.end() :])).strip()
        rest = without_a_greeting(rest)
        if _ASKS_OF_THE_FILE.fullmatch(rest):
            rest = f"metadata for {named['file']}"
        return (rest, path) if rest else (query, None)

    def _apply_search_archive_hint(
        self, params: Dict[str, Any], *, explicit_path: Optional[str] = None
    ) -> Optional[str]:
        """Resolve a leading ``<archive> for`` in the extracted search terms.

        When the leading token names exactly one loaded archive (exact
        basename, or an unambiguous case-insensitive basename prefix),
        strip it from ``params["query"]`` and return the archive's real
        path. Returns ``None`` — and leaves the terms untouched — when
        the token matches no archive (it is a search term) or more than
        one (the caller must disambiguate, so the gate still fires).

        ``explicit_path`` wins for routing, so a hint naming a DIFFERENT
        archive routes nothing: stripping it there searched the explicit
        archive for truncated terms and echoed the truncation back as if
        the caller had typed it. The token only leaves the terms when it
        names the archive the search will actually run against.
        """
        terms = params.get("query")
        if not isinstance(terms, str):
            return None
        match = self._SEARCH_ARCHIVE_HINT_RE.match(terms.strip())
        if not match:
            return None
        resolved = self._match_archive_by_name(match.group("hint"))
        if resolved is None:
            return None
        if explicit_path:
            routed = self._resolve_zim_path(explicit_path) or explicit_path
            if routed != resolved:
                return None
        params["query"] = match.group("terms").strip()
        self._track("search_archive_hint_resolved")
        return resolved

    def _match_archive_by_name(self, hint: str) -> Optional[str]:
        """Map a bare archive name to exactly one loaded archive path.

        Tries the exact / case-insensitive basename resolver first (so a
        full ``medlineplus.gov_en_all_2025-01.zim`` works), then a
        case-insensitive basename-prefix match on the name without its
        ``.zim`` suffix (``medlineplus`` → ``medlineplus.gov_en_all_…``).
        Two or more prefix hits mean the name is ambiguous: return
        ``None`` rather than guess.
        """
        exact = self._resolve_zim_path(hint)
        if exact is not None:
            return exact
        stem = re.sub(r"\.zim$", "", hint.strip(), flags=re.IGNORECASE).lower()
        if len(stem) < 3:
            return None
        try:
            files = self.zim_operations.list_zim_files_data()
        except Exception:
            return None
        hits: List[str] = []
        for entry in files:
            if not isinstance(entry, dict):
                continue
            real_path = str(entry.get("path", ""))
            if real_path and Path(real_path).name.lower().startswith(stem):
                hits.append(real_path)
        return hits[0] if len(hits) == 1 else None

    def _list_archives(self, options: Dict[str, Any]) -> str:
        """What is loaded: what each archive is, or every detail of its file."""
        if options.get("compact", False):
            described = self._library_described(options)
            if described:
                return described
        return self.zim_operations.list_zim_files()

    def _no_archives_loaded(self) -> bool:
        """True when the allowed directories hold no archive at all.

        Separates the two situations ``_auto_select_zim_file`` collapses
        into one ``None``: *ambiguous* (2+ archives, pick one) and *empty*
        (nothing to pick). A probe that raises is reported as "not empty",
        so an unexpected failure degrades to the pre-existing message
        rather than telling a user with a full library to download one.
        """
        try:
            return not self.zim_operations.list_zim_files_data()
        except Exception as exc:  # noqa: BLE001 — advice must never raise
            logger.debug("Archive-count probe failed: %s", exc)
            return False

    # D-G3: how many archive paths the gate names inline before it stops
    # listing and points at ``list available ZIM files`` for the rest. A
    # Kiwix library of 10-30 archives is the normal end state, and the
    # bullet exists to be COPIED, not read.
    _GATE_INLINE_PATH_LIMIT = 5

    def _loaded_archive_paths(self) -> List[str]:
        """Absolute paths of the loaded archives, or ``[]`` if unknowable.

        Same defensive contract as :meth:`_zim_path_recovery_hint`: a
        backend listing that goes sideways must never block the advice
        path, so every failure degrades to "we don't know" and the caller
        falls back to the raw listing.
        """
        try:
            files = self.zim_operations.list_zim_files_data()
        except Exception as exc:  # noqa: BLE001 — advice must never raise
            logger.debug("Archive-path probe failed: %s", exc)
            return []
        if not isinstance(files, list):
            return []
        paths: List[str] = []
        for entry in files:
            if isinstance(entry, dict):
                p = entry.get("path")
                if isinstance(p, str) and p:
                    paths.append(p)
        return paths

    def _no_zim_file_response(
        self, intent: Optional[str] = None, options: Optional[Dict[str, Any]] = None
    ) -> str:
        """The gate reached when no archive could be selected.

        Post-v2.0.5 D-M: callers hitting the ambiguous-archive gate (2+
        archives loaded, no ``zim_file_path`` arg, intent doesn't
        auto-select) saw only "specify a ZIM file path" with a raw file
        listing — no hint that ``search all files for X`` or
        ``synthesize=True`` would route across all archives without an
        explicit path. Hence the "Try one of these to recover:" block.

        Those recovery steps are nonsense in the *other* case that lands
        here — zero archives loaded — where fanning out across "every
        loaded archive" fans out across nothing. A user whose directory is
        empty (a mistyped path, or the far more common "installed the
        server, never downloaded an archive") was told to specify a path
        that does not exist. Give them the one thing that helps: where an
        archive comes from.

        D-G1/D-G2/D-G3 (real-world sweep): the ambiguous arm now takes the
        parsed ``intent``.

        * ``search all files`` and ``synthesize=True`` are only offered for
          intents that honour them. Every intent in
          ``_NON_SYNTHESIZABLE_INTENTS`` rejects ``synthesize=True`` with an
          ``isError`` payload (:meth:`_synthesize_reject_structural_intent`)
          and re-parses ``search all files for list namespaces`` straight
          back to this same gate, so for those two of the three bullets
          were advice that could not work.
        * The one bullet that always works needed a value the caller had to
          dig out of the JSON blob printed underneath it. Name the real
          paths in the bullet instead.

        Both arms keep the ``**No ZIM File Specified**`` title. The
        ``intent=no_zim_file_specified`` telemetry marker other surfaces key
        on is now appended by ``_finalize_compact_response`` at the call
        site (which also applies the compact budget the early return used to
        skip) rather than hand-rolled here.
        """
        if self._no_archives_loaded():
            return (
                "**No ZIM File Specified**\n\n"
                "No ZIM archives are loaded — the allowed directories "
                "contain no `.zim` files, so there is nothing to search.\n\n"
                f"{acquisition_hint_markdown()}"
            )
        lines = self._library_lines(options or {})
        if lines:
            if intent == "main_page":
                return (
                    f"{self._library_described(options or {})}\n\nFor the front page of one, ask "
                    "`show main page` with `zim_file_path` set to its name."
                )
            return (
                "**No ZIM File Specified**\n\n"
                "This asks about one archive, and more than one is loaded. Ask again "
                f"with `zim_file_path` set to the name of one:\n\n{lines}"
            )
        paths = self._loaded_archive_paths()
        shown = paths[: self._GATE_INLINE_PATH_LIMIT]
        if shown:
            quoted = " or ".join(f"`{p}`" for p in shown)
            more = len(paths) - len(shown)
            path_bullet = f"- Re-send with `zim_file_path` set to one of: {quoted}" + (
                f" (+{more} more — ask for `list available ZIM files`)"
                if more > 0
                else ""
            )
        else:
            path_bullet = (
                "- Pass the `zim_file_path` argument to target a specific archive"
            )
        bullets = [path_bullet]
        if intent not in self._NON_SYNTHESIZABLE_INTENTS:
            bullets.append(
                "- `search all files for <terms>` — fan out across "
                "every loaded archive"
            )
            bullets.append(
                "- `tell me about <topic>` with `synthesize=True` — "
                "auto-open every loaded archive and pick the best hit"
            )
        # The listing block stays (callers rely on seeing which archives
        # are loaded) but drops to one line per archive: the size /
        # modified / readable fields of the raw JSON cannot affect the
        # retry, and this body is re-sent on every gated call in a session.
        if shown:
            listing = "\n".join(f"- `{p}`" for p in shown)
            if len(paths) > len(shown):
                listing += (
                    f"\n- … {len(paths) - len(shown)} more "
                    f"(`list available ZIM files`)"
                )
        else:
            listing = str(self.zim_operations.list_zim_files())
        return (
            "**No ZIM File Specified**\n\n"
            "This server has more than one archive loaded, so the "
            "request needs to name one.\n\n"
            "**Try one of these to recover:**\n"
            + "\n".join(bullets)
            + "\n\n**Available files:**\n"
            + listing
        )

    def _auto_select_zim_file(self) -> Optional[str]:
        """Phase F: thin wrapper delegating to ``topic_preprocessing``.

        See :func:`openzim_mcp.topic_preprocessing.auto_select_zim_file` for
        the 4-arm log envelope (0-files info / 1-file debug / N-files info /
        exception warning). Byte-identical to the pre-extraction implementation
        (proven by the Gate 0a parity diff-test in
        ``tests/dispatch_eval/test_auto_select_extraction_parity.py``).
        """
        from openzim_mcp.topic_preprocessing import auto_select_zim_file

        return auto_select_zim_file(self.zim_operations)
