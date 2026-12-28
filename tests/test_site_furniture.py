"""Menus and cookie notices before the text of a copied website are not the page.

Most copied sites mark their content, and only that is read. These do not, or
put a trail of links inside it. Leaving a menu in is a nuisance, losing text is
a defect: most of these tests are about what has to stay.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Dict

import pytest
from bs4 import BeautifulSoup

from openzim_mcp.content_processor import ContentProcessor, select_main_content
from openzim_mcp.site_furniture import strip_site_furniture
from tests.conftest_v2_fixtures import make_zim_ops
from tests.test_whole_library_details import _write

_PROSE = "<p>" + "Dogs must be kept on a lead in public parks. " * 14 + "</p>"
_FOOTER = (
    "<footer><p>" + "All rights reserved by the department. " * 20 + "</p></footer>"
)
# As on citizensinformation.ie, shamela.ws, lesscss.org and Stack Exchange.
_COOKIES = """<div id="cookies-banner" class="cookiejs-banner-wrapper">
<h2 class="cookiejs-banner-heading">Cookies on this site</h2>
<p>We use cookies to collect information. <a href="/c">Cookie notice</a></p>
<button id="accept-cookies-btn">Accept all cookies</button></div>"""
_COOKIE_CHOICES = """<div class="cookies-modal" id="modal_cookies">
<h2>Cookie preferences</h2><label>Allow analytics cookies<input type="checkbox">
</label><button id="save-cookies-btn">Save preferences</button></div>"""
_MENU = """<nav id="nav_menu"><ul><li><a href="/h">Health</a></li>
<li><a href="/m">Money and Tax</a></li></ul></nav>"""
_TOP = f'<header role="banner" class="topbar"><b>English</b>{_MENU}</header>'
_TRAIL = """<div id="historytrail"><strong>You are here:</strong>
<a href="/">Home</a><span class="breadcrumbSeparator">&gt;</span> Dogs</div>"""
_SEARCH = """<div class="modal fade" role="dialog"><button>×</button>
<p>Search in: books</p><input type="search"></div>"""


def _links(count: int, name: str) -> str:
    return "".join(f'<li><a href="/{n}">{name} {n}</a></li>' for n in range(count))


def _text(body: str) -> str:
    html = f"<!DOCTYPE html><html><head><title>T</title></head><body>{body}</body>"
    soup = BeautifulSoup(f"{html}</html>", "html.parser")
    text = ContentProcessor()._render_soup_to_text(
        select_main_content(soup), compact=False
    )
    return " ".join(text.split())


@pytest.mark.parametrize(
    ("furniture", "words"),
    [
        (_COOKIES, "cookies"),
        (_COOKIE_CHOICES, "preferences"),
        ('<div id="onetrust-consent-sdk"><p>Hm?</p><button>OK</button></div>', "Hm"),
        ('<div class="CookieConsent"><p>Hm?</p><a role="button">Si</a></div>', "Hm"),
        ('<form id="cookie-notice"><p>Hm?</p><input type="submit"></form>', "Hm"),
        (
            '<div id="cookie-modal" role="dialog"><p>Hm?</p><input></div>',
            "Hm",
        ),
        (_TOP, "Health"),
        (_MENU, "Money"),
        ('<div role="navigation"><a href="/x">Users</a></div>', "Users"),
        ("<header><button>Menu</button> now</header>", "Menu"),
        (_TRAIL, "You are here"),
        (
            '<ol class="breadcrumb"><li><a href="/">Start</a></li><li>Dogs</li></ol>',
            "St",
        ),
        ('<p aria-label="Breadcrumb"><a href="/">Start</a> / Dogs</p>', "Start"),
        (
            '<ol itemtype="https://schema.org/BreadcrumbList"><li><a href="/">Start</a>'
            "</li></ol>",
            "Start",
        ),
        ('<a aria-hidden="true" href="https://x.org/trap?id=1"></a>', "trap"),
        (_SEARCH, "books"),
        ("<dialog><p>Write to us</p><textarea></textarea></dialog>", "Write"),
        ('<div aria-modal="true"><p>Sort by</p><select></select></div>', "Sort"),
    ],
)
def test_furniture_is_left_out(furniture: str, words: str) -> None:
    content = f"<div><h1>Dog rules</h1>{_PROSE}</div>"
    assert words in _text(f"<h1>Dogs</h1><p>Woof.</p>{furniture}")
    text = _text(f"<div><a href='/'>My site</a></div>{furniture}{content}")
    assert words not in text
    assert "# Dog rules Dogs must be kept" in text


@pytest.mark.parametrize(
    ("kept", "words"),
    [
        # A wiki puts the title of the page in its header, and one site puts it
        # in the menu.
        ("<header><h2>Dogs</h2><a href='/t'>Talk page</a></header>", "## Dogs"),
        ("<nav><a href='/'>All seasons</a><h1>Summer</h1></nav>", "# Summer"),
        # A header that is not mostly links says something.
        ("<header><p>By Jane Roe, 12 May 2019.</p></header>", "Jane Roe"),
        ("<header><p>Free plan</p></header><p>10 users.</p>", "Free plan"),
        ("<nav>Read this first. <a href='/a'>Really</a></nav>", "Read this"),
        ("<ul><li><header><a href='/a'>A post</a></header></li></ul>", "A post"),
        ("<section><header><a href='/a'>A post</a></header></section>", "A post"),
        # The word is a word, too: these are from Wiktionary and a recipe.
        (
            '<div><span class="form-of plural-form-of-breadcrumb">Plural of '
            '<a href="breadcrumb">breadcrumb</a></span></div>',
            "Plural of",
        ),
        (
            '<ul><li><input type="checkbox" aria-label="1 cup breadcrumbs">'
            '<a href="/b">1 cup breadcrumbs</a></li></ul>',
            "1 cup",
        ),
        (
            '<div><span class="ext-geocrumbs-breadcrumbs"><a href="E">Europe</a> &gt; '
            "Spain</span></div>",
            "Europe",
        ),
        (
            '<p>Go to <span class="breadcrumb">Settings &gt; Users</span>, 4711.</p>',
            "Go to Settings > Users, 4711",
        ),
        (
            '<div class="breadcrumb-area"><h4>Opening hours</h4><a href="/">Home</a>'
            "</div>",
            "Opening hours",
        ),
        ('<div class="content with-breadcrumbs"><a href="/">A</a> b</div>', "b"),
        (
            f'<div class="breadcrumbs"><a href="/">A</a>{"Cats sleep. " * 40}</div>',
            "Cats sleep.",
        ),
        (
            '<p>First press <a href="/s">Start</a> <i class="breadcrumb-sep">&gt;</i> '
            "and then hold the other button until the lamp goes out. Count to ten, and "
            "let it go, or the dog will hear it.</p>",
            "First press",
        ),
        ('<p><a href="/s">Go</a> <i class="breadcrumb-sep"></i> now</p>', "now"),
        # One name has to say both, and there has to be something to press.
        (
            '<div class="recipe cookie notice"><p>Oats</p><button>Print</button></div>',
            "Oats",
        ),
        ('<div id="cookie-settings"><p>Set it</p><button>Copy</button></div>', "Set"),
        ('<div id="cookie-notice"><p>The law</p></div>', "The law"),
        (
            '<div class="cookie-notice"><button>Print</button><p>'
            f'Article one. {"On cookies. " * 500}</p></div>',
            "Article one",
        ),
        # Solutions and definitions open on a click as well.
        ('<div role="dialog"><button>×</button><p>It is 42.</p></div>', "It is 42"),
        ("<dialog open><p>Write to us</p><textarea></textarea></dialog>", "Write"),
        (
            f'<div role="dialog"><input><p>Part one. {"Fill it in. " * 500}</p></div>',
            "Part one",
        ),
        (
            '<div role="dialog"><input type="radio"><p>What is it?</p></div>',
            "What is it",
        ),
        # Hidden, or empty, or without a name of its own: all three.
        ('<a aria-hidden="true" href="/x">Read more</a>', "Read more"),
        ('<a aria-hidden="true" href="/x"><img src="s.png" alt="A dog"></a>', "/x"),
        ('<a aria-hidden="true" id="install" href="/x"></a>', "/x"),
        ('<a href="/gallery"></a>', "/gallery"),
    ],
)
def test_content_that_looks_like_it_stays(kept: str, words: str) -> None:
    assert words in _text(f"{kept}<div>{_PROSE}</div>")


@pytest.mark.parametrize(
    "begins", ["<h1>Dogs</h1>", "<h3>Dogs</h3>", f"<p>{'About all the dogs. ' * 4}</p>"]
)
@pytest.mark.parametrize("part", [_COOKIES, _TOP, _MENU, _TRAIL])
def test_after_the_content_has_begun_everything_stays(begins: str, part: str) -> None:
    said = " ".join(BeautifulSoup(part, "html.parser").get_text(" ").split()[:1])
    assert said in _text(f"{begins}{part}{_PROSE}").replace("*", "")


def test_what_nobody_sees_is_not_the_beginning() -> None:
    unseen = f"<!-- {_PROSE} --><script>{'x' * 99}</script><style>{'y' * 99}</style>"
    noscript = f"<noscript>{'Please turn it on. ' * 9}</noscript>"
    text = _text(f"{unseen}{noscript}{_MENU}<h1>Dogs</h1>{_PROSE}")
    assert text.startswith("# Dogs")


@pytest.mark.parametrize("footer", ["", _FOOTER])
@pytest.mark.parametrize(
    ("page", "words"),
    [
        (f"<nav><ul>{_links(60, 'Topic')}</ul></nav>", "Topic 59"),
        (f"<nav>{_links(60, 'Topic')}</nav><h1>Benefits</h1>", "Topic 59"),
        (f"<header>{_links(60, 'Topic')}</header>{_MENU}<p>Contents</p>", "Topic 59"),
        (f'<div role="dialog"><input>{"Dogs. " * 200}</div>', "Dogs."),
        (_COOKIES, "Accept all cookies"),
        (
            f'<div id="cookie-notice"><button>{"Yes to all. " * 60}</button></div>'
            f"<nav>{_links(60, 'Topic')}</nav><p>Contents</p>",
            "Topic 59",
        ),
    ],
)
def test_a_page_with_little_else_keeps_it(page: str, words: str, footer: str) -> None:
    # The footer is dropped later on, so it does not count as something left.
    assert words in _text(page + footer)


def test_a_short_page_still_loses_its_cookie_notice() -> None:
    text = _text(f"{_COOKIES}{_MENU}<h1>Opening hours</h1><p>Nine to five.</p>")
    assert "cookies" not in text
    assert "Nine to five." in text


def test_a_short_page_under_a_long_menu() -> None:
    note = "<p>" + "Dogs bark. " * 60 + "</p>"
    text = _text(f"<nav>{_links(300, 'Chapter')}</nav>{note}")
    assert text.startswith("Dogs bark.")


def test_in_marked_content_menus_and_dialogs_stay() -> None:
    inside = f"{_COOKIES}{_TRAIL}<nav><a href='/a'>About aspirin</a></nav>"
    text = _text(f"{_TOP}<main>{inside}<h1>Aspirin</h1>{_SEARCH}{_PROSE}</main>")
    assert "Health" not in text
    assert "cookies" not in text
    assert "You are here" not in text
    assert "About aspirin" in text
    assert "Search in: books" in text


def test_the_banner_of_the_site_goes_from_marked_content() -> None:
    header = "<header><a href='/x'>Version 2</a></header>"
    text = _text(f"<div role='main'>{_TOP}{header}<h1>Functions</h1>{_PROSE}</div>")
    assert text.startswith("[Version 2](/x) # Functions")


def test_the_name_of_a_section_does_not_change() -> None:
    anchor = '<a id="user-content-install" aria-hidden="true" href="#install"></a>'
    html = f"<body><h2>{anchor}Install it</h2>{_PROSE}</body>"
    soup = select_main_content(BeautifulSoup(html, "html.parser"))
    assert soup.find(id="user-content-install")


def test_every_way_to_read(tmp_path: Path) -> None:
    pages: Dict[str, str] = {
        "Dogs": f"{_COOKIES}{_TOP}{_TRAIL}<div><h1>Dogs</h1>{_PROSE}</div>"
    }
    _write(tmp_path, "site", pages)
    ops, zim = make_zim_ops(str(tmp_path)), str(tmp_path / "site.zim")
    read = [
        ops.get_zim_entry_data(zim, "Dogs")["content"],
        ops.get_entry_summary_data(zim, "Dogs")["summary"],
        ops.search_zim_file_data(zim, "lead parks")["results"][0]["snippet"],
    ]
    for text in read:
        assert "Dogs must be" in text.replace("**", "")
        assert "cookies" not in text
        assert "Health" not in text
        assert "You are here" not in text


_NOTICE = "<div id='cookie-banner'><button></button>"
_PAGES = {
    "trails": "<div>" + "<span class='breadcrumb'>x</span>" * 8_000 + "</div>",
    "separators": "<div>" + "<i class='breadcrumb-sep'></i>" * 8_000 + "</div>",
    "cells": "<table>" + "<tr><td class=breadcrumb></td></tr>" * 9_000 + "</table>",
    "nested notices": _NOTICE * 200 + "<i>x</i>" * 4_000 + "</div>" * 200,
    "nested headers": "<header>" * 400 + "<i></i>" * 9_000 + "</header>" * 400,
    "nested dialogs": "<div role=dialog>" * 400 + "<i></i>" * 9_000 + "</div>" * 400,
    "links to one place": "<p><a href='#c'>x</a></p>" * 4_000 + "<div id=c>x</div>",
    "nested links": "<nav>" + "<a href='#a'>b" * 300 + "</nav>",
    "menus": _MENU * 2_000,
    "hidden links": "<a aria-hidden='true' href='#'></a>" * 8_000,
}


@pytest.mark.parametrize("kind", _PAGES)
@pytest.mark.parametrize("whole_page", [True, False])
def test_a_large_page_is_not_slowed_down(kind: str, whole_page: bool) -> None:
    html = f"<body><div>{_PAGES[kind]}{_PROSE}</div></body>"
    soup = BeautifulSoup(html, "html.parser")
    started = time.perf_counter()
    strip_site_furniture(soup, whole_page=whole_page)
    assert time.perf_counter() - started < 3
