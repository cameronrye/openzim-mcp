"""Questions that need the index of a map (#524).

Without it a question could start only from a town or a landmark, and looked
about 6 km around it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from openzim_mcp.map_entries import _Feature
from openzim_mcp.map_questions import _wanted, is_kind
from openzim_mcp.mapindex import registry
from openzim_mcp.mapindex.builder import build_map_index
from openzim_mcp.zim_operations import ZimOperations
from tests._map_archive_helpers import (
    add_line,
    pixel,
    place_page,
    tile_of,
    tile_rows,
    write_zim,
)
from tests.conftest_v2_fixtures import make_zim_ops

HTML = "text/html"
NORTHAM, SOUTHAM = (46.50, 15.00), (46.00, 15.00)


def _rows() -> List[Tuple[str, str, str, Any]]:
    detailed: Dict[Any, Any] = {}
    wide: Dict[Any, Any] = {}

    def add(layer: str, lat: float, lon: float, **tags: Any) -> None:
        for tiles, zoom in ((detailed, 14), (wide, 10), (wide, 0)):
            if zoom == 14 or layer == "place":
                tile = tile_of(zoom, lat, lon)
                spot = pixel(*tile, lat, lon)
                rows = tiles.setdefault(tile, {}).setdefault(layer, [])
                rows.append((1, [spot], tags))

    add("place", *NORTHAM, name="Northam", **{"class": "town"})
    add("place", *SOUTHAM, name="Southam", **{"class": "town"})
    for lat, lon in (NORTHAM, SOUTHAM):
        add("poi", lat + 0.002, lon, name="Good Bread", **{"class": "bakery"})
        add_line(
            detailed,
            "transportation_name",
            [(lat + 0.001, lon - 0.004), (lat + 0.001, lon + 0.004)],
            {"name": "High Street", "class": "minor"},
        )
    add("poi", 46.501, 15.0, name="Cafe Uno", **{"class": "cafe"})
    # 33 km, 44 km and 56 km south of Northam.
    add("poi", 46.20, 15.0, name="Middle Hospital", **{"class": "hospital"})
    add("poi", 46.10, 15.0, name="Lower Hospital", **{"class": "hospital"})
    add("poi", 46.0, 15.001, name="Southam Hospital", **{"class": "hospital"})
    for n in range(30):
        add("poi", 46.3 - n / 1_000, 15.0, name=f"Hut {n:02}", **{"class": "hostel"})
    return [
        ("index.html", "index.html", HTML, "<p>map</p>"),
        (
            "map-config.json",
            "map-config.json",
            "application/json",
            '{"bounds": [14.5, 45.5, 15.5, 47.0]}',
        ),
        ("search/Northam", "Northam", HTML, place_page("Northam", *NORTHAM)),
        *tile_rows(wide),
        *tile_rows(detailed),
    ]


@pytest.fixture(scope="module")
def map_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return write_zim(tmp_path_factory.mktemp("wide") / "maps_en_wide.zim", _rows())


@pytest.fixture(scope="module")
def ops(map_zim: Path) -> ZimOperations:
    return make_zim_ops(str(map_zim.parent))


@pytest.fixture
def without_index(monkeypatch: pytest.MonkeyPatch, map_zim: Path) -> ZimOperations:
    monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
    return make_zim_ops(str(map_zim.parent))


def _ask(ops: ZimOperations, zim: Path, query: str, **options: Any) -> str:
    answer = ops.answer_map_question(str(zim), query, **options)
    assert answer is not None
    return answer


class TestStartingAnywhere:
    def test_a_shop_starts_a_question(self, ops: ZimOperations, map_zim: Path) -> None:
        answer = _ask(ops, map_zim, "what is near Cafe Uno")
        assert answer.startswith("# Named places near Cafe Uno")
        assert "- Good Bread (bakery), 110 m N" in answer

    def test_a_street_is_told_from_its_namesake_by_the_town(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "where is High Street")
        assert "- High Street (street), near Northam: 46.501" in answer
        assert "- High Street (street), near Southam: 46.001" in answer

    @pytest.mark.parametrize(
        "place",
        [
            "High Street, Southam",
            "High Street in Southam",
            "High Street Southam",
            "high street,southam",
        ],
    )
    def test_naming_the_town_picks_the_street(
        self, ops: ZimOperations, map_zim: Path, place: str
    ) -> None:
        answer = _ask(ops, map_zim, f"where is {place}")
        assert "near Southam" in answer
        assert "Northam" not in answer

    def test_a_shop_in_two_towns_offers_the_other(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "cafes near Good Bread")
        assert "Other places with that name: Good Bread" in answer

    def test_a_town_wins_over_what_is_named_after_it(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "where is Southam")
        assert "- Southam (town): 46.00000, 15.00000" in answer
        assert "Hospital" not in answer

    def test_distances_may_start_from_a_shop(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "how far is Cafe Uno from Lower Hospital")
        assert "44.6 km" in answer

    def test_a_name_that_is_nowhere_is_not_found(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "cafes near Atlantis")
        assert 'No place called "Atlantis" on this map.' in answer
        assert "index" not in answer


class TestAnyDistance:
    def test_the_nearest_is_found_however_far(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "hospitals near Northam")
        assert "1-3 of 3 on this map" in answer
        at = [
            answer.index(f"- {name} Hospital")
            for name in ("Middle", "Lower", "Southam")
        ]
        assert at == sorted(at)
        assert "- Middle Hospital (hospital), 33.4 km S" in answer

    def test_what_is_nearby_is_listed_once(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "bakeries near Northam")
        assert answer.count("Good Bread") == 2
        assert "Good Bread (bakery), 220 m N" in answer
        assert "Good Bread (bakery), 55.4 km S" in answer

    def test_a_street_nearby_keeps_the_distance_to_the_street(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "streets near 46.501, 15.004")
        assert "- High Street (street), 0 m" in answer
        assert answer.count("- High Street") == 2

    def test_every_page_continues_the_last(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        seen: List[str] = []
        for offset in (0, 12, 24):
            page = _ask(ops, map_zim, "hostels near Northam", limit=12, offset=offset)
            seen += [line[2:8] for line in page.splitlines() if line.startswith("- H")]
        assert seen == [f"Hut {n:02}" for n in range(30)]
        first = _ask(ops, map_zim, "hostels near Northam", limit=12)
        assert "1-12; pass `offset=12` for more" in first

    def test_in_a_town_stays_near_it_when_anything_is_there(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "bakeries in Northam")
        assert answer.count("- Good Bread") == 1
        assert "1-1 of 1 within" in answer
        assert "33.4 km S" in _ask(ops, map_zim, "hospitals in Northam")

    def test_none_on_the_whole_map_says_so(
        self, ops: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(ops, map_zim, "airports near Northam")
        assert answer.startswith("No airports on this map.")


class TestWithoutAnIndex:
    def test_a_large_map_says_how_to_find_a_street(
        self, without_index: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(without_index, map_zim, "cafes near High Street")
        assert 'No place called "High Street" on this map' in answer
        assert "openzim-mcp build map-index maps_en_wide.zim" in answer
        assert str(map_zim.parent) not in answer

    def test_a_large_map_says_how_to_look_further(
        self, without_index: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(without_index, map_zim, "hospitals near Northam")
        assert "No hospitals on this map within" in answer
        assert "openzim-mcp build map-index maps_en_wide.zim" in answer

    def test_a_full_answer_does_not_mention_it(
        self, without_index: ZimOperations, map_zim: Path
    ) -> None:
        answer = _ask(without_index, map_zim, "what is near Northam", limit=1)
        assert "build map-index" not in answer

    def test_a_town_without_a_page_is_still_found(
        self, without_index: ZimOperations, map_zim: Path
    ) -> None:
        assert "46.00" in _ask(without_index, map_zim, "where is Southam")

    def test_a_map_being_indexed_says_to_ask_again(
        self, map_zim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(registry, "MAX_WAIT_S", 0)
        monkeypatch.setattr(
            registry.MapIndexes,
            "get",
            lambda *_args, **_options: registry.IndexState(None, "building"),
        )
        ops = make_zim_ops(str(map_zim.parent))
        answer = _ask(ops, map_zim, "cafes near High Street")
        assert "still being indexed" in answer
        assert "build map-index" not in answer

    def test_a_built_index_serves_a_large_map(
        self, without_index: ZimOperations, map_zim: Path, tmp_path: Path
    ) -> None:
        archive = tmp_path / "maps_en_wide.zim"
        archive.write_bytes(map_zim.read_bytes())
        build_map_index(str(archive))
        ops = make_zim_ops(str(tmp_path))
        assert "near Southam" in _ask(ops, archive, "where is High Street")


def test_a_question_that_does_not_need_the_index_does_not_wait_for_it(
    map_zim: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_options: Any) -> Any:
        raise AssertionError("asked for the index")

    monkeypatch.setattr(registry.MapIndexes, "get", refuse)
    ops = make_zim_ops(str(map_zim.parent))
    assert "Northam" in _ask(ops, map_zim, "where is Northam")
    assert "1-1 of" in _ask(ops, map_zim, "what is near Northam", limit=1)


@pytest.mark.parametrize(
    ("words", "tags"),
    [
        ("embassies", ("office", "diplomatic")),
        ("consulates", ("office", "diplomatic")),
        ("tennis courts", ("pitch", "tennis")),
        ("football pitches", ("pitch", "soccer")),
        ("hardware stores", ("shop", "doityourself")),
        ("mechanics", ("car", "car_repair")),
        ("bike rental", ("bicycle_rental", "bicycle_rental")),
        ("tram stops", ("railway", "tram_stop")),
        ("cemeteries", ("cemetery", "grave_yard")),
        ("convenience stores", ("grocery", "convenience")),
        ("drinking water", ("drinking_water", "drinking_water")),
        ("mountain huts", ("lodging", "alpine_hut")),
        ("campsites", ("campsite", "caravan_site")),
        ("liquor stores", ("alcohol_shop", "alcohol")),
        ("jewellers", ("shop", "jewelry")),
    ],
)
def test_an_everyday_word_finds_what_the_map_calls_it(
    words: str, tags: Tuple[str, str]
) -> None:
    feature = _Feature(
        "poi", 1, {"class": tags[0], "subclass": tags[1], "name": "X"}, b"", 4096
    )
    assert _wanted(words).matches(feature, "X")
    assert is_kind(words)


def test_a_shop_named_after_the_town_it_is_in_is_not_offered(tmp_path: Path) -> None:
    tiles: Dict[Any, Any] = {}
    for layer, lat, name, kind in (
        ("place", 46.5, "Westham", "city"),
        ("poi", 46.51, "Westham", "pharmacy"),
        ("poi", 47.5, "Westham", "theatre"),
    ):
        tile = tile_of(14, lat, 15.0)
        tags = {"name": name, "class": kind}
        tiles.setdefault(tile, {}).setdefault(layer, []).append(
            (1, [pixel(*tile, lat, 15.0)], tags)
        )
    rows = [("index.html", "index.html", HTML, ""), *tile_rows({(0, 0, 0): {}})]
    archive = write_zim(tmp_path / "map.zim", [*rows, *tile_rows(tiles)])
    answer = _ask(make_zim_ops(str(tmp_path)), archive, "where is Westham")
    assert "(city)" in answer
    assert "pharmacy" not in answer
    # A namesake elsewhere may be the one that was meant.
    assert "theatre" in answer
