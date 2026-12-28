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
from tests._map_archive_helpers import TILE_MIME, place_page, point_tiles, write_zim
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


def every_page(path: Path, query: str, limit: int) -> List[Any]:
    """Titles and snippets from the first page to the last, none of them twice."""
    ops = make_zim_ops(str(path.parent))
    seen: List[Any] = []
    offset = 0
    while True:
        page = ops.search_zim_file_data(str(path), query, limit=limit, offset=offset)
        seen += [(row["title"], row["snippet"]) for row in page["results"]]
        if page["done"] or "next_offset" not in page["page_info"]:
            break
        # Only the last page may be short.
        assert len(page["results"]) == limit
        offset = page["page_info"]["next_offset"]
    assert len(seen) == len(set(seen))
    return seen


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

    def test_a_kind_the_map_does_not_have(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "beaches near Northam")
        assert found["results"] == []
        assert found["_meta"]["hint"] == (
            "Nothing found for `beaches` near Northam, or anywhere else on this map."
        )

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


class TestPagesAndPlacesTogether:
    """A map with three town pages, and shops that share a town's name."""

    @pytest.fixture(scope="class")
    @staticmethod
    def ash_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
        towns = {"Ashton": 46.5, "Ashton Green": 46.4, "Ashton Vale": 46.3}
        towns.update({"Birch End": 46.2, "Birch Hill": 46.1, "Birch Lane": 46.0})
        layers = {
            "place": [
                (lat, 15.0, {"name": name, "class": "town"})
                for name, lat in towns.items()
            ],
            "poi": [
                *(
                    (46.5 + n / 1_000, 15.0, {"name": "Ashton", "class": kind})
                    for n, kind in enumerate(("bank", "cafe", "pub"), start=1)
                ),
                (46.505, 15.0, {"name": "Ashtan", "class": "bar"}),
                (46.506, 15.0, {"class": "toilets"}),
            ],
        }
        rows: List[Any] = [
            (f"search/{name}", name, "text/html", place_page(name, lat, 15.0))
            for name, lat in towns.items()
        ]
        rows += [*point_tiles(layers, 14), ("tiles/0/0/0.pbf", "0", TILE_MIME, b"")]
        return write_zim(tmp_path_factory.mktemp("ash") / "maps_en_ash.zim", rows)

    def test_a_page_of_results_runs_from_one_into_the_other(
        self, ash_zim: Path
    ) -> None:
        ops = make_zim_ops(str(ash_zim.parent))
        whole = ops.search_zim_file_data(str(ash_zim), "Ashton", limit=20)
        paths = [row["path"] for row in whole["results"]]
        assert paths[0] == "search/Ashton"
        pages = [path for path in paths if path.startswith("search/")]
        assert paths[: len(pages)] == pages
        # The three shops called so, then the towns with it in their name.
        titles = [row["title"] for row in whole["results"]]
        assert titles[len(pages) :] == ["Ashton"] * 3 + ["Ashton Vale", "Ashton Green"]
        for limit in (1, 2, 4):
            seen: List[str] = []
            while True:
                page = ops.search_zim_file_data(
                    str(ash_zim), "Ashton", limit=limit, offset=len(seen)
                )
                assert len(page["results"]) <= limit
                seen += [row["snippet"] for row in page["results"]]
                if page["done"]:
                    break
                assert page["page_info"]["next_offset"] == len(seen)
            assert seen == [row["snippet"] for row in whole["results"]]

    @pytest.mark.parametrize("limit", [1, 2, 3, 5, 20])
    def test_villages_that_share_a_page_do_not_hide_the_shops(
        self, tmp_path: Path, limit: int
    ) -> None:
        layers = {
            "place": [
                (46.5 - n / 10, 15.0, {"name": "Xanadu", "class": "village"})
                for n in range(4)
            ],
            "poi": [
                (46.6 + n / 1_000, 15.0, {"name": "Xanadu", "class": "cafe"})
                for n in range(8)
            ],
        }
        page = place_page("Xanadu", 46.5, 15.0)
        path = write_zim(
            tmp_path / "maps_en_x.zim",
            [
                ("search/Xanadu", "Xanadu", "text/html", page),
                *point_tiles(layers, 14),
                ("tiles/0/0/0.pbf", "0", TILE_MIME, b""),
            ],
        )
        assert len(every_page(path, "Xanadu", limit)) == 1 + 8

    @pytest.mark.parametrize("limit", [10, 15, 50])
    def test_more_town_pages_than_a_title_search_gives(
        self, tmp_path: Path, limit: int
    ) -> None:
        towns = {f"Newtown {n:02}": 46.0 + n / 100 for n in range(60)}
        layers = {
            "place": [
                (lat, 15.0, {"name": name, "class": "town"})
                for name, lat in towns.items()
            ],
            "poi": [
                (46.5 + n / 1_000, 15.2, {"name": f"Newtown Cafe {n}", "class": "cafe"})
                for n in range(5)
            ],
        }
        rows: List[Any] = [
            (f"search/{name}", name, "text/html", place_page(name, lat, 15.0))
            for name, lat in towns.items()
        ]
        rows += [*point_tiles(layers, 14), ("tiles/0/0/0.pbf", "0", TILE_MIME, b"")]
        path = write_zim(tmp_path / "maps_en_new.zim", rows)
        found = every_page(path, "Newtown", limit)
        assert len(found) == 60 + 5
        assert {title for title, _snippet in found} >= {*towns, "Newtown Cafe 4"}

    @pytest.mark.parametrize("indexed", [True, False])
    @pytest.mark.parametrize("name", ["Ashto", "Birch"])
    def test_town_pages_are_paged_too(
        self,
        ash_zim: Path,
        name: str,
        indexed: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if not indexed:
            monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 0)
        ops = make_zim_ops(str(ash_zim.parent))
        seen: List[str] = []
        for offset in range(9):
            page = ops.search_zim_file_data(str(ash_zim), name, limit=1, offset=offset)
            seen += titles(page)
            if page["done"]:
                break
        assert len({title for title in seen if title.startswith(name)}) == 3

    def test_a_near_miss_for_a_town_gives_way_to_a_real_match(
        self, ash_zim: Path
    ) -> None:
        ops = make_zim_ops(str(ash_zim.parent))
        assert titles(ops.search_zim_file_data(str(ash_zim), "Ashtan")) == ["Ashtan"]

    def test_what_is_near_a_town_is_not_the_town(self, ash_zim: Path) -> None:
        ops = make_zim_ops(str(ash_zim.parent))
        found = ops.search_zim_file_data(str(ash_zim), "what is near Ashton", limit=20)
        towns = {row["title"] for row in found["results"] if "town, " in row["snippet"]}
        assert towns == {f"Ashton {n}" for n in ("Green", "Vale")} | {
            f"Birch {n}" for n in ("End", "Hill", "Lane")
        }
        about = [row["snippet"].split(",")[0] for row in found["results"]]
        assert {"bank", "cafe", "pub", "bar"} <= set(about)

    def test_a_thing_without_a_name_says_what_it_is(self, ash_zim: Path) -> None:
        ops = make_zim_ops(str(ash_zim.parent))
        found = ops.search_zim_file_data(str(ash_zim), "toilets near Ashton")
        assert titles(found) == ["Unnamed toilets"]


def test_streets_are_listed_only_when_asked_for(
    ops: ZimOperations, map_zim: Path
) -> None:
    found = ops.search_zim_file_data(str(map_zim), "what is near Northam", limit=50)
    assert "Cafe Uno" in titles(found)
    assert "High Street" not in titles(found)
    asked = ops.search_zim_file_data(str(map_zim), "streets near Northam", limit=50)
    assert "High Street" in titles(asked)


class TestAMapWithoutAnIndex:
    @pytest.fixture(autouse=True)
    def _large(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 0)

    def test_titles_are_searched_and_it_says_so(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        for query in ("Northam", "where is Northam?"):
            found = ops.search_zim_file_data(str(map_zim), query)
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
        nothing = ops.search_zim_file_data(str(map_zim), "beaches near Northam")
        assert nothing["_meta"]["hint"].startswith(
            "Nothing found for `beaches` near Northam."
        )
        # There may be more further out.
        assert found["page_info"]["total_is_lower_bound"] is True
        assert "build map-index" in found["_meta"]["hint"]

    def test_the_town_itself_does_not_end_the_list(self, tmp_path: Path) -> None:
        # Two cafes in the town, and three a few kilometres out.
        cafes = [46.501, 46.502, 46.53, 46.531, 46.532]
        layers = {
            "place": [(46.5, 15.0, {"name": "Northam", "class": "town"})],
            "poi": [
                (lat, 15.0, {"name": f"Cafe {lat}", "class": "cafe"}) for lat in cafes
            ],
        }
        path = write_zim(
            tmp_path / "maps_en_n.zim",
            [
                (
                    "search/Northam",
                    "Northam",
                    "text/html",
                    place_page("Northam", 46.5, 15.0),
                ),
                *point_tiles(layers, 14),
                ("tiles/0/0/0.pbf", "0", TILE_MIME, b""),
            ],
        )
        assert len(every_page(path, "what is near Northam", 2)) == 5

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

    def test_directions_to_a_place_it_does_not_know_say_so(
        self, indexed_zim: Path
    ) -> None:
        # No article can give directions, so there is nothing to leave to them.
        ops = make_zim_ops(str(indexed_zim.parent))
        for query in ("directions from Northam to Zzyzx", "walk from Zzyzx to Northam"):
            answer = ops.answer_map_question(str(indexed_zim), query)
            assert answer is not None
            assert 'No place called "Zzyzx" on this map' in answer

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
