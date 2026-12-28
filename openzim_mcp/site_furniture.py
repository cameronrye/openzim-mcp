"""Leave out what a copied website shows before the page itself.

A cookie notice or the menu of the site is on every page, and read before the
first word of it. Most sites mark where the content is, and
``select_main_content`` reads only that. This is for those that do not, and for
the little that others put inside.

Leaving a menu in is a nuisance, losing text is a defect. So a part only goes
when it is marked as furniture, looks like it, and comes before the content has
begun, and a page of which little else is left keeps its menus.
"""

from __future__ import annotations

import re
from itertools import islice
from typing import Iterable, List, NamedTuple, Optional, Set

from bs4.element import NavigableString, PageElement, Tag

from .defaults import UNWANTED_HTML_SELECTORS

_TITLES = frozenset({"h1", "h2", "h3"})
_HEADINGS = _TITLES | {"h4", "h5", "h6"}
_BLOCKS = frozenset({"div", "nav", "ol", "p", "section", "ul"})
_UNSEEN = frozenset({"head", "noscript", "script", "style", "template", "title"})
_PRESSED = frozenset({"a", "button", "select"})
# A header in one of these is that of a part of the page.
_PARTS_OF_A_PAGE = frozenset({"article", "aside", "li", "main", "section", "td"})

_DIALOGS = frozenset({"alertdialog", "dialog"})
_NO_TEXT_FIELDS = frozenset(
    {"button", "checkbox", "hidden", "image", "radio", "reset", "submit"}
)
# One name has to say both, as in "cookies-banner" or "CookieConsent".
_COOKIES = re.compile(r"cookie|onetrust")
_NOTICE = re.compile(r"banner|compliance|consent|dialog|modal|notice|overlay|popup")

# Once more text than this has come, or a title, the content has begun.
_MOST_BEFORE = 60
_LONGEST_NOTICE = 5_000
_LONGEST_TRAIL = 300
_LONGEST_LABEL = 100
# With less text than this left, what goes may have been the point of the page.
_ENOUGH = 500
# No site has as many, and a hostile page could have any number.
_MOST_LOOKED_AT = 50
_MOST_PARTS = 5_000


class _Inside(NamedTuple):
    """What there is in an element."""

    tags: List[Tag]
    names: Set[str]
    text: int
    # How much of the text can be pressed.
    linked: int


def strip_site_furniture(root: Tag, *, whole_page: bool) -> None:
    """Remove the furniture from ``root`` in place.

    ``whole_page`` says that the site did not mark its content, so the menus,
    the header and the pop-ups of the site are in there too.
    """
    notices: List[Tag] = []
    menus: List[Tag] = []
    _look_at_the_top(root, whole_page, notices, menus)
    if whole_page:
        menus += _forms_in_dialogs(root)
    if menus and _shown(root, notices + menus) < _ENOUGH:
        menus = []
    if notices and not menus and not _shown(root, notices):
        return
    for node in notices + menus:
        node.decompose()


def _look_at_the_top(
    root: Tag, whole_page: bool, notices: List[Tag], menus: List[Tag]
) -> None:
    """Collect the furniture up to where the content begins."""
    said = looked_at = 0
    node = _next(root, root)
    while node is not None and said <= _MOST_BEFORE:
        if not isinstance(node, Tag):
            # Comments and the like are of other types.
            if type(node) is NavigableString:
                said += len(node.strip())
            node = _next(node, root)
            continue
        if node.name in _TITLES:
            return
        if node.name in _UNSEEN:
            node = _after(node, root)
            continue
        kept = notices if _may_be_a_notice(node) else menus
        candidate = kept is notices or _may_be_a_menu(node, whole_page)
        looked_at += candidate
        if looked_at > _MOST_LOOKED_AT:
            return
        found = _furniture(node) if candidate else None
        if found is None:
            node = _next(node, root)
        else:
            kept.append(found)
            node = _after(found, root)


def _next(node: PageElement, root: Tag) -> Optional[PageElement]:
    """What comes after ``node`` in the page, which may be inside it."""
    if isinstance(node, Tag) and node.contents:
        return node.contents[0]
    return _after(node, root)


def _after(node: PageElement, root: Tag) -> Optional[PageElement]:
    """What comes after all of ``node``."""
    at: Optional[PageElement] = node
    while at is not None and at is not root:
        if at.next_sibling is not None:
            return at.next_sibling
        at = at.parent
    return None


def _attribute(tag: Tag, name: str) -> str:
    value = tag.attrs.get(name)
    return " ".join(value) if isinstance(value, list) else str(value or "")


def _names(tag: Tag) -> List[str]:
    return f"{_attribute(tag, 'id')} {_attribute(tag, 'class')}".lower().split()


def _is_for_cookies(tag: Tag) -> bool:
    return any(_COOKIES.search(n) and _NOTICE.search(n) for n in _names(tag))


def _is_for_a_trail(tag: Tag) -> bool:
    return (
        any(name.startswith("breadcrumb") for name in _names(tag))
        or _attribute(tag, "aria-label").lower() in ("breadcrumb", "breadcrumbs")
        or _attribute(tag, "itemtype").endswith("BreadcrumbList")
    )


def _is_unseen_link(tag: Tag) -> bool:
    """A link hidden from readers, which only a crawler would follow."""
    return tag.name == "a" and _attribute(tag, "aria-hidden") == "true"


def _may_be_a_notice(tag: Tag) -> bool:
    return _is_unseen_link(tag) or _is_for_cookies(tag) or _is_for_a_trail(tag)


def _may_be_a_menu(tag: Tag, whole_page: bool) -> bool:
    role = _attribute(tag, "role").lower()
    if role == "banner":
        return True
    return whole_page and (tag.name in ("header", "nav") or role == "navigation")


def _furniture(tag: Tag) -> Optional[Tag]:
    """What to remove for ``tag``, if it is what it is marked as."""
    if _is_unseen_link(tag):
        # An empty one with a name is a place to link to.
        return None if tag.contents or tag.has_attr("id") else tag
    inside = _inside(tag)
    if inside is None:
        return None
    if _is_for_cookies(tag):
        pressed = any(_is_button(t) for t in inside.tags)
        return tag if pressed and inside.text <= _LONGEST_NOTICE else None
    if _is_for_a_trail(tag):
        return _trail(tag, inside)
    if inside.linked * 2 < inside.text or not inside.text:
        return None
    if tag.name == "nav" or _attribute(tag, "role").lower() == "navigation":
        return None if "h1" in inside.names else tag
    if inside.names & _TITLES:
        return None
    if _attribute(tag, "role").lower() == "banner":
        return tag
    return None if any(p.name in _PARTS_OF_A_PAGE for p in tag.parents) else tag


def _trail(tag: Tag, inside: _Inside) -> Optional[Tag]:
    """``tag`` if it is a trail of links, or the block it separates links in."""
    found: Optional[Tag] = tag
    said = tag.get_text(strip=True)
    if said and not any(c.isalnum() for c in said):
        found = tag.find_parent(_BLOCKS)
        around = _inside(found) if found else None
        if around is None or around.text - around.linked > _LONGEST_LABEL:
            return None
        inside = around
    is_one = "a" in inside.names and not inside.names & _HEADINGS
    return found if is_one and inside.text <= _LONGEST_TRAIL else None


def _is_button(tag: Tag) -> bool:
    return tag.name in ("button", "input") or _attribute(tag, "role") == "button"


def _is_text_field(tag: Tag) -> bool:
    if tag.name == "input":
        return _attribute(tag, "type").lower() not in _NO_TEXT_FIELDS
    return tag.name in ("select", "textarea")


def _forms_in_dialogs(root: Tag) -> List[Tag]:
    """Pop-ups to search or to write to the site. Others may hold content."""
    closed = [
        tag
        for tag in root.find_all(True)
        if (tag.name == "dialog" and not tag.has_attr("open"))
        or _attribute(tag, "role").lower() in _DIALOGS
        or _attribute(tag, "aria-modal") == "true"
    ]
    found = []
    for tag in closed[:_MOST_LOOKED_AT]:
        inside = _inside(tag)
        if (
            inside
            and inside.text <= _LONGEST_NOTICE
            and any(_is_text_field(t) for t in inside.tags)
        ):
            found.append(tag)
    return found


def _inside(tag: Tag) -> Optional[_Inside]:
    """What there is in ``tag``, or nothing when that is too much for furniture."""
    parts = list(islice(tag.descendants, _MOST_PARTS + 1))
    if len(parts) > _MOST_PARTS:
        return None
    tags = [part for part in parts if isinstance(part, Tag)]
    linked = _with_descendants(parts, (t for t in tags if t.name in _PRESSED))
    texts = [part for part in parts if type(part) is NavigableString]
    return _Inside(
        tags,
        {part.name for part in tags},
        sum(len(text.strip()) for text in texts),
        sum(len(text.strip()) for text in texts if id(text) in linked),
    )


def _with_descendants(
    parts: Iterable[PageElement], chosen: Iterable[PageElement]
) -> Set[int]:
    """The identities of ``chosen`` and of all inside them. ``parts`` in order."""
    found = {id(part) for part in chosen}
    for part in parts:
        if id(part.parent) in found:
            found.add(id(part))
    return found


def _shown(root: Tag, without: Iterable[Tag]) -> int:
    """How much text a reader would see ``without`` those."""
    parts = list(root.descendants)
    unseen = root.select(", ".join([*UNWANTED_HTML_SELECTORS, *sorted(_UNSEEN)]))
    gone = _with_descendants(parts, [*unseen, *without])
    return sum(
        len(part.strip())
        for part in parts
        if type(part) is NavigableString and id(part) not in gone
    )
