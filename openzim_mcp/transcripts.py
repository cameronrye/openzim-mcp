"""Read WebVTT subtitles as text somebody can follow.

A subtitle file is a line every two or three seconds, each with two timestamps
to the millisecond: twice the size of what was said, and no paragraph longer
than a breath. Here the lines are joined into paragraphs of about a minute,
each with the time it starts, so a passage can still be found in the video.
"""

from __future__ import annotations

import html
import re
from typing import Iterator, List, Sequence, Tuple

_TIMING = re.compile(r"\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,]\d{1,3}\s+-->")
_TAG = re.compile(r"<[^<>\n]{0,200}>")
_ENDS_A_SENTENCE = (".", "?", "!", "…", "。", "？", "！", "؟", "।")

# A paragraph ends at the first full sentence past a minute, or at two minutes
# whatever happens: some subtitles have no punctuation at all.
_PARAGRAPH_S = 60
_LONGEST_PARAGRAPH_S = 120
# Lines this far apart are separate remarks, or the titles in a chapter list.
_PAUSE_S = 15

Paragraph = Tuple[int, str]


def clock(seconds: int) -> str:
    """``65`` as ``1:05`` and ``3700`` as ``1:01:40``."""
    minutes, secs = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def _lines(vtt: str) -> Iterator[Paragraph]:
    """Each line of speech with the second it starts.

    Only what follows a timing line is speech. Headers, notes, styles and the
    numbers before a timing line are not.
    """
    start = None
    last = ""
    for line in vtt.splitlines():
        timing = _TIMING.match(line)
        if timing:
            hours, minutes, seconds = (int(part or 0) for part in timing.groups())
            start = hours * 3600 + minutes * 60 + seconds
        elif not line.strip():
            start = None
        elif start is not None:
            text = " ".join(html.unescape(_TAG.sub("", line)).split())
            # Rolling captions show each line twice, so it can scroll up.
            if text and text != last:
                last = text
                yield start, text


def paragraphs(vtt: str) -> List[Paragraph]:
    """What was said, as ``(second, text)`` paragraphs of about a minute."""
    found: List[Tuple[int, List[str]]] = []
    before = 0
    for start, text in _lines(vtt):
        if found:
            began, said = found[-1]
            past = start - began
            if start - before < _PAUSE_S and (
                past < _PARAGRAPH_S
                or (
                    past < _LONGEST_PARAGRAPH_S
                    and not said[-1].endswith(_ENDS_A_SENTENCE)
                )
            ):
                said.append(text)
                before = start
                continue
        found.append((start, [text]))
        before = start
    return [(start, " ".join(said)) for start, said in found]


def as_text(said: Sequence[Paragraph]) -> str:
    """The paragraphs as plain text, each led by its time."""
    return "\n\n".join(f"{clock(start)} {text}" for start, text in said)
