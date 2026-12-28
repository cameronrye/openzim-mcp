"""An address typed as the archive stores it opens, capitals and all.

The simple tool reads a question in lower case, and an address is only found
in the case it was stored in.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest
from libzim.writer import Creator

from openzim_mcp import zim_operations
from openzim_mcp.simple_tools import SimpleToolsHandler
from tests.conftest_v2_fixtures import _HtmlItem, make_zim_ops

_PAGES = {
    "index/loops-p6RR": "Loops repeat.",
    "Icelandic Primer.5424": "The primer itself.",
    "index/book_5424": "About the primer.",
    "videos/o91N/Notes": "Notes on a video.",
}


@pytest.fixture(scope="module")
def zim(tmp_path_factory: pytest.TempPathFactory) -> str:
    path = tmp_path_factory.mktemp("addresses") / "a.zim"
    with Creator(str(path)).config_indexing(True, "eng") as creator:
        for at, text in _PAGES.items():
            title = "Icelandic Primer" if "5424" in at else "A video"
            creator.add_item(_HtmlItem(at, title, f"<h1>{text}</h1><p>{text}</p>"))
    return str(path)


def _ask(zim: str, question: str) -> str:
    handler = SimpleToolsHandler(make_zim_ops(str(Path(zim).parent)))
    return str(handler.handle_zim_query(question, zim))


@pytest.mark.parametrize(
    "question",
    ["get article {}", 'get article "{}"', "summary of {}", "structure of {}"],
)
@pytest.mark.parametrize("address", _PAGES)
def test_an_address_opens_its_own_page(zim: str, question: str, address: str) -> None:
    assert _PAGES[address] in _ask(zim, question.format(address))


def test_a_name_in_any_case_still_finds_its_page(zim: str) -> None:
    assert "primer" in _ask(zim, "get article ICELANDIC primer")


def test_an_address_the_archive_lacks_is_not_found(zim: str) -> None:
    assert "not found" in _ask(zim, "get article Index/Loops-P6RR").lower()


def test_an_archive_outside_the_allowed_folders_is_never_opened(
    zim: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: List[object] = []
    real = zim_operations.zim_archive

    def spy(path: Path) -> object:
        opened.append(path)
        return real(path)

    monkeypatch.setattr(zim_operations, "zim_archive", spy)
    handler = SimpleToolsHandler(make_zim_ops(str(tmp_path)))
    answer = str(handler.handle_zim_query("get article index/loops-p6RR", zim))
    assert "Loops repeat." not in answer
    assert opened == []
