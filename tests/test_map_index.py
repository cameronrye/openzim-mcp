"""The index of everything a map names (#524).

A map archive indexes its towns at most. A shop, a street or a village without a
page could not be found by name, and a search for a kind of place reached only as
far as the tiles read around the starting point.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from libzim.reader import Archive

from openzim_mcp.map_questions import _wanted
from openzim_mcp.mapindex.builder import build_map_index
from openzim_mcp.mapindex.reader import MapIndex, map_index_path_for
from tests._map_archive_helpers import (
    TILE_MIME,
    add_line,
    pixel,
    tile_of,
    tile_rows,
    write_zim,
)

TOWN = (35.89833, 14.5125)
Point = Tuple[float, float]


def _add(tiles: Dict[Any, Any], name: str, at: Point, tags: Dict[str, Any]) -> None:
    tile = tile_of(14, *at)
    tiles.setdefault(tile, {}).setdefault(name, []).append(
        (1, [pixel(*tile, *at)], tags)
    )


def _map_rows() -> List[Tuple[str, str, str, Any]]:
    tiles: Dict[Any, Any] = {}
    place = {"class": "town"}
    _add(tiles, "place", TOWN, {"name": "Valletta", "class": "city", "rank": 4})
    _add(
        tiles,
        "place",
        (35.9564, 14.3622),
        {
            "name": "Il-Mellieħa",
            "name:en": "Mellieha",
            "name:ja": "メッリーハ",
            **place,
        },
    )
    _add(tiles, "place", (-17.8, 179.99), {"name": "Dateline West", **place})
    cafe = {"class": "cafe", "subclass": "cafe"}
    _add(tiles, "poi", (35.8990, 14.5130), {"name": "Caffè Cordina", **cafe})
    _add(tiles, "poi", (35.8980, 14.5130), {"name": "Valletta", **cafe})
    # Two degrees north, about 222 km.
    _add(tiles, "poi", (37.8983, 14.5125), {"name": "Far Cafe", **cafe})
    _add(tiles, "poi", (-17.8, -179.99), {"name": "Dateline Cafe", **cafe})
    _add(tiles, "poi", (35.8985, 14.5120), {"class": "toilets", "subclass": "toilets"})
    _add(
        tiles,
        "poi",
        (35.8975, 14.5120),
        {"name": "Pitch", "class": "pitch", "subclass": "soccer;lacrosse"},
    )
    _add(
        tiles,
        "poi",
        (35.8975, 14.5110),
        {"name": "Plug In", "class": "fuel", "subclass": "charging_station"},
    )
    _add(
        tiles,
        "poi",
        (35.9075, 14.5110),
        {"name": "Pump", "class": "fuel", "subclass": "fuel"},
    )
    _add(
        tiles,
        "poi",
        (35.9000, 14.5110),
        {"name": "Gems", "class": "shop", "subclass": "jewelry"},
    )
    street = {"name": "Triq ir-Repubblika", "name:en": "Republic Street"}
    # About 9 km, so it crosses several tiles.
    add_line(
        tiles,
        "transportation_name",
        [(35.8983, 14.4600), (35.8983, 14.5600)],
        {**street, "class": "minor"},
    )
    # The same name 25 km away is another street.
    add_line(
        tiles,
        "transportation_name",
        [(36.0500, 14.2500), (36.0510, 14.2510)],
        {**street, "class": "minor"},
    )
    # Two villages on neighbouring tiles, each with a street that ends in it.
    x = tile_of(14, 35.70, 14.30)[1]
    edge = (x + 1) / 2**14 * 360 - 180
    for lon in (edge - 0.008, edge + 0.008):
        add_line(
            tiles,
            "transportation_name",
            [(35.70, lon), (35.70, lon + 0.002)],
            {"name": "Church Street", "class": "minor"},
        )
    return [
        ("index.html", "index.html", "text/html", "<p>map</p>"),
        ("tiles/14/1/1.pbf", "damaged", TILE_MIME, b"\x1a\xff\xff\xff\xff\x01"),
        ("tiles/14/notes.txt", "not a tile", "text/plain", "x"),
        ("tiles/0/0/0.pbf", "world", TILE_MIME, b""),
        *tile_rows(tiles),
    ]


@pytest.fixture(scope="module")
def map_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return write_zim(tmp_path_factory.mktemp("index") / "map.zim", _map_rows())


@pytest.fixture(scope="module")
def index(map_zim: Path) -> MapIndex:
    return MapIndex.in_memory(Archive(str(map_zim)))


def _labels(found: List[Any]) -> List[str]:
    return [feature.label for feature in found]


class TestNamed:
    @pytest.mark.parametrize(
        "name", ["Il-Mellieħa", "mellieha", "MELLIEHA", "il mellieha", "メッリーハ"]
    )
    def test_a_town_is_found_by_any_of_its_names(
        self, index: MapIndex, name: str
    ) -> None:
        assert _labels(index.named(name)) == ["Mellieha / Il-Mellieħa"]

    def test_a_town_comes_before_a_cafe_of_the_same_name(self, index: MapIndex) -> None:
        found = index.named("Valletta")
        assert [f.kind for f in found] == ["city", "cafe"]

    @pytest.mark.parametrize("name", ["cordina", "cordina caffe", "caffe cord"])
    def test_part_of_a_name_is_enough(self, index: MapIndex, name: str) -> None:
        assert _labels(index.named(name)) == ["Caffè Cordina"]

    def test_every_word_has_to_match(self, index: MapIndex) -> None:
        assert index.named("caffe nowhere") == []

    def test_a_street_is_listed_once_however_many_tiles_it_crosses(
        self, index: MapIndex
    ) -> None:
        found = index.named("Republic Street")
        assert _labels(found) == ["Republic Street / Triq ir-Repubblika"] * 2
        near, far = sorted(found, key=lambda f: f.lat)
        # On the street, near its middle rather than at an end.
        assert near.lat == pytest.approx(35.8983, abs=0.0002)
        assert 14.49 < near.lon < 14.53
        assert far.lat == pytest.approx(36.0505, abs=0.001)

    def test_neighbouring_villages_keep_their_own_street(self, index: MapIndex) -> None:
        assert len(index.named("Church Street")) == 2

    @pytest.mark.parametrize(
        "name", ["", " ", "???", "'", "%", "a" * 5_000, "a " * 900]
    )
    def test_a_name_with_nothing_to_look_up_finds_nothing(
        self, index: MapIndex, name: str
    ) -> None:
        assert index.named(name) == []

    def test_no_more_than_the_limit(self, index: MapIndex) -> None:
        assert len(index.named("Republic Street", limit=1)) == 1


class TestNearest:
    def _near(self, index: MapIndex, what: str, at: Point = TOWN) -> List[str]:
        return _labels(index.nearest(*at, _wanted(what), limit=20))

    def test_the_whole_map_is_searched_nearest_first(self, index: MapIndex) -> None:
        assert self._near(index, "cafes") == [
            "Valletta",
            "Caffè Cordina",
            "Far Cafe",
            "Dateline Cafe",
        ]

    def test_the_date_line_is_not_an_edge(self, index: MapIndex) -> None:
        # 0.02 degrees of longitude apart, on either side of it.
        found = index.nearest(-17.8, 179.99, _wanted("cafes"), limit=1)
        assert _labels(found) == ["Dateline Cafe"]

    def test_a_place_without_a_name_is_found_by_its_kind(self, index: MapIndex) -> None:
        assert self._near(index, "toilets") == [""]

    def test_a_pitch_for_two_sports_is_found_by_either(self, index: MapIndex) -> None:
        assert self._near(index, "lacrosse pitch") == ["Pitch"]
        assert self._near(index, "pitches") == ["Pitch"]

    def test_a_petrol_station_is_not_a_charging_station(self, index: MapIndex) -> None:
        assert self._near(index, "petrol stations") == ["Pump"]

    def test_a_kind_is_found_as_it_is_listed(self, index: MapIndex) -> None:
        assert self._near(index, "jewelry shops") == ["Gems"]

    def test_a_layer_is_a_kind_too(self, index: MapIndex) -> None:
        found = self._near(index, "streets")
        assert sorted(found) == [
            *["Church Street"] * 2,
            *["Republic Street / Triq ir-Repubblika"] * 2,
        ]

    def test_a_brand_is_found_by_name(self, index: MapIndex) -> None:
        assert self._near(index, "cordina") == ["Caffè Cordina"]
        assert self._near(index, "cordinas") == ["Caffè Cordina"]

    def test_everything_is_listed_when_no_kind_is_asked_for(
        self, index: MapIndex
    ) -> None:
        found = self._near(index, "")
        assert "Valletta" in found and "Gems" in found
        assert "" not in found

    def test_the_nearest_town_places_a_street(self, index: MapIndex) -> None:
        assert index.town_near(35.8990, 14.5130) == "Valletta"
        assert index.town_near(35.9560, 14.3600) == "Mellieha / Il-Mellieħa"
        # 40 km and 60 km south of Valletta.
        assert index.town_near(35.538, 14.5125) == "Valletta"
        assert index.town_near(35.358, 14.5125) == ""
        assert index.town_near(10.0, 10.0) == ""


class TestOrder:
    """What comes first, on a map made to tell the rules apart."""

    @pytest.fixture(scope="class")
    @staticmethod
    def index(tmp_path_factory: pytest.TempPathFactory) -> MapIndex:
        tiles: Dict[Any, Any] = {}
        cafe = {"class": "cafe", "subclass": "cafe"}
        _add(tiles, "poi", (60.0, 10.0), {"name": "Rose", **cafe})
        _add(tiles, "poi", (60.1, 10.0), {"name": "Rose Garden", **cafe})
        _add(tiles, "poi", (60.2, 10.0), {"name": "Ros Bar", **cafe})
        _add(tiles, "poi", (60.3, 10.0), {"name": "Twin", "rank": 1, **cafe})
        hamlet = {"class": "hamlet"}
        _add(tiles, "place", (60.4, 10.0), {"name": "Twin", **hamlet})
        _add(tiles, "place", (60.5, 10.0), {"name": "Same", "rank": 2, **hamlet})
        _add(tiles, "place", (60.6, 10.0), {"name": "Same", "rank": 9, **hamlet})
        # Around 60 N, 20 E, where a degree of longitude is half one of latitude.
        bank = {"class": "bank", "subclass": "bank"}
        _add(tiles, "poi", (60.0, 20.0 + 8 / 55.6), {"name": "8 km east", **bank})
        _add(tiles, "poi", (60.0 + 9 / 111.2, 20.0), {"name": "9 km north", **bank})
        post = {"class": "post", "subclass": "post_office"}
        corner = (60.0 + 9 / 111.2, 20.0 + 9 / 55.6)
        _add(tiles, "poi", corner, {"name": "13 km north-east", **post})
        _add(tiles, "poi", (60.0 + 11 / 111.2, 20.0), {"name": "11 km north", **post})
        # A nearer one across the date line, on each side of it.
        for side in (1, -1):
            lat = 10.0 * side
            _add(tiles, "poi", (lat, side * -179.99), {"name": "Across", **bank})
            _add(tiles, "poi", (lat, side * 179.95), {"name": "This side", **bank})
        rows = [("tiles/0/0/0.pbf", "world", TILE_MIME, b""), *tile_rows(tiles)]
        archive = write_zim(tmp_path_factory.mktemp("order") / "map.zim", rows)
        return MapIndex.in_memory(Archive(archive))

    def test_a_whole_name_before_part_of_one(self, index: MapIndex) -> None:
        assert _labels(index.named("rose")) == ["Rose"]

    def test_a_whole_word_before_the_start_of_one(self, index: MapIndex) -> None:
        assert _labels(index.named("ros")) == ["Ros Bar"]

    def test_a_place_before_a_shop_of_higher_rank(self, index: MapIndex) -> None:
        assert [f.kind for f in index.named("twin")] == ["hamlet", "cafe"]

    def test_the_larger_place_first(self, index: MapIndex) -> None:
        assert [f.rank for f in index.named("same")] == [2, 9]

    @pytest.mark.parametrize(
        ("what", "expected"), [("banks", "8 km east"), ("post offices", "11 km north")]
    )
    def test_the_nearest_whichever_way_it_lies(
        self, index: MapIndex, what: str, expected: str
    ) -> None:
        found = index.nearest(60.0, 20.0, _wanted(what), limit=1)
        assert _labels(found) == [expected]

    @pytest.mark.parametrize("side", [1, -1])
    def test_the_nearest_may_be_across_the_date_line(
        self, index: MapIndex, side: int
    ) -> None:
        found = index.nearest(10.0 * side, 179.99 * side, _wanted("banks"), limit=1)
        assert _labels(found) == ["Across"]

    def test_a_town_names_what_is_within_fifty_kilometres(
        self, index: MapIndex
    ) -> None:
        # The hamlets do not count, and there is no town at all here.
        assert index.town_near(60.4, 10.0) == ""


@pytest.mark.parametrize("column", [10, 100, 1_000, 10_000])
def test_a_street_is_whole_where_tile_numbers_grow_longer(
    tmp_path: Path, column: int
) -> None:
    # Tiles come in the order of their names, where 9999 is long after 10000.
    edge = column / 2**14 * 360 - 180
    tiles: Dict[Any, Any] = {}
    add_line(
        tiles,
        "transportation_name",
        [(21.5, edge - 0.03), (21.5, edge + 0.03)],
        {"name": "Coast Road", "class": "minor"},
    )
    # Enough columns between the two for the street to be thought ended.
    for n in range(60):
        _add(tiles, "place", (21.5, edge + 0.1 + n / 40), {"name": "x", "class": "h"})
    for n in range(60):
        _add(tiles, "place", (21.5, edge - 2 + n / 40), {"name": "x", "class": "h"})
    path = write_zim(tmp_path / "map.zim", tile_rows(tiles))
    assert len(MapIndex.in_memory(Archive(str(path))).named("Coast Road")) == 1


class TestBuiltFile:
    def test_a_built_file_answers_like_an_index_in_memory(
        self, map_zim: Path, index: MapIndex, tmp_path: Path
    ) -> None:
        archive = tmp_path / "copy.zim"
        archive.write_bytes(map_zim.read_bytes())
        stats = build_map_index(str(archive))
        assert Path(map_index_path_for(archive)).stat().st_size == stats.bytes_written
        built = MapIndex.open_for(archive, live_archive_uuid=str(Archive(archive).uuid))
        assert built is not None
        for name in ("Republic Street", "mellieha", "cordina"):
            assert built.named(name) == index.named(name)
        assert built.feature_count == index.feature_count == stats.feature_count > 0
        built.close()

    def test_a_missing_file_is_no_index(self, map_zim: Path) -> None:
        assert MapIndex.open_for(map_zim, live_archive_uuid="x") is None

    def test_a_file_for_another_archive_is_refused(self, tmp_path: Path) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        build_map_index(str(archive))
        assert MapIndex.open_for(archive, live_archive_uuid="another") is None

    def test_a_file_from_another_version_is_refused(self, tmp_path: Path) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        build_map_index(str(archive))
        path = map_index_path_for(archive)
        with sqlite3.connect(path) as conn:
            conn.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
        conn.close()
        uuid = str(Archive(archive).uuid)
        assert MapIndex.open_for(archive, live_archive_uuid=uuid) is None

    def test_a_file_without_its_count_is_refused(self, tmp_path: Path) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        build_map_index(str(archive))
        with sqlite3.connect(map_index_path_for(archive)) as conn:
            conn.execute("DELETE FROM meta WHERE key = 'feature_count'")
        conn.close()
        uuid = str(Archive(archive).uuid)
        assert MapIndex.open_for(archive, live_archive_uuid=uuid) is None

    def test_a_damaged_file_finds_nothing(self, tmp_path: Path) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        build_map_index(str(archive))
        with sqlite3.connect(map_index_path_for(archive)) as conn:
            conn.execute("DROP TABLE words")
        conn.close()
        index = MapIndex.open_for(archive, live_archive_uuid=str(Archive(archive).uuid))
        assert index is not None
        assert index.named("cordina caffe") == []
        index.close()

    @pytest.mark.parametrize("count", ["9" * 5_000, "many", "-1", ""])
    def test_a_file_with_an_absurd_count_is_refused(
        self, tmp_path: Path, count: str
    ) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        build_map_index(str(archive))
        with sqlite3.connect(map_index_path_for(archive)) as conn:
            conn.execute("UPDATE meta SET value=? WHERE key='feature_count'", [count])
        conn.close()
        uuid = str(Archive(archive).uuid)
        assert MapIndex.open_for(archive, live_archive_uuid=uuid) is None

    @pytest.mark.parametrize(
        ("column", "value"),
        [
            ("label", b"Cordina"),
            ("kind", b"cafe"),
            ("layer", None),
            ("lat", "north"),
            ("lat", float("inf")),
            ("lon", 1e9),
            ("rank", "first"),
        ],
    )
    def test_a_row_that_makes_no_sense_is_left_out(
        self, tmp_path: Path, column: str, value: Any
    ) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        build_map_index(str(archive))
        with sqlite3.connect(map_index_path_for(archive)) as conn:
            conn.execute("CREATE TABLE loose AS SELECT * FROM features")
            conn.execute("DROP TABLE features")
            conn.execute("ALTER TABLE loose RENAME TO features")
            conn.execute(
                f"UPDATE features SET {column} = ? WHERE label LIKE '%Cordina'",
                [value],
            )
        conn.close()
        index = MapIndex.open_for(archive, live_archive_uuid=str(Archive(archive).uuid))
        assert index is not None
        assert index.named("cordina") == []
        cafes = _labels(index.nearest(*TOWN, _wanted("cafes"), limit=9))
        assert "Valletta" in cafes
        assert not [label for label in cafes if "Cordina" in str(label)]
        index.close()

    def test_an_existing_file_is_kept_unless_told_otherwise(
        self, tmp_path: Path
    ) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        out = tmp_path / "mine.sqlite"
        out.write_text("mine")
        with pytest.raises(FileExistsError):
            build_map_index(str(archive), str(out))
        assert out.read_text() == "mine"
        build_map_index(str(archive), str(out), force=True)
        assert out.stat().st_size > 1_000

    def test_a_failed_build_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archive = write_zim(tmp_path / "map.zim", _map_rows())
        # Writing an archive leaves files of its own behind on Windows.
        before = sorted(tmp_path.iterdir())

        def stop(*_args: Any) -> None:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            build_map_index(str(archive), progress=stop)
        assert sorted(tmp_path.iterdir()) == before

    def test_progress_ends_at_the_total(self, map_zim: Path, tmp_path: Path) -> None:
        seen: List[Tuple[int, int]] = []
        build_map_index(
            str(map_zim),
            str(tmp_path / "out.sqlite"),
            progress=lambda done, total: seen.append((done, total)),
        )
        assert seen[-1][0] == seen[-1][1] > 0

    def test_an_archive_that_is_not_a_map_is_refused(self, tmp_path: Path) -> None:
        archive = write_zim(
            tmp_path / "book.zim", [("index.html", "Book", "text/html", "<p>x</p>")]
        )
        before = sorted(tmp_path.iterdir())
        with pytest.raises(ValueError, match="not a map"):
            build_map_index(str(archive))
        assert sorted(tmp_path.iterdir()) == before
