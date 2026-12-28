"""Read the records that a web app keeps beside its pages, and write pages.

The parts that ``app_pages`` and ``course_pages`` share. What a record holds
comes from an archive, so nothing here trusts its shape or lets it be markup.
"""

from __future__ import annotations

import json
import re
from html import escape
from posixpath import dirname, join, normpath, relpath
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import quote, unquote

# The largest record worth parsing for one page. TED's list of all 7,474 talks
# is about 1 MB.
MAX_RECORD_BYTES = 8_000_000
MOST_LISTED = 100

# Archives give three-letter language codes, subtitles two-letter ones. This is
# every language that has both: ISO 639-3, then ISO 639-1.
_TWO_LETTERS = {
    pair[:3]: pair[3:]
    for pair in (
        "aaraa abkab afraf akaak amham araar argan asmas avaav aveae "
        "aymay azeaz bakba bambm belbe benbn bisbi bodbo bosbs brebr "
        "bulbg catca cescs chach chece chucu chvcv corkw cosco crecr "
        "cymcy danda deude divdv dzodz ellel engen epoeo estet euseu "
        "eweee faofo fasfa fijfj finfi frafr fryfy fulff glagd glega "
        "glggl glvgv grngn gujgu hatht hauha hbssh hebhe herhz hinhi "
        "hmoho hrvhr hunhu hyehy iboig idoio iiiii ikuiu ileie inaia "
        "indid ipkik islis itait javjv jpnja kalkl kankn kasks katka "
        "kaukr kazkk khmkm kikki kinrw kirky komkv konkg korko kuakj "
        "kurku laolo latla lavlv limli linln litlt ltzlb lublu luglg "
        "mahmh malml marmr mkdmk mlgmg mltmt monmn mrimi msams myamy "
        "nauna navnv nblnr ndend ndong nepne nldnl nnonn nobnb norno "
        "nyany ocioc ojioj orior ormom ossos panpa plipi polpl porpt "
        "pusps quequ rohrm ronro runrn rusru sagsg sansa sinsi slksk "
        "slvsl smese smosm snasn sndsd somso sotst spaes sqisq srdsc "
        "srpsr sswss sunsu swasw swesv tahty tamta tattt telte tgktg "
        "tgltl thath tirti tonto tsntn tsots tuktk turtr twitw uigug "
        "ukruk urdur uzbuz venve vievi volvo wlnwa wolwo xhoxh yidyi "
        "yoryo zhaza zhozh zulzu"
    ).split()
}

Record = Dict[str, Any]


# -- reading ------------------------------------------------------------------


def read_entry(
    archive: Any, path: str, most: int = MAX_RECORD_BYTES
) -> Optional[bytes]:
    try:
        item = archive.get_entry_by_path(path).get_item()
    except (KeyError, RuntimeError):
        return None
    if item.size > most:
        return None
    return bytes(item.content)


def three_letters(code: str) -> str:
    """The language code that archives use for ``code``, which may be it."""
    return next((long for long, short in _TWO_LETTERS.items() if short == code), code)


def record_at(archive: Any, path: str) -> Record:
    """The JSON object at ``path``, or an empty one."""
    raw = read_entry(archive, path)
    if raw is None:
        return {}
    try:
        found = json.loads(raw)
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def rows_of(record: Record, key: str) -> List[Record]:
    rows = record.get(key)
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def text_of(record: Record, key: str) -> str:
    value = record.get(key)
    return value.strip() if isinstance(value, str) else ""


# -- writing ------------------------------------------------------------------


def document(title: str, *parts: str) -> str:
    return (
        f"<html><head><title>{escape(title)}</title></head><body>"
        f"<h1>{escape(title)}</h1>{''.join(parts)}</body></html>"
    )


def as_html(text: str) -> str:
    """Plain text as paragraphs, keeping its line breaks."""
    blocks = [block.strip() for block in re.split(r"\n\s*\n", text)]
    return "".join(
        f"<p>{escape(block).replace(chr(10), '<br/>')}</p>" for block in blocks if block
    )


def facts(*known: str) -> str:
    told = " · ".join(escape(fact) for fact in known if fact)
    return f"<p>{told}</p>" if told else ""


def link_to(page: str, target: str, text: str) -> str:
    """A link from the entry ``page`` to the entry ``target``."""
    href = quote(relpath(target, dirname(page)))
    return f'<a href="{href}">{escape(text)}</a>'


def as_list(rows: Sequence[str], total: int) -> str:
    if not rows:
        return ""
    more = total - len(rows)
    rest = f"<p>Not listed here: {more:,} more.</p>" if more > 0 else ""
    return f"<ul>{''.join(f'<li>{row}</li>' for row in rows)}</ul>{rest}"


def languages(archive: Any) -> List[str]:
    """The archive's own languages, coded as subtitles are, then English."""
    try:
        raw = bytes(archive.get_metadata("Language")).decode("utf-8", "replace")
    except Exception:
        raw = ""
    codes = [code.strip() for code in raw.split(",")]
    return [_TWO_LETTERS.get(code, code) for code in codes] + ["en"]


def beside(path: str, src: str) -> str:
    return normpath(join(dirname(path), unquote(src)))
