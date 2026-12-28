"""Read the text of a PDF, page by page."""

from __future__ import annotations

import io
import logging
import re
from time import monotonic
from typing import Any, List, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)
# The library reports every flaw it works around in a file. Most PDFs have some.
logging.getLogger("pypdf").setLevel(logging.ERROR)

# A page takes a few milliseconds, so this is several thousand pages.
_MOST_SECONDS = 20
# Some old programs hang each page below the one before it. The library allows
# 100 levels unless told otherwise, and reads them with nested calls.
_MOST_LEVELS = 400

_LEADER = re.compile(r"(?:[.·_] ?){5,}")


class PdfText(NamedTuple):
    """What was read. ``pages`` has no entry for a page without text."""

    pages: List[Tuple[int, str]]
    read: int
    total: int
    bad: List[int]


class PdfLocked(Exception):
    """The file needs a password."""


class _OutOfTime(BaseException):
    """Stops a page half way. The library keeps any ``Exception`` to itself."""


def read(raw: bytes, most: Optional[int] = None) -> PdfText:
    """Read up to ``most`` pages, or as many as there is time for.

    Raises ``PdfLocked``, or whatever the library raises for a damaged file.
    """
    from pypdf import PdfReader, apply_configuration
    from pypdf.errors import DependencyError, FileNotDecryptedError

    end = monotonic() + _MOST_SECONDS

    def check_time(*_: Any) -> None:
        if monotonic() > end:
            raise _OutOfTime

    pages: List[Tuple[int, str]] = []
    bad: List[int] = []
    try:
        with apply_configuration(page_tree_maximum_depth=_MOST_LEVELS):
            reader = PdfReader(io.BytesIO(raw))
            total = len(reader.pages)
            wanted = total if most is None else min(most, total)
            number = 0
            while number < wanted:
                page = reader.pages[number]
                try:
                    # A small page can repeat a large block thousands of times,
                    # so the time is checked before everything it draws.
                    text = _clean(page.extract_text(visitor_operand_before=check_time))
                except (DependencyError, FileNotDecryptedError):
                    raise
                except Exception:
                    # A font or image it cannot handle. The other pages can
                    # still be worth reading.
                    bad.append(number + 1)
                    text = ""
                number += 1
                if text:
                    pages.append((number, text))
    except _OutOfTime:
        logger.info("stopped reading a PDF after %d of %d pages", number, total)
    except (DependencyError, FileNotDecryptedError) as e:
        raise PdfLocked(str(e)) from e
    return PdfText(pages, number, total, bad)


def _clean(text: str) -> str:
    """Drop what is only layout: extra spaces, and dots leading to a number.

    A font can also map a glyph to half of a character, which cannot be written.
    """
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    lines = (_LEADER.sub("… ", line).split() for line in text.splitlines())
    return "\n".join(" ".join(words) for words in lines).strip()
