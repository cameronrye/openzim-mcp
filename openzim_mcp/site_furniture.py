"""Leave out the parts of a copied website that are not the page.

A cookie notice, the menu of the site or a search box that opens on a click is
on every page, and read before the first word of it. Most sites mark where the
content is, and ``select_main_content`` reads only that. This is for those that
do not, and for the little that others put inside.

It goes by what the parts are marked as, never by the site, and leaves a page
alone when that would take most of it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Iterator, List, Set, cast

from bs4.element import Tag

_HEADINGS = ("h1", "h2", "h3")
_BLOCKS = frozenset({"div", "nav", "ol", "p", "section", "ul"})
_PAGE = frozenset({"[document]", "article", "body", "html", "main"})

_DIALOG_ROLES = frozenset({"alertdialog", "dialog"})
_COOKIES = re.compile(r"cookie|onetrust")
# "cookie-recipe" and "consent-form" are none of these.
_NOTICE = re.compile(
    r"alert|banner|compliance|consent|dialog|disclaimer|law|message|modal|notice"
    r"|overlay|popup|preference|setting|warning"
)
# Where a place is on Wikivoyage. That is a fact about it.
_FACTS = "geocrumbs"

_LONGEST_NOTICE = 5_000
_LONGEST_TRAIL = 300
_MOST_SKIP_LINKS = 5
# A page of which less than this is left, and less than a quarter, was a menu.
_ENOUGH = 500


def strip_site_furniture(root: Tag, *, whole_page: bool) -> None:
    """Remove cookie notices, pop-ups, trails and menus from ``root`` in place.

    ``whole_page`` says that the site did not mark its content, so the menus and
    the header of the site are in there too.
    """
    doomed = _outermost(_furniture(root, whole_page))
    if not doomed:
        return
    total = _length(root)
    left = total - sum(_length(node) for node in doomed)
    if left < _ENOUGH and left * 4 < total:
        return
    for node in doomed:
        node.decompose()


def _furniture(root: Tag, whole_page: bool) -> Iterator[Tag]:
    tags = root.find_all(True)
    # Asked of each tag in turn, a page of nested ones would take ages.
    titled = _holders(tag for tag in tags if tag.name == "h1")
    headed = _holders(tag for tag in tags if tag.name in _HEADINGS)
    pressable = _holders(tag for tag in tags if _is_button(tag))
    trails: Dict[int, Tag] = {}
    found: Set[int] = set()
    for tag in tags:
        if id(tag.parent) in found:
            # It goes with the one around it.
            found.add(id(tag))
            continue
        names = _names(tag)
        if (
            _is_closed_dialog(tag)
            or (id(tag) in pressable and _is_cookie_notice(tag, names))
            or _is_unseen_link(tag)
            or (id(tag) not in headed and _is_site_header(tag, whole_page))
            or (whole_page and id(tag) not in titled and _is_menu(tag))
        ):
            found.add(id(tag))
            yield tag
        elif "breadcrumb" in names and _FACTS not in names:
            block = _block(tag)
            if block is not None:
                trails[id(block)] = block
    yield from (block for block in trails.values() if _is_short(block, _LONGEST_TRAIL))
    if whole_page:
        yield from _skip_links(root)


def _holders(tags: Iterable[Tag]) -> Set[int]:
    """Every element that has one of ``tags`` inside, by its identity."""
    holders: Set[int] = set()
    for tag in tags:
        for parent in tag.parents:
            if id(parent) in holders:
                break
            holders.add(id(parent))
    return holders


def _outermost(found: Iterable[Tag]) -> List[Tag]:
    nodes = list({id(node): node for node in found}.values())
    known = {id(node) for node in nodes}
    return [
        node
        for node in nodes
        if not any(id(parent) in known for parent in node.parents)
    ]


def _attribute(tag: Tag, name: str) -> str:
    value = tag.attrs.get(name)
    return " ".join(value) if isinstance(value, list) else str(value or "")


def _names(tag: Tag) -> str:
    """Everything that says what a tag is for."""
    if not tag.attrs:
        return ""
    keys = ("id", "class", "aria-label", "itemtype")
    return " ".join(_attribute(tag, key) for key in keys).lower()


def _length(node: Tag) -> int:
    """How much of ``node`` is text."""
    return sum(map(len, node.stripped_strings))


def _is_short(node: Tag, most: int) -> bool:
    """Whether ``node`` has no more text than that, without reading all of it."""
    length = 0
    for text in node.stripped_strings:
        length += len(text)
        if length > most:
            return False
    return True


def _is_button(tag: Tag) -> bool:
    return tag.name in ("button", "input") or _attribute(tag, "role") == "button"


def _is_closed_dialog(tag: Tag) -> bool:
    if tag.name == "dialog":
        return "open" not in tag.attrs
    role = _attribute(tag, "role").lower()
    return role in _DIALOG_ROLES or _attribute(tag, "aria-modal") == "true"


def _is_cookie_notice(tag: Tag, names: str) -> bool:
    """A block named for one, when it has something to press."""
    if tag.name in _PAGE or not _COOKIES.search(names) or not _NOTICE.search(names):
        return False
    return _is_short(tag, _LONGEST_NOTICE)


def _is_menu(tag: Tag) -> bool:
    """A menu, unless it has the title of the page."""
    return tag.name == "nav" or _attribute(tag, "role").lower() == "navigation"


def _is_site_header(tag: Tag, whole_page: bool) -> bool:
    """The header of the site. That of a page or a post has a heading."""
    return _attribute(tag, "role").lower() == "banner" or (
        whole_page and tag.name == "header"
    )


def _is_unseen_link(tag: Tag) -> bool:
    """An empty link hidden from readers, which only a crawler would follow."""
    return (
        tag.name == "a"
        and _attribute(tag, "aria-hidden") == "true"
        and tag.find(True) is None
        and _is_short(tag, 0)
    )


def _block(tag: Tag) -> Tag | None:
    """The block that ``tag``, a trail of links or an item of one, stands in."""
    node: Any = tag
    while node.name not in _BLOCKS:
        node = node.parent
        if node is None or node.name in _PAGE:
            return None
    return cast(Tag, node)


def _skip_links(root: Tag) -> Iterator[Tag]:
    """Links at the very top that lead past the menus of the same page."""
    seen: Set[int] = set()
    half = 0
    for text in root.find_all(string=lambda text: bool(text and text.strip())):
        link = text.find_parent("a")
        target = _attribute(link, "href") if link else ""
        if link is None or not target.startswith("#") or id(link) in seen:
            return
        if len(seen) == _MOST_SKIP_LINKS:
            return
        seen.add(id(link))
        half = half or _length(root) // 2
        there = root.find(id=target[1:])
        if not isinstance(there, Tag) or _length(there) < half:
            return
        beside = link.parent
        if beside and beside.name not in _PAGE and _length(beside) > _length(link):
            return
        yield link
