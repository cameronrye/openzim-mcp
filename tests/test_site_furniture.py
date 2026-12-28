"""Menus, cookie notices and pop-ups of copied websites are not the page.

Most copied sites mark their content, and only that is read. These do not, or
put a trail of links inside it. The markup here is that of real archives:
citizensinformation.ie, shamela.ws, lesscss.org and a Stack Exchange site.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Dict

import pytest
from bs4 import BeautifulSoup

from openzim_mcp.content_processor import ContentProcessor, select_main_content
from tests.conftest_v2_fixtures import make_zim_ops
from tests.test_whole_library_details import _write

_PROSE = "<p>" + "Dogs must be kept on a lead in public parks. " * 8 + "</p>"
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


def _text(body: str) -> str:
    soup = BeautifulSoup(f"<html><body>{body}</body></html>", "html.parser")
    text = ContentProcessor()._render_soup_to_text(
        select_main_content(soup), compact=False
    )
    return " ".join(text.split())


@pytest.mark.parametrize(
    ("furniture", "words"),
    [
        (_COOKIES, "cookies"),
        (_COOKIE_CHOICES, "preferences"),
        (
            '<div id="onetrust-consent-sdk"><p>Cookies?</p><button>OK</button></div>',
            "OK",
        ),
        (
            '<div class="CookieConsent"><p>Biscotti</p><a role="button">Si</a></div>',
            "Si",
        ),
        (
            '<form id="cookie-settings"><p>Biscotti</p><input type="submit"></form>',
            "Biscotti",
        ),
        (_TOP, "Health"),
        (_MENU, "Money"),
        ('<div role="navigation"><a href="/x">Users</a></div>', "Users"),
        (
            '<header class="site-header"><a href="./">Lifehacks</a></header>',
            "Lifehacks",
        ),
        (_TRAIL, "You are here"),
        (
            '<ol class="breadcrumb"><li><a href="/">Start</a></li><li>Dogs</li></ol>',
            "Start",
        ),
        ('<p aria-label="Breadcrumb"><a href="/">Start</a> / Dogs</p>', "Start"),
        (
            '<ol itemtype="https://schema.org/BreadcrumbList"><li>Start</li></ol>',
            "Start",
        ),
        (
            '<div class="modal fade" role="dialog"><p>Search in: books</p></div>',
            "books",
        ),
        ('<div aria-modal="true"><p>Contact us</p></div>', "Contact"),
        ("<dialog><p>Download the app</p></dialog>", "Download"),
        ('<a class="invisible" href="#c">Skip navigation</a>', "Skip"),
    ],
)
def test_furniture_is_left_out(furniture: str, words: str) -> None:
    content = f'<div id="c"><h1>Dog rules</h1>{_PROSE}</div>'
    assert words in _text(f"{furniture}<p>x</p>") or words == "Skip"
    text = _text(furniture + content)
    assert text.startswith("# Dog rules Dogs must be kept") and words not in text
    # Whichever side it stands on.
    assert words not in _text(content + furniture) or words == "Skip"


@pytest.mark.parametrize(
    ("kept", "words"),
    [
        # A wiki puts the title of the page in its header.
        ("<header><h1>Dogs</h1><nav><a href='/t'>Talk</a></nav></header>", "# Dogs"),
        # And one site puts it in the menu.
        ("<nav><a href='/'>Back</a><h1>Summer</h1></nav>", "# Summer"),
        # A list of posts, each with its own.
        ("<div><header><h2>A post</h2></header><p>About dogs.</p></div>", "A post"),
        # Where a place is.
        (
            '<div><span class="ext-geocrumbs-breadcrumbs"><a href="E">Europe</a> &gt; '
            "Spain</span></div>",
            "Europe",
        ),
        (
            '<div class="cookie-recipe"><p>Oat biscuits</p><button>Print</button></div>',
            "Oat",
        ),
        (
            '<h2 id="cookie-banner">The cookie banner</h2><p>Is a law.</p>',
            "The cookie banner",
        ),
        (
            '<div class="consent-form"><p>I agree</p><button>Sign</button></div>',
            "agree",
        ),
        (
            '<section class="cookie-law"><button>Print</button><p>'
            f'Article one. {"On cookies. " * 500}</p></section>',
            "Article one",
        ),
        (
            '<div><article><span class="breadcrumb">Home</span> A short note.'
            "</article><article>Another.</article></div>",
            "A short note",
        ),
        # Hidden, or empty, or no link: one of these alone is not enough.
        ('<a aria-hidden="true" href="/x">Read more</a>', "Read more"),
        ('<a href="/gallery"></a>', "/gallery"),
        # "xc" is a page of its own, not the place "c" on this one.
        ('<a href="xc">Next page</a>', "Next page"),
        ("<dialog open><p>Read this first</p></dialog>", "Read this"),
        ('<p><a href="#c">Chapter one</a> begins here.</p>', "Chapter one"),
        ('<p><a href="#n1">Note 1</a></p><p id="n1">A note.</p>', "Note 1"),
        (f'<div class="breadcrumbs">{_PROSE}</div>', "on a lead"),
    ],
)
def test_content_that_looks_like_it_stays(kept: str, words: str) -> None:
    assert words in _text(f'{kept}<div id="c"><p>{"Woof. " * 90}</p></div>')


def test_a_short_page_under_a_long_menu() -> None:
    links = "".join(f'<li><a href="/{n}">Chapter {n}</a></li>' for n in range(300))
    note = "<p>" + "Dogs bark. " * 60 + "</p>"
    assert _text(f"<nav>{links}</nav>{note}").startswith("Dogs bark.")


@pytest.mark.parametrize(
    "around", ["<header>{}</header>", "<div class='breadcrumb'>{}</div>"]
)
def test_a_menu_in_other_furniture_counts_once(around: str) -> None:
    menu = around.format(f"<nav>{'Dog breeds ' * 27}</nav>")
    assert _text(f"{menu}<p>{'Dogs bark. ' * 32}</p>").startswith("Dogs bark.")


def test_two_links_past_the_menus() -> None:
    skips = "".join(f'<a href="#c">{to}</a>' for to in ("To content", "To the text"))
    text = _text(f'{skips}<div id="c"><h1>Dog rules</h1>{_PROSE}</div>')
    assert text.startswith("# Dog rules")


def test_a_page_that_says_it_shows_a_notice_is_not_the_notice() -> None:
    page = f"<h1>Dogs</h1><p>Dogs bark.</p><button>Print</button>{_MENU}"
    html = f'<html><body class="cookie-notice-shown">{page}</body></html>'
    text = select_main_content(BeautifulSoup(html, "html.parser")).get_text()
    assert "Dogs bark." in text
    assert "Money and Tax" not in text


def test_a_page_that_is_a_menu_keeps_it() -> None:
    links = "".join(f'<li><a href="/{n}">Chapter {n}</a></li>' for n in range(20))
    assert "Chapter 19" in _text(f"<nav><ul>{links}</ul></nav><p>Contents</p>")
    split = f"<nav>{links}</nav><header>{links}</header><nav>{links}</nav>"
    assert "Chapter 19" in _text(f"{split}<p>Contents</p>")


def test_inside_marked_content_only_what_is_surely_furniture_goes() -> None:
    inside = f"{_COOKIES}{_TRAIL}<nav><a href='/a'>About aspirin</a></nav>"
    text = _text(f"{_TOP}<main>{inside}<h1>Aspirin</h1>{_PROSE}</main>")
    assert "Health" not in text and "cookies" not in text
    assert "You are here" not in text and "About aspirin" in text


def test_the_banner_of_the_site_goes_wherever_it_is() -> None:
    header = "<header><p>First published in 2019</p></header>"
    text = _text(f"<div role='main'>{_TOP}{header}<h1>Functions</h1>{_PROSE}</div>")
    assert text.startswith("First published in 2019 # Functions")


def test_a_link_nobody_sees_is_left_out() -> None:
    trap = '<a aria-hidden="true" href="https://x.org/trap?id=1"></a>'
    icon = '<a aria-hidden="true" href="/big.png"><img src="s.png" alt="A dog"></a>'
    text = _text(f"{trap}<h1>Dogs</h1>{icon}{_PROSE}")
    assert "trap" not in text
    assert "big.png" in text


def test_every_way_to_read(tmp_path: Path) -> None:
    pages: Dict[str, str] = {
        "Dogs": f'{_COOKIES}{_TOP}{_TRAIL}<div id="c"><h1>Dogs</h1>{_PROSE}</div>'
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
        assert "cookies" not in text and "Health" not in text
        assert "You are here" not in text


def test_a_large_page_is_not_slowed_down() -> None:
    crumbs = "<div>" + "<span class='breadcrumb'>x</span>" * 8_000 + "</div>"
    notice = "<div id='cookie-banner'><button></button>"
    notices = notice * 200 + "<i>x</i>" * 4_000 + "</div>" * 200
    no_notices = notices.replace("<button></button>", "")
    skips = "<a href='#c'>b</a>" * 4_000 + f"<div id='c'>{_PROSE * 400}</div>"
    deep = "<div><header>" * 300 + "x" + "</header></div>" * 300
    links = "<a href='#a'>b</a>" * 4_000
    for body in (crumbs, notices, no_notices, deep, links, skips, _MENU * 2_000):
        soup = BeautifulSoup(f"<body>{body}{_PROSE}</body>", "html.parser")
        started = time.perf_counter()
        select_main_content(soup)
        # Ten times that, where the tests are watched for coverage.
        assert time.perf_counter() - started < 3, body[:40]
