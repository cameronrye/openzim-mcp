"""Sending a question that names no archive to the one that fits it best."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from openzim_mcp.library import Fit, clear_winner, closest, introduction, term_asked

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

    def _library_lines(self) -> str:
        """What each archive is, one line for each, or nothing when unknowable."""
        try:
            lines = self.zim_operations.describe_library()
        except Exception as e:
            logger.warning("could not describe the library: %s", e)
            return ""
        # The suite's mock operations answer every method with a mock.
        return lines if isinstance(lines, str) else ""

    def _library_described(self) -> str:
        """What there is, and how to ask it."""
        lines = self._library_lines()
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
        self, query: str, intent: str, params: Any, options: Dict[str, Any]
    ) -> Optional[Choice]:
        """Which archive a request is for, or ``None`` when it does not say.

        A request about an archive itself, such as its main page, never does.
        """
        try:
            return self._choice(query, intent, params, options)
        except Exception as e:
            # The caller is then asked to name one, which always works.
            logger.warning("could not choose an archive: %s", e)
            return None

    def _choice(
        self, query: str, intent: str, params: Any, options: Dict[str, Any]
    ) -> Optional[Choice]:
        archives = self._loaded_archive_paths()
        if len(archives) < 2 or not isinstance(params, dict):
            return None
        identity = options.get("_cursor_ai")
        if identity:
            source = self.zim_operations.archive_a_cursor_is_from(str(identity))
            return Choice(source) if source else None
        begins = params.get("partial_query") if intent == "suggestions" else None
        if begins:
            fits = self.zim_operations.archives_with(str(begins), begins=True)
            return _first(fits, len(archives)) if fits else None
        named = params.get(_ASKS_FOR_A_PAGE.get(intent, ""))
        if named:
            name = self._recase_from_original(str(named), query)
            fits = self.zim_operations.archives_with(name) or [
                found
                for found in self.zim_operations.fitting_archives(name)
                if found.whole
            ]
            return _first(fits, len(archives)) if fits else None
        asked = params.get(_ASKS_FOR_WORDS.get(intent, ""))
        if not asked:
            return None
        words = self._recase_from_original(str(asked), query)
        fits = self.zim_operations.fitting_archives(words, query)
        if not fits:
            return Choice(
                answer=(
                    f"None of the {len(archives)} archives has a page with all of "
                    "these words. Try fewer words, or other ones. To search one "
                    "archive, ask again with `zim_file_path` set to its name; "
                    "`list available ZIM files` shows them."
                ),
                server_authored=True,
            )
        if not clear_winner(fits):
            return Choice(answer=closest(fits, len(archives)))
        return _first(fits, len(archives))


def _first(fits: List[Fit], count: int) -> Choice:
    lead = introduction(fits[0].archive, fits, count)
    return Choice(fits[0].archive, lead, fits[0].instead)


def ask_instead(choice: Choice, intent: str, params: Any) -> None:
    """Look for what the archive has it under. Changes ``params`` in place."""
    key = _ASKS_FOR_WORDS.get(intent)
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
