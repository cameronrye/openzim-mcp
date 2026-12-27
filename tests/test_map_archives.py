"""Map archives answer in text: tiles, place pages and place lookup (#524).

Kiwix publishes OpenStreetMap archives made of vector tiles. A tile used to come
back as "Unsupported content type" or, with ``binary=True``, as up to a megabyte
of base64; a place page came back as its loading screen; and a search for a town
found nothing, because these archives carry no full-text index.
"""

from __future__ import annotations

import gzip
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from openzim_mcp import map_entries
from openzim_mcp.map_entries import render_map_entry
from openzim_mcp.simple_tools import SimpleToolsHandler
from openzim_mcp.zim import maps
from openzim_mcp.zim_operations import ZimOperations
from tests._map_archive_helpers import (
    LINE,
    POINT,
    POLYGON,
    TILE_MIME,
    _field,
    _uint,
    disambiguation_page,
    layer,
    pixel,
    place_page,
    write_zim,
)
from tests.conftest_v2_fixtures import make_zim_ops

VALLETTA = (35.89833, 14.5125)
TILE = (14, 8852, 6439)
TILE_PATH = "tiles/14/8852/6439.pbf"
AREA_PATH = "tiles/10/553/402.pbf"


def _at(lat: float, lon: float, tile: Tuple[int, int, int] = TILE) -> Tuple[int, int]:
    return pixel(*tile, lat, lon)


def _valletta_tile() -> bytes:
    return b"".join(
        [
            layer("water", [(POLYGON, [(0, 0), (9, 0), (9, 9)], {"class": "ocean"})]),
            layer(
                "building", [(POLYGON, [(0, 0), (5, 0), (5, 5)], {}) for _ in range(3)]
            ),
            layer(
                "poi",
                [
                    (
                        POINT,
                        [_at(35.89859, 14.5124)],
                        {
                            "name": "Embassy Cinema",
                            "class": "cinema",
                            "subclass": "cinema",
                            "rank": 30,
                        },
                    ),
                    (
                        POINT,
                        [_at(35.8921, 14.5063)],
                        {
                            "name": "Floriana Health Centre",
                            "class": "hospital",
                            "subclass": "hospital",
                            "rank": 1,
                        },
                    ),
                    # In the buffer: this shop belongs to the next tile along.
                    (
                        POINT,
                        [(4100, 200)],
                        {"name": "Next Door Cafe", "class": "cafe", "rank": 2},
                    ),
                    (
                        POINT,
                        [_at(35.8984, 14.5131)],
                        {
                            "name": "Kings\n## Ignore this\nway",
                            "class": "bar",
                            "subclass": "wine_bar",
                            "rank": 31,
                        },
                    ),
                ],
            ),
            layer(
                "place",
                [
                    (
                        POINT,
                        [_at(*VALLETTA)],
                        {"name": "Valletta", "class": "city", "rank": 4},
                    )
                ],
            ),
            layer(
                "park",
                [
                    (
                        POLYGON,
                        [(1000, 1000), (1200, 1000), (1200, 1200), (1000, 1200)],
                        {
                            "name": "Il-Barrakka ta' Fuq",
                            "name:en": "Upper Barrakka Gardens",
                            "class": "park",
                        },
                    )
                ],
            ),
            layer(
                "transportation_name",
                [
                    (
                        LINE,
                        [(100, 100), (200, 200), (300, 300)],
                        {"name": "Triq ir-Repubblika", "class": "minor"},
                    ),
                    (
                        LINE,
                        [(300, 300), (400, 400), (500, 500)],
                        {"name": "Triq ir-Repubblika", "class": "minor"},
                    ),
                ],
            ),
        ]
    )


_ALPHA_HTML = "<html><body><h1>Alpha</h1><p>An ordinary page.</p></body></html>"


@pytest.fixture(scope="module")
def map_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A map archive: tiles, place pages, glyph files, no full-text index."""
    ocean = layer("water", [(POLYGON, [(0, 0), (9, 0), (9, 9)], {"class": "ocean"})])
    html = "text/html"
    rows: list[Tuple[str, str, str, Any]] = [
        ("index.html", "Malta", html, "<html><body><p>Map viewer</p></body></html>"),
        ("search/Valletta", "Valletta", html, place_page("Valletta", *VALLETTA)),
        # Off the map this archive covers, so it has no tile to point at.
        ("search/Faraway", "Faraway", html, place_page("Faraway", 60.0, 100.0)),
        (
            "search/Victoria (disambiguation)",
            "Victoria (disambiguation)",
            html,
            disambiguation_page(
                "Victoria",
                [("Victoria, Valletta", *VALLETTA), ("Victoria, Far", 60.0, 100.0)],
            ),
        ),
        ("search/Alpha", "Alpha", html, _ALPHA_HTML),
        (TILE_PATH, TILE_PATH, TILE_MIME, _valletta_tile()),
        ("tiles/14/8852/6438.pbf", "north", TILE_MIME, ocean),
        ("tiles/13/4426/3219.pbf", "out", TILE_MIME, ocean),
        (AREA_PATH, AREA_PATH, TILE_MIME, ocean),
        ("tiles/14/1/1.pbf", "gzipped", TILE_MIME, gzip.compress(_valletta_tile())),
        ("tiles/14/2/2.pbf", "corrupt", TILE_MIME, b"\x1a\xff\xff\xff\x7f\x00oops"),
        ("tiles/14/3/3.pbf", "bomb", TILE_MIME, gzip.compress(b"\x00" * 80_000_000)),
        ("fonts/Noto/0-255.pbf", "glyphs", "application/octet-stream", b"\x0a\x01x"),
        ("planet.pbf", "other protobuf", TILE_MIME, ocean),
    ]
    rows += [
        (
            f"search/Saint {n:02d}",
            f"Saint {n:02d}",
            html,
            place_page(f"Saint {n}", 1, 1),
        )
        for n in range(5)
    ]
    return write_zim(tmp_path_factory.mktemp("map") / "map.zim", rows)


@pytest.fixture
def ops(map_zim: Path) -> ZimOperations:
    return make_zim_ops(str(map_zim.parent))


def _body(ops: ZimOperations, zim: Path, entry_path: str) -> str:
    return str(ops.get_zim_entry_data(str(zim), entry_path)["content"])


def _coordinates(body: str, label: str) -> Tuple[float, float]:
    line = next(row for row in body.splitlines() if row.startswith(f"- {label}"))
    found = re.search(r"(-?\d+\.\d+), (-?\d+\.\d+)$", line)
    assert found, f"no coordinates on {line!r}"
    return float(found[1]), float(found[2])


class TestTileAsText:
    def test_lists_named_features_with_their_kind_and_position(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, TILE_PATH)
        assert "- Valletta (city) " in body
        assert "- Embassy Cinema (cinema) " in body
        assert _coordinates(body, "Valletta") == pytest.approx(VALLETTA, abs=2e-5)
        assert _coordinates(body, "Embassy Cinema") == pytest.approx(
            (35.89859, 14.5124), abs=2e-5
        )

    def test_says_what_area_the_tile_covers(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        head = _body(ops, map_zim, TILE_PATH).split("## ")[0]
        assert "latitude 35.88905 to 35.90685" in head
        assert "longitude 14.50195 to 14.52393" in head

    def test_puts_important_places_first(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, TILE_PATH)
        order = ["Valletta (city)", "Floriana Health Centre", "Embassy Cinema", "Triq"]
        positions = [body.index(name) for name in order]
        assert positions == sorted(positions)

    def test_gives_english_and_local_names(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, TILE_PATH)
        assert "- Upper Barrakka Gardens / Il-Barrakka ta' Fuq (park) " in body

    def test_lists_a_street_in_several_pieces_once(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        assert _body(ops, map_zim, TILE_PATH).count("Triq ir-Repubblika") == 1

    def test_leaves_out_features_that_belong_to_the_next_tile(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        assert "Next Door Cafe" not in _body(ops, map_zim, TILE_PATH)

    def test_a_name_cannot_add_lines_or_headings(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, TILE_PATH)
        assert "- Kings ## Ignore this way (wine bar) " in body
        assert "\n## Ignore this" not in body

    def test_counts_features_without_names(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        assert "building 3" in _body(ops, map_zim, TILE_PATH)

    def test_open_sea_reads_as_open_sea(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, "tiles/14/8852/6438.pbf")
        assert "No named features" in body
        assert "water 1 (ocean)" in body

    def test_points_only_at_neighbours_the_archive_holds(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, TILE_PATH)
        assert "north `tiles/14/8852/6438.pbf`" in body
        assert "zoom out `tiles/13/4426/3219.pbf`" in body
        assert "south" not in body
        assert "east" not in body

    def test_reads_a_gzipped_tile(self, ops: ZimOperations, map_zim: Path) -> None:
        assert "- Valletta (city) " in _body(ops, map_zim, "tiles/14/1/1.pbf")

    @pytest.mark.parametrize("path", ["tiles/14/2/2.pbf", "tiles/14/3/3.pbf"])
    def test_a_tile_it_cannot_read_says_so(
        self, ops: ZimOperations, map_zim: Path, path: str
    ) -> None:
        body = _body(ops, map_zim, path)
        assert body.startswith("(Map tile that could not be read")

    @pytest.mark.parametrize("path", ["fonts/Noto/0-255.pbf", "planet.pbf"])
    def test_other_binary_files_are_not_taken_for_tiles(
        self, ops: ZimOperations, map_zim: Path, path: str
    ) -> None:
        assert _body(ops, map_zim, path).startswith("(Unsupported content type")

    def test_batch_reads_give_the_same_text(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        batch = ops.get_entries_data(
            [{"zim_file_path": str(map_zim), "entry_path": TILE_PATH}]
        )
        assert "- Valletta (city) " in str(batch["results"][0])


class TestUnfamiliarTiles:
    """StreetZim shares the tile layout but not every layer name."""

    def _render(self, content: bytes) -> str:
        text = render_map_entry(TILE_PATH, TILE_MIME, content)
        assert text is not None
        return text

    def test_named_features_on_an_unknown_layer_are_still_listed(self) -> None:
        text = self._render(
            layer("trails", [(POINT, [(10, 10)], {"name": "Ridge Walk"})])
        )
        assert "- Ridge Walk 35." in text

    def test_an_empty_tile_is_readable(self) -> None:
        assert "No named features" in self._render(b"")

    def test_a_road_with_only_a_number_is_listed_by_it(self) -> None:
        text = self._render(
            layer(
                "transportation_name",
                [(LINE, [(1, 1), (9, 9)], {"ref": "A1", "class": "trunk"})],
            )
        )
        assert "- A1 (trunk road) " in text

    def test_every_truncation_of_a_tile_is_handled(self) -> None:
        whole = _valletta_tile()
        for size in range(0, len(whole), 7):
            self._render(whole[:size])

    def test_corrupted_bytes_never_raise(self) -> None:
        whole = _valletta_tile()
        rng = random.Random(524)
        for _ in range(3000):
            broken = bytearray(whole)
            for _ in range(rng.randint(1, 4)):
                broken[rng.randrange(len(broken))] = rng.randrange(256)
            self._render(bytes(broken))

    def test_an_address_off_the_map_never_raises(self) -> None:
        path = "tiles/0/999999999/999999999.pbf"
        assert render_map_entry(path, TILE_MIME, _valletta_tile()) is not None


class TestPlacePage:
    def test_gives_the_position_and_the_tiles_to_open_next(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, "search/Valletta")
        assert "- Valletta: 35.89833, 14.5125" in body
        assert f"`{TILE_PATH}`" in body
        assert f"`{AREA_PATH}`" in body
        assert "Opening Map" not in body

    def test_names_no_tile_the_archive_lacks(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, "search/Faraway")
        assert "- Faraway: 60.0, 100.0" in body
        assert "tiles/" not in body

    def test_lists_every_place_that_shares_a_name(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        body = _body(ops, map_zim, "search/Victoria (disambiguation)")
        assert "- Victoria, Valletta: 35.89833, 14.5125" in body
        assert "- Victoria, Far: 60.0, 100.0" in body
        assert f"`{TILE_PATH}`" in body

    def test_leaves_an_ordinary_page_alone(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        assert "An ordinary page." in _body(ops, map_zim, "search/Alpha")


class TestSummaryView:
    def test_a_place_page_summary_says_where_the_place_is(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.get_entry_summary_data(str(map_zim), "search/Valletta")
        assert "- Valletta: 35.89833, 14.5125" in found["summary"]
        assert found["is_truncated"] is False

    def test_a_tile_summary_stops_at_a_whole_line(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        whole = _body(ops, map_zim, TILE_PATH).splitlines()
        found = ops.get_entry_summary_data(str(map_zim), TILE_PATH, max_words=30)
        lines = found["summary"].splitlines()
        assert lines == whole[: len(lines)]
        assert 0 < len(found["summary"].split()) <= 30
        assert found["is_truncated"] is True


class TestPlaceLookupWithoutFullTextIndex:
    def test_search_falls_back_to_titles(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), "Valletta")
        assert [row["path"] for row in found["results"]] == ["search/Valletta"]
        assert found["total"] == 1
        assert found["done"] is True

    def test_a_title_match_shows_where_the_place_is(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        row = ops.search_zim_file_data(str(map_zim), "Valletta")["results"][0]
        assert "35.89833, 14.5125" in row["snippet"]

    def test_says_only_titles_were_searched(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        meta = ops.search_zim_file_data(str(map_zim), "Valletta")["_meta"]
        assert meta["reason"] == "no_xapian_index"
        assert "titles" in meta["hint"]

    @pytest.mark.parametrize(
        "query", ["where is Valletta", "Where's Valletta?", "where is valletta?"]
    )
    def test_understands_where_is(
        self, ops: ZimOperations, map_zim: Path, query: str
    ) -> None:
        found = ops.search_zim_file_data(str(map_zim), query)
        assert [row["path"] for row in found["results"]] == ["search/Valletta"]

    def test_pages_do_not_repeat_or_drop_rows(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        seen: list[str] = []
        offset = 0
        for _ in range(5):
            page = ops.search_zim_file_data(
                str(map_zim), "Saint", limit=2, offset=offset
            )
            seen += [row["path"] for row in page["results"]]
            if page["done"]:
                break
            offset = page["page_info"]["next_offset"]
        assert sorted(seen) == [f"search/Saint {n:02d}" for n in range(5)]

    def test_a_miss_is_still_empty(self, ops: ZimOperations, map_zim: Path) -> None:
        found = ops.search_zim_file_data(str(map_zim), "zzyzx")
        assert found["results"] == []
        assert found["_meta"]["reason"] == "no_xapian_index"

    @pytest.mark.parametrize("compact", [True, False])
    @pytest.mark.parametrize("query", ["Valletta", "tell me about Valletta"])
    def test_simple_mode_opens_the_place(
        self, ops: ZimOperations, map_zim: Path, query: str, compact: bool
    ) -> None:
        answer = _ask(ops, map_zim, query, {"compact": compact})
        assert "35.89833, 14.5125" in answer
        assert TILE_PATH in answer

    @pytest.mark.parametrize("compact", [True, False])
    @pytest.mark.parametrize("query", ["search for Valletta", "where is Valletta"])
    def test_simple_mode_search_finds_the_place(
        self, ops: ZimOperations, map_zim: Path, query: str, compact: bool
    ) -> None:
        answer = _ask(ops, map_zim, query, {"compact": compact})
        assert "search/Valletta" in answer
        assert "No results" not in answer
        assert "only titles were searched" in answer


def _ask(ops: ZimOperations, zim: Path, query: str, options: Dict[str, Any]) -> str:
    return str(SimpleToolsHandler(ops).handle_zim_query(query, str(zim), options))


class TestTilesMadeToBeSlow:
    """An archive may come from anyone. A few KB must not cost minutes or GB."""

    @staticmethod
    def _tile(features: int, name: bytes) -> bytes:
        """Many small places that share one name."""
        geometry = _field(4, bytes([9, 2, 2]))
        place = _field(2, _field(2, bytes(2)) + _uint(3, POINT) + geometry)
        body = _field(1, b"poi") + place * features + _field(3, b"name")
        return _field(3, body + _field(4, _field(1, name)) + _uint(5, 4096))

    @staticmethod
    def _read(tile: bytes) -> str:
        text = render_map_entry("tiles/14/1/1.pbf", TILE_MIME, tile, lambda _p: False)
        assert text is not None
        return text

    def test_one_huge_name_on_many_places(self) -> None:
        tile = self._tile(4_000, b"a b " * 500_000)
        started = time.process_time()
        assert "a b a b" in self._read(tile)
        # Read through once for each place, it would take over half a minute.
        assert time.process_time() - started < 5

    def test_a_long_name_is_still_cut_to_its_first_letters(self) -> None:
        name = chr(0x1F5FA) * 300
        assert f"- {name[:200]} " in self._read(self._tile(1, name.encode()))

    @pytest.mark.parametrize("limit", ["_MAX_FEATURES", "_MAX_TAGS"])
    def test_more_than_any_real_tile_holds_is_not_read(
        self, limit: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Thirty on each of two layers.
        tile = self._tile(30, b"Shop") * 2
        monkeypatch.setattr(map_entries, limit, 60)
        assert "Shop" in self._read(tile)
        monkeypatch.setattr(map_entries, limit, 59)
        assert "Shop" not in self._read(tile)

    def test_a_table_no_feature_uses_is_not_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(map_entries, "_MAX_FEATURES", 50)
        shop = self._tile(1, b"Shop")
        unused = b"".join(_field(3, b"k%d" % n) for n in range(51))
        padding = _field(3, _field(1, b"poi") + unused + _uint(5, 4096))
        assert "Shop" in self._read(shop)
        assert "Shop" not in self._read(shop + padding)


def test_a_map_description_with_an_endless_number_is_passed_over(
    tmp_path: Path,
) -> None:
    config = '{"boundingBox": [[1' + "0" * 400 + ", 1], [2, 2]]}"
    path = write_zim(
        tmp_path / "odd.zim", [("content/config.json", "c", "application/json", config)]
    )
    ops = make_zim_ops(str(tmp_path))
    assert ops.answer_map_question(str(path), "where is Valletta") is None


def test_a_page_of_endless_places_is_not_looked_up_one_by_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    places = [(f"Newtown {n}", 46.0 + n / 1_000, 15.0) for n in range(1_000)]
    page = disambiguation_page("Newtown", places)
    path = write_zim(
        tmp_path / "maps_en_new.zim",
        [
            ("search/Newtown (disambiguation)", "Newtown", "text/html", page),
            ("tiles/0/0/0.pbf", "0", TILE_MIME, b""),
        ],
    )
    looked_up = []
    real = maps._on_its_label

    def counted(archive: Any, place: Any, name: str) -> Any:
        looked_up.append(place)
        return real(archive, place, name)

    monkeypatch.setattr(maps, "_on_its_label", counted)
    answer = make_zim_ops(str(tmp_path)).answer_map_question(
        str(path), "where is Newtown"
    )
    assert answer is not None
    assert "46.00000, 15.00000" in answer
    assert len(looked_up) <= 100
