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
from typing import Any, Iterable, Iterator, List, Set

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
    for tag in root.find_all(True):
        names = _names(tag)
        if (
            _is_closed_dialog(tag)
            or _is_cookie_notice(tag, names)
            or _is_unseen_link(tag)
            or _is_site_header(tag, whole_page)
            or (whole_page and _is_menu(tag))
        ):
            yield tag
        elif "breadcrumb" in names and _FACTS not in names:
            trail = _trail(tag)
            if trail is not None:
                yield trail
    if whole_page:
        yield from _skip_links(root)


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


def _is_longer(node: Tag, most: int) -> bool:
    """Whether ``node`` has more text than that, without reading all of it."""
    length = 0
    for text in node.stripped_strings:
        length += len(text)
        if length > most:
            return True
    return False


def _is_closed_dialog(tag: Tag) -> bool:
    if tag.name == "dialog":
        return "open" not in tag.attrs
    role = _attribute(tag, "role").lower()
    return role in _DIALOG_ROLES or _attribute(tag, "aria-modal") == "true"


def _is_cookie_notice(tag: Tag, names: str) -> bool:
    """A block named for one that has something to press."""
    if tag.name in _PAGE or not _COOKIES.search(names) or not _NOTICE.search(names):
        return False
    pressed = tag.select_one("button, input, [role=button]")
    return pressed is not None and not _is_longer(tag, _LONGEST_NOTICE)


def _is_menu(tag: Tag) -> bool:
    if tag.name != "nav" and _attribute(tag, "role").lower() != "navigation":
        return False
    return tag.find("h1") is None


def _is_site_header(tag: Tag, whole_page: bool) -> bool:
    """The header of the site, not that of a page or of a post in a list."""
    if _attribute(tag, "role").lower() != "banner" and not (
        whole_page and tag.name == "header"
    ):
        return False
    return tag.find(_HEADINGS) is None


def _is_unseen_link(tag: Tag) -> bool:
    """An empty link hidden from readers, which only a crawler would follow."""
    return (
        tag.name == "a"
        and _attribute(tag, "aria-hidden") == "true"
        and tag.find(True) is None
        and not _is_longer(tag, 0)
    )


def _trail(tag: Tag) -> Tag | None:
    """The block that is a trail of links, from ``tag`` or an item of it."""
    node: Any = tag
    while node.name not in _BLOCKS:
        node = node.parent
        if node is None or node.name in _PAGE:
            return None
    return None if _is_longer(node, _LONGEST_TRAIL) else node


def _skip_links(root: Tag) -> Iterator[Tag]:
    """Links at the very top that lead past the menus of the same page."""
    seen: Set[int] = set()
    half = 0
    for text in root.find_all(string=lambda text: bool(text and text.strip())):
        link = text.find_parent("a")
        target = _attribute(link, "href") if link else ""
        if link is None or not target.startswith("#") or id(link) in seen:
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
