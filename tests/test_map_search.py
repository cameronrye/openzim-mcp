"""``zim_search`` on a map finds what is on it, not only its town pages (#524)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List

import pytest

from openzim_mcp.mapindex import registry
from openzim_mcp.mapindex.builder import build_map_index
from openzim_mcp.mapindex.registry import MapIndexes
from openzim_mcp.zim_operations import ZimOperations
from tests._map_archive_helpers import write_zim
from tests.conftest_v2_fixtures import make_zim_ops
from tests.test_map_index_questions import _rows as map_rows
from tests.test_mcp_session import session_for

ARTICLE = """<html><head><title>Bakeries of the north</title></head><body>
<h1>Bakeries of the north</h1><p>Northam has had a hospital and bakeries since
1850, and bread from near Ruritania is what the town is known for.</p></body></html>"""


@pytest.fixture(scope="module")
def map_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return write_zim(tmp_path_factory.mktemp("map") / "maps_en_two.zim", map_rows())


@pytest.fixture(scope="module")
def indexed_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A map that has articles and a full-text index too, as StreetZim's do."""
    rows = [*map_rows(), ("wiki/bread", "Bakeries of the north", "text/html", ARTICLE)]
    path = tmp_path_factory.mktemp("sz") / "streetzim-two.zim"
    return write_zim(path, rows, indexed=True)


@pytest.fixture
def ops(map_zim: Path) -> ZimOperations:
    return make_zim_ops(str(map_zim.parent))


def titles(found: Any) -> List[str]:
    return [row["title"] for row in found["results"]]


class TestByName:
    def test_a_shop_is_found_with_its_position(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "cafe uno")
        (row,) = found["results"]
        assert row["title"] == "Cafe Uno"
        assert row["snippet"] == "cafe, near Northam: 46.50100, 15.00000"
        assert (row["lat"], row["lon"]) == pytest.approx((46.501, 15.0), abs=1e-4)
        assert found["total"] == 1
        assert found["done"] is True
        assert "reason" not in found["_meta"]

    def test_the_path_can_be_read(self, ops: ZimOperations, map_zim: Path) -> None:
        (row,) = ops.search_zim_file_data(str(map_zim), "Cafe Uno")["results"]
        assert "Cafe Uno (cafe)" in ops.get_zim_entry(str(map_zim), row["path"])

    def test_streets_of_one_name_are_told_apart(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "High Street")
        assert sorted(row["snippet"].split(":")[0] for row in found["results"]) == [
            "street, near Northam",
            "street, near Southam",
        ]

    def test_a_town_page_comes_first_and_only_once(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "Northam")
        assert [row["path"] for row in found["results"]] == ["search/Northam"]

    def test_a_town_without_a_page_comes_before_what_is_named_after_it(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "Southam")
        assert titles(found)[0] == "Southam"
        assert found["results"][0]["snippet"].startswith("town: 46.0")

    def test_the_town_can_be_said(self, ops: ZimOperations, map_zim: Path) -> None:
        for query in ("High Street, Southam", "where is High Street Southam?"):
            (row,) = ops.search_zim_file_data(str(map_zim), query)["results"]
            assert "near Southam" in row["snippet"]

    def test_a_miss_says_the_map_was_searched(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "Zzyzx")
        assert found["results"] == []
        assert found["total"] == 0
        assert found["_meta"]["reason"] == "0_hits"
        assert "titles" not in found["_meta"]["hint"]
        assert "what is near" in found["_meta"]["hint"]


class TestByKind:
    def test_near_a_place(self, ops: ZimOperations, map_zim: Path) -> None:
        found = ops.search_zim_file_data(str(map_zim), "hospitals near Northam")
        assert titles(found) == [
            "Middle Hospital",
            "Lower Hospital",
            "Southam Hospital",
        ]
        first = found["results"][0]["snippet"]
        assert first.startswith("hospital, 33.4 km S of Northam: 46.2")
        assert (found["total"], found["done"]) == (3, True)

    def test_in_a_town_is_near_it(self, ops: ZimOperations, map_zim: Path) -> None:
        found = ops.search_zim_file_data(str(map_zim), "bakeries in Northam")
        assert titles(found) == ["Good Bread"]

    def test_a_kind_alone_is_looked_for_on_the_whole_map(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "hospitals")
        assert len(titles(found)) == 3
        assert "near <place>" in found["_meta"]["hint"]

    def test_an_unknown_place_is_named(self, ops: ZimOperations, map_zim: Path) -> None:
        found = ops.search_zim_file_data(str(map_zim), "hospitals near Zzyzx")
        assert found["results"] == []
        assert "Zzyzx" in found["_meta"]["hint"]


@pytest.mark.parametrize("query", ["Hut", "hostels near Northam", "hostels"])
def test_pages_do_not_repeat_or_drop_rows(
    ops: ZimOperations, map_zim: Path, query: str
) -> None:
    seen: List[str] = []
    offset = 0
    for _ in range(9):
        page = ops.search_zim_file_data(str(map_zim), query, limit=7, offset=offset)
        assert page["page_info"]["returned_count"] == len(page["results"])
        seen += titles(page)
        if page["done"]:
            assert page["next_cursor"] is None
            assert page["total"] == 30
            break
        assert page["page_info"]["total_is_lower_bound"] is True
        assert page["next_cursor"]
        offset = page["page_info"]["next_offset"]
    assert len(seen) == 30
    assert sorted(set(seen)) == [f"Hut {n:02}" for n in range(30)]


def test_past_the_end_is_an_empty_last_page(ops: ZimOperations, map_zim: Path) -> None:
    page = ops.search_zim_file_data(str(map_zim), "Hut", limit=10, offset=40)
    assert (page["results"], page["done"], page["total"]) == ([], True, 30)


class TestAMapWithoutAnIndex:
    @pytest.fixture(autouse=True)
    def _large(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 0)

    def test_titles_are_searched_and_it_says_so(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "Northam")
        assert [row["path"] for row in found["results"]] == ["search/Northam"]
        assert found["_meta"]["reason"] == "no_xapian_index"
        assert "build map-index maps_en_two.zim" in found["_meta"]["hint"]
        assert str(map_zim.parent) not in found["_meta"]["hint"]

    def test_a_miss_says_so_too(self, ops: ZimOperations, map_zim: Path) -> None:
        found = ops.search_zim_file_data(str(map_zim), "Cafe Uno")
        assert found["results"] == []
        assert found["_meta"]["reason"] == "no_xapian_index"
        assert found["_meta"]["hint"] == (
            "Only the pages of its towns were searched by name. This map is too large "
            "to index while answering. `openzim-mcp build map-index maps_en_two.zim`, "
            "run once where the server is, makes all of it searchable."
        )

    def test_the_tiles_still_answer_what_is_near(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "cafes near Northam")
        assert titles(found) == ["Cafe Uno"]
        # There may be more further out.
        assert found["page_info"]["total_is_lower_bound"] is True
        assert "build map-index" in found["_meta"]["hint"]

    def test_a_built_index_is_used(self, tmp_path: Path) -> None:
        zim = write_zim(tmp_path / "map.zim", map_rows())
        build_map_index(zim)
        found = make_zim_ops(str(tmp_path)).search_zim_file_data(str(zim), "Cafe Uno")
        assert titles(found) == ["Cafe Uno"]


class TestWithFullText:
    def test_articles_are_found_as_before(self, indexed_zim: Path) -> None:
        ops = make_zim_ops(str(indexed_zim.parent))
        found = ops.search_zim_file_data(str(indexed_zim), "bread")
        assert "wiki/bread" in [row["path"] for row in found["results"]]
        assert "lat" not in found["results"][0]

    def test_the_map_answers_what_no_article_does(self, indexed_zim: Path) -> None:
        ops = make_zim_ops(str(indexed_zim.parent))
        found = ops.search_zim_file_data(str(indexed_zim), "Uno")
        assert titles(found) == ["Cafe Uno"]

    def test_a_question_for_the_map_is_asked_of_it(self, indexed_zim: Path) -> None:
        ops = make_zim_ops(str(indexed_zim.parent))
        found = ops.search_zim_file_data(str(indexed_zim), "hospitals near Northam")
        assert titles(found)[0] == "Middle Hospital"

    def test_a_place_it_does_not_know_is_left_to_the_articles(
        self, indexed_zim: Path
    ) -> None:
        ops = make_zim_ops(str(indexed_zim.parent))
        found = ops.search_zim_file_data(str(indexed_zim), "bakeries near Ruritania")
        assert "wiki/bread" in [row["path"] for row in found["results"]]


def test_a_filtered_search_is_of_entries_not_of_the_map(
    ops: ZimOperations, map_zim: Path
) -> None:
    found = ops.search_with_filters_data(
        str(map_zim), "Cafe Uno", namespace="C", limit=5
    )
    assert found["results"] == []
    assert found["_meta"]["reason"] == "no_xapian_index"


def test_searching_every_archive_does_not_start_an_index(
    ops: ZimOperations, map_zim: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: List[bool] = []
    real = MapIndexes.get

    def get(self: MapIndexes, archive: Any, path: Any, *, start: bool = True) -> Any:
        started.append(start)
        return real(self, archive, path, start=start)

    monkeypatch.setattr(MapIndexes, "get", get)
    for query in ("Cafe Uno", "hospitals near Northam", "hospitals"):
        ops.search_all_data(query)
    assert started
    assert not any(started)
    (row,) = ops.search_all_data("Cafe Uno")["results"]
    assert "Search this archive alone" in row["result"]["_meta"]["hint"]
    # Once there is one it is used.
    ops.search_zim_file_data(str(map_zim), "Cafe Uno")
    (row,) = ops.search_all_data("Cafe Uno")["results"]
    assert titles(row["result"]) == ["Cafe Uno"]


@pytest.mark.asyncio
async def test_a_client_gets_the_map_not_the_page_of_the_town(map_zim: Path) -> None:
    # The tool puts an exact title first, and "Northam" is one.
    async with session_for(map_zim.parent, "advanced") as session:
        for query, first in (
            ("hospitals near Northam", "Middle Hospital"),
            ("Cafe Uno", "Cafe Uno"),
            ("Northam", "Northam"),
        ):
            arguments = {"query": query, "zim_file_path": str(map_zim)}
            result = await session.call_tool("zim_search", arguments)
            found = json.loads("".join(block.text for block in result.content))
            assert titles(found)[0] == first
            assert found["results"][0]["path"]


@pytest.mark.asyncio
async def test_simple_mode_lists_them(map_zim: Path) -> None:
    async with session_for(map_zim.parent, "simple") as session:
        arguments = {"query": "search for Cafe Uno", "zim_file_path": str(map_zim)}
        result = await session.call_tool("zim_query", arguments)
        answer = "".join(block.text for block in result.content)
        assert "cafe, near Northam: 46.50100, 15.00000" in answer
        assert "only titles were searched" not in answer
