"""Sending a question that names no archive to the one that fits it best."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from openzim_mcp.library import (
    Fits,
    clear_winner,
    closest,
    introduction,
    no_page_called,
    term_asked,
)

if TYPE_CHECKING:
    from openzim_mcp.zim_operations import ZimOperations

logger = logging.getLogger(__name__)

# Where the words that were asked for are, by intent.
_ASKS_FOR_WORDS = {
    "search": "query",
    "filtered_search": "query",
    "tell_me_about": "topic",
}
# And where the name of the page is.
_ASKS_FOR_A_PAGE = {
    "find_by_title": "title",
    **dict.fromkeys(
        (
            "binary",
            "get_article",
            "get_section",
            "inbound_links",
            "links",
            "related",
            "structure",
            "summary",
            "toc",
        ),
        "entry_path",
    ),
}


# What stands around the list of archives in an answer, at most.
_AROUND_THE_LIST = 450
_MORE_ROOM = len("- and 10000 more")
_MOST_ECHOED = 100


@dataclass(frozen=True)
class Choice:
    """The archive to ask, and what to say about it, or an answer instead."""

    archive: str = ""
    lead: str = ""
    # What to look for there, when that is not what was typed.
    instead: str = ""
    answer: str = ""
    # Whether ``answer`` holds nothing that an archive says.
    server_authored: bool = False


class _LibraryRoutingMixin:
    """Methods of SimpleToolsHandler that choose among archives."""

    if TYPE_CHECKING:
        zim_operations: ZimOperations

        def _loaded_archive_paths(self) -> List[str]:
            """Resolve on the concrete handler."""

        @staticmethod
        def _recase_from_original(token: str, original_query: str) -> str:
            """Resolve on the concrete handler."""

        _CONTENT_FENCE_OVERHEAD: int

        @classmethod
        def _resolve_compact_budget(cls, raw: Any) -> int:
            """Resolve on the concrete handler."""

        @classmethod
        def _wrap_retrieved_content(cls, text: str) -> str:
            """Resolve on the concrete handler."""

    def _library_lines(self, options: Dict[str, Any]) -> str:
        """What each archive is, one line for each, or nothing when unknowable.

        The archives say so themselves, so it is fenced as what they say.
        """
        try:
            lines = self.zim_operations.describe_library()
        except Exception as e:
            logger.warning("could not describe the library: %s", e)
            return ""
        # The suite's mock operations answer every method with a mock.
        if not isinstance(lines, str) or not lines:
            return ""
        budget = self._resolve_compact_budget(options.get("compact_budget"))
        room = budget - self._CONTENT_FENCE_OVERHEAD - _AROUND_THE_LIST
        return self._wrap_retrieved_content(_within(lines, room))

    def _library_described(self, options: Dict[str, Any]) -> str:
        """What there is, and how to ask it."""
        lines = self._library_lines(options)
        if not lines:
            return ""
        count = len(self._loaded_archive_paths())
        if count == 1:
            return f"1 archive:\n\n{lines}"
        return (
            f"{count} archives. A question goes to the one that fits it best. To ask "
            f"one of them, set `zim_file_path` to its name.\n\n{lines}"
        )

    def _choose_archive(
        self,
        query: str,
        intent: str,
        params: Any,
        options: Dict[str, Any],
        *,
        unsure: bool = False,
    ) -> Optional[Choice]:
        """Which archive a request is for, or ``None`` when it does not say.

        A request about an archive itself, such as its main page, never does.
        ``unsure`` says that nothing in it told what it wants.
        """
        try:
            return self._choice(query, intent, params, options, unsure)
        except Exception as e:
            # The caller is then asked to name one, which always works.
            logger.warning("could not choose an archive: %s", e)
            return None

    def _choice(
        self,
        query: str,
        intent: str,
        params: Any,
        options: Dict[str, Any],
        unsure: bool,
    ) -> Optional[Choice]:
        archives = self._loaded_archive_paths()
        if len(archives) < 2 or not isinstance(params, dict):
            return None
        identity = options.get("_cursor_ai")
        if identity:
            source = self.zim_operations.archive_a_cursor_is_from(str(identity))
            return Choice(source) if source else None
        if params.get("list_of"):
            what = str(params["list_of"])
            return _first(self.zim_operations.archives_that_teach(what), archives)
        begins = params.get("partial_query") if intent == "suggestions" else None
        if begins:
            fits = self.zim_operations.archives_with(str(begins), begins=True)
            return _first(fits, archives) if fits else None
        named = params.get(_ASKS_FOR_A_PAGE.get(intent, ""))
        if named:
            return self._choice_of_a_page(
                self._recase_from_original(str(named), query), archives
            )
        asked = params.get(_ASKS_FOR_WORDS.get(intent, ""))
        if not asked:
            return None
        words = self._recase_from_original(str(asked), query)
        spaced = words.replace("_", " ")
        if spaced != words or term_asked(words):
            # An answer names a page by its path, and that is what comes back.
            # And "meaning of life" is only left whole when a page is called so.
            fits = self.zim_operations.archives_with(words)
            if fits:
                return _first(fits, archives)
        fits = self.zim_operations.fitting_archives(spaced, query)
        # What a plain search did find is worth more than a part of a name.
        if not clear_winner(fits) and (
            intent == "tell_me_about" or unsure > bool(fits)
        ):
            part = self.zim_operations.archives_with_a_part(spaced)
            if part and not (fits and fits[0].score > part[0].score):
                return _first(part, archives)
        if not fits:
            return Choice(
                answer=(
                    f"None of {fits.searched(len(archives))} has a page with all of "
                    "these words. Try fewer words, or other ones. To search one "
                    "archive, ask again with `zim_file_path` set to its name; "
                    "`list available ZIM files` shows them."
                ),
                server_authored=True,
            )
        if not clear_winner(fits):
            return Choice(answer=closest(fits, archives))
        choice = _first(fits, archives)
        if spaced != words and not choice.instead:
            choice = replace(choice, instead=spaced)
        return choice

    def _choice_of_a_page(self, name: str, archives: List[str]) -> Choice:
        """Which archive has the page ``name``, or what comes near."""
        bare = re.sub(r"^(?:an?|the)\s+", "", name, flags=re.IGNORECASE)
        for called in dict.fromkeys((name, bare)):
            fits = self.zim_operations.archives_with(called)
            if fits:
                choice = _first(fits, archives)
                return choice if called == name else replace(choice, instead=called)
        close = self.zim_operations.fitting_archives(name.replace("_", " "))
        whole = close.of([found for found in close if found.whole])
        if not whole:
            return Choice(answer=_nowhere(name, close, archives))
        # It goes by another name there, so it is asked for by its path.
        choice = _first(whole, archives)
        pages = whole[0].pages
        return replace(choice, instead=pages[0].path) if pages else choice


def _first(fits: Fits, archives: List[str]) -> Choice:
    lead = introduction(fits[0].archive, fits, archives)
    return Choice(fits[0].archive, lead, fits[0].instead)


def _nowhere(name: str, close: Fits, archives: List[str]) -> str:
    """That there is no page of that name, and what comes near."""
    if any(found.pages for found in close):
        return closest(close, archives, name)
    return (
        f"{no_page_called(name, close.searched(len(archives)))} Check how it is written, or search "
        f"for it: `search for {' '.join(name.split())[:_MOST_ECHOED]}`."
    )


def _within(lines: str, room: int) -> str:
    """A list of archives that is no longer than ``room``, names first."""
    if len(lines) <= room:
        return lines
    names = [line.partition("`: ")[0] + "`" for line in lines.splitlines()]
    kept: List[str] = []
    for name in names:
        room -= len(name) + 1
        # No line follows the last one.
        if room < (_MORE_ROOM if len(kept) + 1 < len(names) else -1):
            kept.append(f"- and {len(names) - len(kept)} more")
            break
        kept.append(name)
    return "\n".join(kept)


def ask_instead(choice: Choice, intent: str, params: Any) -> None:
    """Look for what the archive has it under. Changes ``params`` in place."""
    key = _ASKS_FOR_WORDS.get(intent) or _ASKS_FOR_A_PAGE.get(intent)
    if key and choice.instead:
        params[key] = choice.instead
        params.pop("decomposition_hint", None)


def ask_for_the_term(query: str, intent: str, params: Any) -> None:
    """Look a word up under the word, not under "what does it mean".

    Changes ``params`` in place.
    """
    key = _ASKS_FOR_WORDS.get(intent)
    term = term_asked(query) if key and isinstance(params, dict) else None
    if key and term:
        params[key] = term
        params.pop("decomposition_hint", None)
