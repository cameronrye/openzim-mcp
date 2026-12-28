"""``zim_query`` answers "what is near X" from a map archive's tiles (#524).

The first thing anyone asks of a map is what is around a place. Nothing in a map
archive answers that by itself: no page lists it and no index holds it, so
"hospitals near Valletta" found nothing on a Kiwix map and opened the page for
Valletta on a StreetZim one.
"""

from __future__ import annotations

import json
import re
from importlib.resources import files
from pathlib import Path
from random import Random
from typing import Any, Dict, List, Tuple

import pytest

from openzim_mcp.map_entries import _Tile, render_map_entry
from openzim_mcp.map_questions import MapQuestion, fold_name, parse_map_question
from openzim_mcp.pagination import Cursor
from openzim_mcp.simple_tools import SimpleToolsHandler
from openzim_mcp.zim import maps
from openzim_mcp.zim_operations import ZimOperations
from tests._map_archive_helpers import (
    LINE,
    POINT,
    POLYGON,
    TILE_MIME,
    disambiguation_page,
    layer,
    pixel,
    place_page,
    point_tiles,
    streetzim_page,
    tile_of,
    write_zim,
)
from tests.conftest_v2_fixtures import make_zim_ops

VALLETTA = (35.89833, 14.5125)
HTML = "text/html"
Named = Tuple[str, str, float, float]


# North is +lat; 0.001 degrees of latitude is 111 m.
POIS: List[Tuple[float, float, Dict[str, Any]]] = [
    (
        35.90733,
        14.5125,
        {"name": "North Hospital", "class": "hospital", "subclass": "hospital"},
    ),
    (
        35.89833,
        14.5225,
        {"name": "East Infirmary", "class": "hospital", "subclass": "hospital"},
    ),
    (
        35.89933,
        14.5125,
        {"name": "Corner Cafe", "class": "cafe", "subclass": "cafe"},
    ),
    (
        35.89633,
        14.5125,
        {"name": "Saint John", "class": "place_of_worship", "subclass": "christian"},
    ),
    (35.89733, 14.5125, {"class": "toilets", "subclass": "toilets"}),
    # About 5 km north: past the first ring of tiles.
    (35.94333, 14.5125, {"name": "Far Fuel", "class": "fuel", "subclass": "fuel"}),
    (
        35.89933,
        14.5135,
        {"name": "Plug In", "class": "fuel", "subclass": "charging_station"},
    ),
    (35.8950, 14.5125, {"name": "Gems", "class": "shop", "subclass": "jewelry"}),
    (
        35.8900,
        14.5125,
        {"name": "Fort", "class": "attraction", "subclass": "viewpoint"},
    ),
    (
        35.8960,
        14.5125,
        {"name": "Engines", "class": "amenity", "subclass": "fire_station"},
    ),
    (35.8970, 14.5125, {"name": "Rail", "class": "railway", "subclass": "station"}),
    (35.8955, 14.5125, {"name": "Corner Shop", "class": "shop", "subclass": "yes"}),
]
# The middle of the area Kiwix's page for Suva gives is 10 km from the town.
SLIEMA_TOWN, SLIEMA_AREA = (35.9128, 14.5020), (35.8500, 14.4500)
AIRPORTS: List[Tuple[float, float, Dict[str, Any]]] = [
    (35.8498, 14.4835, {"name": "Luqa", "class": "international", "iata": "MLA"}),
    (36.0273, 14.2722, {"name": "Xewkija Heliport", "class": "other"}),
]
TOWNS: List[Tuple[float, float, Dict[str, Any]]] = [
    (35.89833, 14.5125, {"name": "Valletta", "class": "city", "rank": 4}),
    (35.9564, 14.3622, {"name": "Il-Mellieħa", "name:en": "Mellieha", "class": "town"}),
    (*SLIEMA_TOWN, {"name": "Sliema", "class": "town"}),
]


@pytest.fixture(scope="module")
def kiwix_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    config = {"boundingBox": [[14.0, 35.5], [14.9, 36.4]], "zimName": "maps_en_malta"}
    street = tile_of(14, *VALLETTA)
    near, far = (
        pixel(*street, 35.89843, 14.5126),
        pixel(*street, 35.9050, 14.5200),
    )
    rows: List[Tuple[str, str, str, Any]] = [
        ("index.html", "index.html", HTML, "<p>Oops. Something is not working.</p>"),
        (
            "content/config.json",
            "content/config.json",
            "application/json",
            json.dumps(config),
        ),
        ("search/Valletta", "Valletta", HTML, place_page("Valletta", *VALLETTA)),
        ("search/Sliema", "Sliema", HTML, place_page("Sliema", *SLIEMA_AREA)),
        (
            "search/Sliema (disambiguation)",
            "Sliema (disambiguation)",
            HTML,
            disambiguation_page(
                "Sliema",
                [
                    ("Sliema (region)", *SLIEMA_AREA),
                    ("Sliema (department)", *SLIEMA_TOWN),
                ],
            ),
        ),
        *point_tiles({"place": TOWNS, "aerodrome_label": AIRPORTS}, 10),
        # Every Kiwix map has the first few zoom levels of the whole world.
        *point_tiles({"place": [(48.86, 2.35, {"name": "Paris", "class": "city"})]}, 0),
    ]
    detailed = {
        path: (path, title, mime, body)
        for path, title, mime, body in point_tiles({"poi": POIS, "place": TOWNS}, 14)
    }
    path = "tiles/{}/{}/{}.pbf".format(*street)
    _p, title, mime, body = detailed[path]
    detailed[path] = (
        path,
        title,
        mime,
        body
        + layer(
            "transportation_name",
            [
                (LINE, [far, near], {"name": "Triq il-Merkanti", "class": "minor"}),
                (LINE, [far, far], {"name": "Triq il-Merkanti", "class": "path"}),
            ],
        ),
    )
    rows += detailed.values()
    return write_zim(tmp_path_factory.mktemp("kiwix") / "maps_en_malta.zim", rows)


@pytest.fixture(scope="module")
def streetzim_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def renamed(tags: Dict[str, Any]) -> Dict[str, Any]:
        tags = dict(tags)
        if "name" in tags:
            local = tags.pop("name")
            tags["name:latin"] = tags.pop("name:en", local)
            tags["name_int"] = local
        return tags

    config = {"name": "Malta", "bounds": [14.0, 35.5, 14.9, 36.4]}
    points = {
        "poi": [(a, b, renamed(t)) for a, b, t in POIS],
        "place": [(a, b, renamed(t)) for a, b, t in TOWNS],
        "aerodrome_label": [(a, b, renamed(t)) for a, b, t in AIRPORTS],
    }
    rows: List[Tuple[str, str, str, Any]] = [
        ("index.html", "OSM - Malta", HTML, "<p>Loading</p>"),
        ("map-config.json", "Map Config", "application/json", json.dumps(config)),
        (
            "search/valletta-597.html",
            "Valletta",
            HTML,
            streetzim_page("Valletta", "City", *VALLETTA),
        ),
        (
            "search/sliema-1.html",
            "Sliema",
            HTML,
            streetzim_page("Sliema", "Cafe", *VALLETTA),
        ),
        (
            "search/sliema-2.html",
            "Sliema",
            HTML,
            streetzim_page("Sliema", "Town", *SLIEMA_TOWN),
        ),
        (
            "wiki-article/Luqa",
            "Luqa",
            HTML,
            "<h1>Luqa</h1><p>Near Valletta, with hospitals.</p>",
        ),
        *point_tiles(points, 10),
        *point_tiles(points, 14),
    ]
    return write_zim(
        tmp_path_factory.mktemp("streetzim") / "osm-malta.zim",
        rows,
        indexed=True,
        metadata={"Title": "OSM - Malta", "License": "Non-commercial use only"},
    )


@pytest.fixture(scope="module", params=[True, False], ids=["indexed", "titles"])
def encyclopedia_zim(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    rows = [
        ("index.html", "Home", HTML, "<h1>Home</h1><p>Welcome.</p>"),
        (
            "A/Valletta",
            "Valletta",
            HTML,
            "<h1>Valletta</h1><p>Valletta has hospitals near the harbour.</p>",
        ),
    ]
    return write_zim(
        tmp_path_factory.mktemp("wiki") / "wiki.zim", rows, indexed=request.param
    )


@pytest.fixture(scope="module")
def dense_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Sixty bars in one street."""
    bars = [
        (35.8984 + i / 50_000, 14.5125, {"name": f"Bar {i}", "class": "bar"})
        for i in range(60)
    ]
    rows: List[Tuple[str, str, str, Any]] = [
        ("index.html", "index.html", HTML, "<p>Loading</p>"),
        ("tiles/0/0/0.pbf", "tiles/0/0/0.pbf", TILE_MIME, b""),
        *point_tiles({"poi": bars}, 14),
    ]
    return write_zim(tmp_path_factory.mktemp("dense") / "maps_dense.zim", rows)


@pytest.fixture(params=["kiwix_zim", "streetzim_zim"])
def map_zim(request: pytest.FixtureRequest) -> Path:
    zim: Path = request.getfixturevalue(request.param)
    return zim


def _ask(zim: Path, query: str, **options: Any) -> str:
    ops: ZimOperations = make_zim_ops(str(zim.parent))
    return str(
        SimpleToolsHandler(ops).handle_zim_query(
            query, str(zim), {"compact": True, **options}
        )
    )


def _rows(answer: str) -> List[str]:
    return [line for line in answer.splitlines() if line.startswith("- ")]


class TestReadingTheQuestion:
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("what is near Valletta", MapQuestion("near", "", "Valletta")),
            ("What's near Valletta?", MapQuestion("near", "", "Valletta")),
            ("what is around St Paul's Bay", MapQuestion("near", "", "St Paul's Bay")),
            ("hospitals near Valletta", MapQuestion("near", "hospitals", "Valletta")),
            ("find cafes close to Mdina", MapQuestion("near", "cafes", "Mdina")),
            ("nearest hospital to Mdina", MapQuestion("near", "hospital", "Mdina")),
            (
                "where is the nearest hospital to Mdina",
                MapQuestion("near", "hospital", "Mdina"),
            ),
            ("restaurants in Sliema", MapQuestion("in", "restaurants", "Sliema")),
            ("where is Valletta?", MapQuestion("where", "", "Valletta")),
            ("where is Sliema in Malta", MapQuestion("where", "", "Sliema in Malta")),
            ("what is at 35.9, 14.5", MapQuestion("near", "", "35.9, 14.5")),
            ("35.9, 14.5", MapQuestion("near", "", "35.9, 14.5")),
            (
                "how far is Mdina from Valletta?",
                MapQuestion("far", "Valletta", "Mdina"),
            ),
            ("how far from Mdina to Sliema", MapQuestion("far", "Mdina", "Sliema")),
            (
                "how far is it to Mdina from Valletta?",
                MapQuestion("far", "Valletta", "Mdina"),
            ),
            (
                "distance to Mdina from Valletta",
                MapQuestion("far", "Valletta", "Mdina"),
            ),
            (
                "how far away is Mdina from Valletta",
                MapQuestion("far", "Valletta", "Mdina"),
            ),
            (
                "distance between Mdina and Sliema",
                MapQuestion("far", "Mdina", "Sliema"),
            ),
            (
                "what is the distance from Mdina to Sliema",
                MapQuestion("far", "Mdina", "Sliema"),
            ),
        ],
    )
    def test_reads(self, query: str, expected: MapQuestion) -> None:
        assert parse_map_question(query) == expected

    @pytest.mark.parametrize(
        "query",
        [
            "Valletta",
            "tell me about Valletta",
            "search for baroque churches",
            "near",
            "hospitals near",
            "show main page",
            "how far is Valletta",
            "history in Valletta",
            "foxes in winter",
            "hospitals near " + "x" * 200,
            "distance to Valletta",
            "",
        ],
    )
    def test_leaves_other_queries_alone(self, query: str) -> None:
        assert parse_map_question(query) is None

    def test_names_compare_without_spelling_differences(self) -> None:
        assert fold_name("St. Paul's Bay") == fold_name("SAINT PAUL" + "\u2019s Bay")

    def test_the_tool_description_offers_them(self) -> None:
        text = (files("openzim_mcp") / "tools" / "zim_query_description.md").read_text(
            encoding="utf-8"
        )
        offered = text[text.index("MAP ARCHIVES") :].split("\n\n")[0]
        asked = [parse_map_question(q) for q in re.findall(r'"([^"]+)"', offered)]
        assert [question and question.ask for question in asked] == [
            "where",
            "near",
            "route",
        ]


class TestNearby:
    def test_lists_a_kind_of_place_nearest_first(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "hospitals near Valletta"))
        assert [re.split(r" \(|,", row)[0] for row in rows] == [
            "- East Infirmary",
            "- North Hospital",
        ]

    def test_gives_distance_direction_and_position(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "hospitals near Valletta"))
        assert "(hospital), 900 m E: 35.8983" in rows[0]
        assert "(hospital), 1.0 km N: 35.9073" in rows[1]

    def test_says_what_point_and_how_far_it_looked(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "hospitals near Valletta")
        assert re.search(r"Valletta \(35\.89833, 14\.5125\d*\)", answer)
        assert "1-2 of 2 on this map." in answer
        answer = _ask(map_zim, "hospitals near Valletta", limit=1)
        assert re.search(r"1-1 of 2 within \d+\.\d km", answer)

    def test_looks_further_out_when_nothing_is_close(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "petrol stations near Valletta"))
        assert len(rows) == 1
        assert "- Far Fuel (fuel), 5.0 km N" in rows[0]

    def test_finds_places_without_a_name(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "toilets near Valletta"))
        assert len(rows) == 1
        assert "- Unnamed (toilets), 110 m S" in rows[0]

    def test_understands_an_everyday_word(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "churches near Valletta"))
        assert len(rows) == 1
        assert "- Saint John (christian place of worship)" in rows[0]

    def test_everything_near_a_place(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "what is near Valletta"))
        assert "Corner Cafe" in rows[0] or "Valletta" in rows[0]
        assert any("Saint John" in row for row in rows)
        assert not any("Unnamed" in row for row in rows)

    def test_names_the_nearest_streets(self, kiwix_zim: Path) -> None:
        assert "Streets: Triq il-Merkanti" in _ask(kiwix_zim, "what is near Valletta")

    def test_a_street_is_as_near_as_its_nearest_point(self, kiwix_zim: Path) -> None:
        rows = _rows(_ask(kiwix_zim, "streets near Valletta"))
        assert len(rows) == 1
        assert re.search(r"Triq il-Merkanti \(street\), 1\d m ", rows[0])

    def test_starts_from_coordinates(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "cafes near 35.89833, 14.5125"))
        assert len(rows) == 1
        assert "- Corner Cafe (cafe), 110 m N" in rows[0]

    def test_finds_a_town_that_has_no_page(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "what is near Mellieha")
        assert re.search(r"Mellieha / Il-Mellieħa \(35\.956\d*, 14\.362\d*\)", answer)

    def test_spelling_without_accents_finds_the_local_name(self, map_zim: Path) -> None:
        assert "35.956" in _ask(map_zim, "where is Il-Mellieha")

    def test_no_match_says_so_and_offers_what_is_there(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "casinos near Valletta")
        assert 'Nothing on the map is named or marked "casinos"' in answer
        assert "cafe" in answer
        assert not _rows(answer)

    def test_a_kind_drawn_from_far_out_is_read_from_far_out(
        self, map_zim: Path
    ) -> None:
        rows = _rows(_ask(map_zim, "towns near Valletta"))
        assert any("Mellieha / Il-Mellieħa (town), 15.0 km NW" in row for row in rows)

    def test_a_name_finds_that_place(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "corner cafe near Valletta"))
        assert [row.split(",")[0] for row in rows] == ["- Corner Cafe (cafe)"]

    def test_a_point_off_the_map_is_not_answered_from_far_away(
        self, map_zim: Path
    ) -> None:
        answer = _ask(map_zim, "hospitals near 48.85, 2.35")
        assert "does not cover 48.85000, 2.35000" in answer

    def test_bare_coordinates_list_what_is_there(self, map_zim: Path) -> None:
        assert "Corner Cafe" in _ask(map_zim, "35.89833, 14.5125")

    def test_a_kind_that_is_not_there_says_none(self, map_zim: Path) -> None:
        assert "No zoos on this map." in _ask(map_zim, "zoos near Valletta")

    def test_starts_from_the_town_not_the_middle_of_its_area(
        self, map_zim: Path
    ) -> None:
        assert "Sliema (35.912" in _ask(map_zim, "what is near Sliema")
        assert "Sliema (town): 35.912" in _ask(map_zim, "where is Sliema")

    def test_a_petrol_station_is_not_a_charging_station(self, map_zim: Path) -> None:
        assert "Plug In" not in _ask(map_zim, "petrol stations near Valletta")
        assert "Plug In" in _ask(map_zim, "charging stations near Valletta")

    def test_a_train_station_is_not_a_fire_station(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "train stations near Valletta"))
        assert [row.split(" (")[0] for row in rows] == ["- Rail"]

    def test_what_a_visitor_asks_for(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "things to do in Valletta"))
        assert [row.split(" (")[0] for row in rows] == ["- Fort"]

    @pytest.mark.parametrize("what", ["what is", "towns"])
    def test_a_town_is_not_near_itself(self, map_zim: Path, what: str) -> None:
        assert "- Valletta (city)" not in _ask(map_zim, f"{what} near Valletta")

    def test_two_pages_for_one_town_count_once(self, kiwix_zim: Path) -> None:
        assert len(_rows(_ask(kiwix_zim, "where is Sliema"))) == 1
        assert "Other places" not in _ask(kiwix_zim, "cafes near Sliema")

    def test_a_short_budget_lists_less_and_says_where_to_go_on(
        self, dense_zim: Path
    ) -> None:
        answer = _ask(dense_zim, "bars near 35.89833, 14.5125", compact_budget=1_200)
        rows = _rows(answer)
        assert 1 < len(rows) < 20
        assert f"1-{len(rows)} of 60" in answer
        assert f"offset={len(rows)}" in answer
        assert len(answer) <= 1_200

    def test_says_how_far_apart_two_places_are(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "how far is Mellieha from Valletta")
        assert "15.0 km NW of Valletta" in answer
        assert "straight line" in answer

    def test_how_far_needs_both_places(self, kiwix_zim: Path) -> None:
        answer = _ask(kiwix_zim, "how far is Zzyzx from Valletta")
        assert 'No place called "Zzyzx" on this map' in answer

    def test_airports_say_what_they_are(self, map_zim: Path) -> None:
        rows = _rows(_ask(map_zim, "airports near Valletta"))
        assert "- Luqa (international airport, MLA), 6.0 km SW" in rows[0]
        assert "- Xewkija Heliport (airport)" in rows[1]

    @pytest.mark.parametrize(
        "query",
        [
            "jewelry shops near Valletta",
            "jewelry shops in Valletta",
            "christian places of worship near Valletta",
        ],
    )
    def test_a_kind_can_be_asked_for_as_it_is_listed(
        self, map_zim: Path, query: str
    ) -> None:
        assert len(_rows(_ask(map_zim, query))) == 1

    @pytest.mark.parametrize("query", ["Mellieha", "tell me about Mellieha"])
    def test_a_town_without_a_page_is_found_by_name(
        self, kiwix_zim: Path, query: str
    ) -> None:
        assert "Il-Mellieħa (town): 35.956" in _ask(kiwix_zim, query)

    def test_a_search_finds_a_town_that_has_no_page(self, kiwix_zim: Path) -> None:
        ops = make_zim_ops(str(kiwix_zim.parent))
        payload = ops.search_zim_file_data(str(kiwix_zim), "Mellieha")
        assert "Mellieħa" in payload["results"][0]["title"]
        assert "35.956" in payload["results"][0]["snippet"]

    def test_limit_and_offset_page_through(self, map_zim: Path) -> None:
        first = _ask(map_zim, "hospitals near Valletta", limit=1)
        second = _ask(map_zim, "hospitals near Valletta", limit=1, offset=1)
        assert "East Infirmary" in _rows(first)[0]
        assert "offset=1" in first
        assert "North Hospital" in _rows(second)[0]

    def test_a_cursor_from_a_search_is_not_a_map_offset(self, map_zim: Path) -> None:
        cursor = Cursor.encode(
            tool="walk_namespace", state={"o": 1, "l": 1, "ns": "C", "scan_at": 1}
        )
        answer = _ask(map_zim, "where is Valletta", cursor=cursor)
        assert "cursor" in answer
        assert "Position on the map" not in answer

    def test_where_is_gives_the_position_and_tile(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "where is Valletta")
        assert re.search(r"Valletta.*35\.89833, 14\.5125", answer)
        assert "tiles/14/8852/6439.pbf" in answer
        assert "Low confidence" not in answer

    def test_a_kind_osm_left_vague_reads_as_the_broad_one(self, map_zim: Path) -> None:
        assert "- Corner Shop (shop)" in _ask(map_zim, "shops near Valletta")

    @pytest.mark.parametrize(
        "place", ["Sliema, Malta", "Sliema in Malta", "the Sliema"]
    )
    def test_a_town_is_found_however_it_is_qualified(
        self, kiwix_zim: Path, place: str
    ) -> None:
        assert "near Sliema (35.912" in _ask(kiwix_zim, f"cafes near {place}")

    def test_several_places_at_once_are_not_answered_with_the_first(
        self, map_zim: Path
    ) -> None:
        answer = _ask(map_zim, "Valletta, Mellieha, and Sliema")
        assert "Position on the map" not in answer

    @pytest.mark.parametrize(
        ("limit", "value"), [("_MAX_LABEL_BYTES", 100), ("_MAX_LABEL_TILES", 4)]
    )
    def test_a_map_too_big_to_read_whole_still_finds_its_large_places(
        self,
        kiwix_zim: Path,
        monkeypatch: pytest.MonkeyPatch,
        limit: str,
        value: int,
    ) -> None:
        monkeypatch.setattr(maps, limit, value)
        assert "- Paris (city): 48.8" in _ask(kiwix_zim, "where is Paris")


class TestOtherArchivesAreUntouched:
    @pytest.mark.parametrize("query", ["hospitals near Valletta", "where is Valletta"])
    def test_an_encyclopedia_answers_as_it_did(
        self, encyclopedia_zim: Path, query: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answer = _ask(encyclopedia_zim, query)
        monkeypatch.setattr(
            ZimOperations, "answer_map_question", lambda *_args, **_options: None
        )
        assert answer == _ask(encyclopedia_zim, query)

    def test_in_falls_through_when_it_is_not_a_kind_of_place(
        self, streetzim_zim: Path
    ) -> None:
        assert "Nearest first" not in _ask(streetzim_zim, "history in Valletta")

    def test_an_unknown_place_says_what_to_try(self, kiwix_zim: Path) -> None:
        answer = _ask(kiwix_zim, "hospitals near Zzyzx")
        assert 'No place called "Zzyzx" on this map' in answer
        assert "`hospitals near 35.950, 14.450`" in answer

    def test_articles_still_answer_for_an_unknown_place(
        self, streetzim_zim: Path
    ) -> None:
        assert "on this map" not in _ask(streetzim_zim, "battles near Zzyzx")


class TestStreetZim:
    def test_towns_come_before_other_places_of_that_name(
        self, streetzim_zim: Path
    ) -> None:
        rows = _rows(_ask(streetzim_zim, "where is Sliema"))
        assert [row.split(":")[0] for row in rows] == [
            "- Sliema (town)",
            "- Sliema (cafe)",
        ]
        assert "35.89833, 14.51250" in rows[1]

    def test_an_article_is_still_the_answer_about_a_topic(
        self, streetzim_zim: Path
    ) -> None:
        assert "with hospitals" in _ask(streetzim_zim, "tell me about Luqa")

    def test_tile_names_are_read(self, streetzim_zim: Path) -> None:
        ops = make_zim_ops(str(streetzim_zim.parent))
        path = "tiles/{}/{}/{}.pbf".format(*tile_of(14, 35.9564, 14.3622))
        body = str(ops.get_zim_entry_data(str(streetzim_zim), path)["content"])
        assert "- Mellieha / Il-Mellieħa (town) " in body

    def test_a_place_page_points_at_itspoint_tiles(self, streetzim_zim: Path) -> None:
        ops = make_zim_ops(str(streetzim_zim.parent))
        body = str(
            ops.get_zim_entry_data(str(streetzim_zim), "search/valletta-597.html")[
                "content"
            ]
        )
        assert "- Valletta (city): 35.89833, 14.51250" in body
        assert "`tiles/14/8852/6439.pbf`" in body

    def test_a_place_page_keeps_what_else_it_says(self) -> None:
        page = streetzim_page("Kiosk", "Municipality in Malta", *VALLETTA).replace(
            '<div class="cta">',
            '<p class="brand">Indigo</p><ul class="contact"><li><a href='
            '"https://example.org/a?b=1&amp;c=2" target="_blank">site</a></li></ul>'
            '<div class="cta">',
        )
        text = render_map_entry("search/kiosk-1.html", HTML, page.encode())
        assert text is not None
        assert "- Kiosk (municipality in Malta): 35.89833, 14.51250" in text
        assert "  Indigo" in text
        assert "  https://example.org/a?b=1&c=2" in text


class TestMapFrontPage:
    def test_says_what_the_map_covers_and_what_to_ask(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "show main page")
        assert "latitude 35.5 to 36.4" in answer
        assert "longitude 14.0 to 14.9" in answer
        assert "what is near <place>" in answer
        assert "Oops" not in answer

    def test_every_question_it_offers_is_understood(self, map_zim: Path) -> None:
        answer = _ask(map_zim, "show main page")
        offered = re.findall(r"`([^`]*(?:<place>|\d, )[^`]*)`", answer)
        asked = [
            parse_map_question(question.replace("<place>", "Valletta"))
            for question in offered
        ]
        assert None not in asked, offered
        assert {q.ask for q in asked if q} == {"where", "near", "far", "route"}
        assert "foot" in {q.mode for q in asked if q}

    def test_keeps_the_title_and_licence(self, streetzim_zim: Path) -> None:
        answer = _ask(streetzim_zim, "show main page")
        assert "# OSM - Malta" in answer
        assert "License: Non-commercial use only" in answer

    def test_fetching_it_by_path_says_the_same(self, map_zim: Path) -> None:
        ops = make_zim_ops(str(map_zim.parent))
        body = str(ops.get_zim_entry_data(str(map_zim), "index.html")["content"])
        assert "latitude 35.5 to 36.4" in body

    def test_another_archive_keeps_its_own(self, encyclopedia_zim: Path) -> None:
        assert "Welcome." in _ask(encyclopedia_zim, "show main page")


def test_a_place_on_the_date_line_gets_its_tile() -> None:
    page = place_page("Eastern Division", -18.5, 180.0).encode()
    text = render_map_entry(
        "search/Eastern Division", HTML, page, lambda p: p.startswith("tiles/14/0/")
    )
    assert text is not None
    assert "`tiles/14/0/" in text


def test_a_damaged_tile_never_raises() -> None:
    from openzim_mcp.map_questions import nearest_features, places_named

    tile = tile_of(14, *VALLETTA)
    path = "tiles/{}/{}/{}.pbf".format(*tile)
    spot = pixel(*tile, *VALLETTA)
    whole = b"".join(
        layer(name, [(kind, [spot, (9, 9), (99, 9)], {"name": "A", "class": "park"})])
        for name, kind in [("poi", POINT), ("park", POLYGON), ("waterway", LINE)]
    )
    random = Random(524)
    for _ in range(3_000):
        damaged = bytearray(whole)
        for _ in range(random.randint(1, 4)):
            damaged[random.randrange(len(damaged))] = random.randrange(256)
        body = bytes(damaged[: random.choice([len(damaged), random.randrange(400)])])
        nearest_features(*VALLETTA, "", lambda p, b=body: b if p == path else None)
        places_named("A", [(_Tile(*tile), body)])


def test_a_nearer_place_on_the_next_tile_comes_first() -> None:
    from openzim_mcp.map_questions import nearest_features

    z, x, y = tile_of(14, *VALLETTA)
    # One pixel in from the west edge; the far bar is on this tile.
    lat, lon = _Tile(z, x, y).position(1 / 4096, 0.5)
    bar = {"class": "bar"}
    tiles = {
        f"tiles/14/{x}/{y}.pbf": layer(
            "poi", [(POINT, [(3000, 2048)], {"name": "Far", **bar})]
        ),
        f"tiles/14/{x - 1}/{y}.pbf": layer(
            "poi", [(POINT, [(4000, 2048)], {"name": "Near", **bar})]
        ),
    }
    found = nearest_features(lat, lon, "bars", tiles.get, enough=1)
    assert found is not None
    assert [f.label for f in found.features][0] == "Near"
    assert all(f.metres <= found.radius_m for f in found.features)


def test_near_reaches_across_the_date_line() -> None:
    from openzim_mcp.map_questions import nearest_features

    y = tile_of(14, -16.8, 179.9999)[2]
    bar = (POINT, [(10, 2048)], {"name": "Other Side", "class": "bar"})
    tiles = {
        f"tiles/14/{2**14 - 1}/{y}.pbf": b"",
        f"tiles/14/0/{y}.pbf": layer("poi", [bar]),
    }
    lat, _lon = _Tile(14, 0, y).position(0, 0.5)
    found = nearest_features(lat, 179.9999, "bars", tiles.get)
    assert found is not None
    (other_side,) = found.features
    assert other_side.metres < 100
    assert -180 <= other_side.lon < -179.99


def test_a_point_inside_an_area_is_at_no_distance() -> None:
    from openzim_mcp.map_questions import nearest_features

    tile = tile_of(14, *VALLETTA)
    path = "tiles/{}/{}/{}.pbf".format(*tile)
    x, y = pixel(*tile, *VALLETTA)
    square = [(x - 900, y - 900), (x + 900, y - 900), (x + 900, y + 900)]
    square.append((x - 900, y + 900))
    body = layer("park", [(POLYGON, square, {"name": "Gardens", "class": "park"})])
    found = nearest_features(*VALLETTA, "parks", lambda p: body if p == path else None)
    assert found is not None
    assert [round(f.metres) for f in found.features] == [0]


def test_a_polygon_counts_from_its_nearest_edge(kiwix_zim: Path) -> None:
    from openzim_mcp.map_questions import nearest_features

    tile = tile_of(14, *VALLETTA)
    path = "tiles/{}/{}/{}.pbf".format(*tile)
    corner = pixel(*tile, *VALLETTA)
    square = [corner, (corner[0] + 900, corner[1]), (corner[0] + 900, corner[1] + 900)]
    body = layer("park", [(POLYGON, square, {"name": "Gardens", "class": "park"})])
    found = nearest_features(*VALLETTA, "parks", lambda p: body if p == path else None)
    assert [round(f.metres) for f in found.features] == [0]
