"""Questions about a map as people type them.

Most of these gave a wrong place, or none, on real maps of Malta, Zambia,
Hawaii and Ireland.
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from openzim_mcp.map_questions import (
    MapQuestion,
    fold_name,
    parse_coordinates,
    parse_map_question,
)
from openzim_mcp.mapindex import registry
from openzim_mcp.mapindex.reader import MapIndex
from openzim_mcp.simple_tools import SimpleToolsHandler
from openzim_mcp.zim.archive import zim_archive
from openzim_mcp.zim.maps import _where_nobody_knows
from openzim_mcp.zim_operations import ZimOperations

from ._map_archive_helpers import (
    add_line,
    disambiguation_page,
    pixel,
    place_page,
    tile_of,
    tile_rows,
    write_zim,
)
from .conftest_v2_fixtures import make_zim_ops

HTML = "text/html"
HARBOUR, VICTORIA, OTHER = (46.50, 15.00), (46.20, 15.30), (46.80, 15.30)


def _rows() -> List[Tuple[str, str, str, Any]]:
    """Two islands. A tile seen from far out labels their towns only."""
    detailed: Dict[Any, Any] = {}
    wide: Dict[Any, Any] = {}

    def add(layer: str, lat: float, lon: float, *, far: bool = False, **tags: Any):
        for tiles, zoom in ((detailed, 14), (wide, 10), (wide, 0)):
            if zoom == 14 or far:
                tile = tile_of(zoom, lat, lon)
                spot = pixel(*tile, lat, lon)
                rows = tiles.setdefault(tile, {}).setdefault(layer, [])
                rows.append((1, [spot], tags))

    def poi(lat: float, lon: float, name: str, kind: str) -> None:
        add("poi", lat, lon, name=name, **{"class": kind})

    def station(lat: float, lon: float, name: str) -> None:
        kinds = {"class": "railway", "subclass": "station"}
        add("poi", lat, lon, name=name, **kinds)

    def street(lat: float, lon: float, name: str) -> None:
        ends = [(lat, lon - 0.002), (lat, lon + 0.002)]
        tags = {"name": name, "class": "minor"}
        add_line(detailed, "transportation_name", ends, tags)
        add_line(detailed, "transportation", ends, {"class": "minor"})

    add("place", *HARBOUR, far=True, name="Harbour", **{"class": "city"})
    add("place", *VICTORIA, far=True, name="Victoria", **{"class": "town"})
    add("place", *OTHER, far=True, name="Otherton", **{"class": "town"})
    add("place", 46.22, 15.31, far=True, name="Goza", **{"class": "island"})
    for n in range(4):
        name = f"Village {n}"
        add("place", 46.51 + n / 100, 15.02, name=name, **{"class": "village"})
    add("mountain_peak", 46.53, 15.01, name="Steep Hill", **{"class": "peak"})
    add(
        "aerodrome_label",
        46.45,
        15.05,
        far=True,
        name="Harbour International",
        **{"class": "international"},
    )
    add("place", *VICTORIA, name="Victoria", name_xx="Oldtown", **{"class": "town"})
    add("place", 46.501, 15.0005, name="Oldtown", **{"class": "suburb"})
    add("mountain_peak", 46.531, 15.012, name="Steep Cliffs", **{"class": "cliff"})
    add("place", 46.9, 15.1, far=True, name="Farland", **{"class": "country"})
    add("place", 46.2, 14.7, name="Lusk", **{"class": "town"})
    poi(46.9, 15.12, "Lusk", "bar")
    poi(46.504, 15.004, "Saflieni Hypogeum", "museum")
    tags = {"class": "museum", "rank": 1}
    add("poi", 46.507, 15.007, name="Grain Museum", name_xx="Mill Road", **tags)
    poi(46.508, 15.009, "Mill Road", "bus_stop")
    add(
        "poi",
        46.509,
        15.009,
        name="Old Spinoza Pier",
        rank=1,
        **{"class": "ferry_terminal"},
    )
    add("poi", 46.510, 15.011, name="Spinoza Bay", rank=9, **{"class": "bay"})
    poi(46.504, 15.005, "Harbour Marriott Hotel", "lodging")
    add("poi", 46.504, 15.006, name="Temples of Giants", name_xx="Gigantia")
    poi(46.505, 15.001, "Law Courts of Harbour Malta", "town_hall")
    poi(46.501, 15.001, "Victoria Goza Band Club", "bar")
    poi(46.502, 15.003, "Lawrence of Rome", "place_of_worship")
    poi(46.501, 15.004, "Airport 1", "bus")
    add(
        "poi",
        46.5005,
        15.0,
        name="Vaccination Centre",
        **{"class": "hospital", "subclass": "clinic"},
    )
    add(
        "poi",
        46.52,
        15.0,
        name="General Hospital",
        **{"class": "hospital", "subclass": "hospital"},
    )
    station(46.503, 15.002, "Elephant and Castle")
    station(46.503, 15.006, "Kings Cross")
    station(46.801, 15.301, "Otherton Halt")
    poi(46.802, 15.301, "Goods Yard", "industrial")
    add("poi", 46.5015, 15.0015, **{"class": "bank"})
    poi(46.507, 15.006, "Kāneʻohe Pub", "bar")
    poi(46.507, 15.008, "दिल्ली", "bar")
    poi(46.505, 15.005, "Northend", "bar")
    poi(46.505, 15.006, "Bank of Otherton", "bank")
    poi(46.9, 15.13, "Lusk", "museum")
    poi(46.905, 15.11, "Saint Olaf Clinic", "clinic")
    add("place", 46.41, 15.32, name="Far Point", **{"class": "village"})
    poi(46.221, 15.312, "Far Point Cafe", "cafe")
    poi(46.505, 15.012, "Marina", "jewelry")
    poi(46.506, 15.013, "Boats of Harbour", "marina")
    poi(46.507, 15.013, "Basilica Museum", "museum")
    poi(46.507, 15.014, "Basilica of the Sea", "place_of_worship")
    poi(46.201, 15.301, "Citadel", "museum")
    add("poi", 46.503, 15.008, name="Citadel", rank=1, **{"class": "insurance"})
    tags = {"class": "hamlet", "name_xx": "Santa Luzia, West Goza"}
    add("place", 46.25, 15.32, name="Santa Luzija", **tags)
    add("place", 46.47, 15.02, name="Santa Luzia", **{"class": "village"})
    add("place", 46.79, 15.31, far=True, name="Saint Olaf", **{"class": "village"})
    poi(46.504, 15.009, "Collegiate Chapel of Saint Olaf", "place_of_worship")
    add("place", 46.27, 15.31, name="San Polo Hill", **{"class": "quarter"})
    poi(46.221, 15.311, "San Polo Cafe", "cafe")
    poi(46.202, 15.302, "Old Chapel in the Citadel", "place_of_worship")
    add("place", 46.40, 15.31, far=True, name="Northend", **{"class": "village"})
    add("poi", 46.23, 15.31, name="Sailor", name_xx="Northend", **{"class": "statue"})
    poi(46.511, 15.012, "Top of the World", "viewpoint")
    lane = [(46.512, 15.012), (46.512, 15.014)]
    tags = {"name": "Paris Lane", "class": "service"}
    add_line(detailed, "transportation_name", lane, tags)
    for lat, lon in (HARBOUR, VICTORIA, OTHER):
        street(lat + 0.001, lon, "Church Street")
        street(lat + 0.002, lon, "Station Road")
    for n in range(260):
        street(46.60 + n / 1000, 14.80, "Long Street")
    street(VICTORIA[0] + 0.003, VICTORIA[1], "Long Street")
    return [
        ("index.html", "index.html", HTML, "<p>map</p>"),
        (
            "map-config.json",
            "map-config.json",
            "application/json",
            '{"bounds": [14.5, 45.5, 15.5, 47.0]}',
        ),
        ("search/Harbour", "Harbour", HTML, place_page("Harbour", *HARBOUR)),
        ("search/Oldtown", "Oldtown", HTML, place_page("Oldtown", 46.501, 15.0005)),
        *tile_rows(wide),
        *tile_rows(detailed),
    ]


@pytest.fixture(scope="module")
def map_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return write_zim(tmp_path_factory.mktemp("isles") / "maps_en_isles.zim", _rows())


@pytest.fixture(scope="module")
def ops(map_zim: Path) -> ZimOperations:
    return make_zim_ops(str(map_zim.parent))


@pytest.fixture(scope="module")
def ask(ops: ZimOperations, map_zim: Path) -> Any:
    def asked(query: str, **options: Any) -> str:
        answer = ops.answer_map_question(str(map_zim), query, **options)
        assert answer is not None
        return answer

    return asked


class TestWhichPlaceIsMeant:
    @pytest.mark.parametrize(
        ("query", "place"),
        [
            ("where is Harbour, Malta", "- Harbour (city): 46.5"),
            ("where is Victoria, Goza", "- Victoria (town): 46.2"),
            ("where is Victoria in Goza", "- Victoria (town): 46.2"),
        ],
    )
    def test_a_town_and_its_country(self, ask: Any, query: str, place: str) -> None:
        answer = ask(query)
        assert place in answer
        assert "Courts" not in answer and "Club" not in answer

    @pytest.mark.parametrize(
        "query",
        [
            "where is Church St, Victoria",
            "where is Church St. in Victoria",
            "where is Church St Victoria",
            "where is Station Rd, Victoria",
            "where is Station Rd Victoria",
        ],
    )
    def test_a_street_cut_short(self, ask: Any, query: str) -> None:
        assert "near Victoria: 46.20" in ask(query)

    def test_a_street_there_are_hundreds_of(self, ask: Any) -> None:
        """Those of the town are looked up, not the first two hundred."""
        answer = ask("where is Long Street, Victoria")
        assert "near Victoria: 46.203" in answer
        assert answer.count("- Long Street") == 1

    def test_more_than_are_listed(self, ask: Any) -> None:
        answer = ask("where is Church Street")
        assert answer.count("- Church Street") == 3 and "more" not in answer
        answer = ask("where is Long Street")
        assert answer.count("- Long Street") == 10
        assert re.search(r"at least \d+ more with that name: add the town", answer)

    @pytest.mark.parametrize(
        "query",
        [
            "how far is Rome from Harbour",
            "directions from Harbour to Rome",
            "what is near Rome",
        ],
    )
    def test_not_what_is_only_named_after_it(self, ask: Any, query: str) -> None:
        answer = ask(query)
        assert 'No place called "Rome"' in answer
        # Yet it may have been what was meant.
        assert "Lawrence of Rome" in answer

    def test_a_part_of_a_longer_name_will_do(self, ask: Any) -> None:
        assert "Law Courts of Harbour Malta" in ask("what is near the law courts")

    @pytest.mark.parametrize(
        "query",
        ["how far is the airport from Harbour", "directions to airport from Harbour"],
    )
    def test_the_airport_is_no_bus_stop(self, ask: Any, query: str) -> None:
        answer = ask(query)
        assert "Harbour International" in answer or "No way" in answer
        assert "Airport 1" not in answer

    @pytest.mark.parametrize(
        "query",
        [
            "how far is the nearest hospital from Harbour",
            "how far is it from Harbour to a hospital",
            "hospitals near Harbour",
        ],
    )
    def test_a_hospital_is_more_than_a_clinic(self, ask: Any, query: str) -> None:
        answer = ask(query)
        assert "General Hospital" in answer and "Vaccination" not in answer

    def test_the_nearest_is_one(self, ask: Any) -> None:
        answer = ask("how far is the nearest station from Harbour")
        assert "Elephant and Castle" in answer and "Other places" not in answer

    @pytest.mark.parametrize(
        "query",
        [
            "cafes near me",
            "what is near here",
            "directions from here to Victoria",
            "how far is Victoria from my location",
            "where is the nearest hospital",
            "where is the closest station?",
        ],
    )
    def test_where_somebody_is_cannot_be_known(self, ask: Any, query: str) -> None:
        answer = ask(query)
        assert "where you are" in answer and "No place called" not in answer

    def test_the_nearest_to_nowhere(self, ops: ZimOperations, map_zim: Path) -> None:
        nearest = "nearest hospital"
        answer = ops.answer_map_question(str(map_zim), nearest, topic=nearest)
        assert answer and "does not know where you are" in answer
        with zim_archive(map_zim) as archive:
            question = parse_map_question("cafes near me")
            assert ops.map_knows(archive, map_zim, question, wait=False) == []

    @pytest.mark.parametrize(
        ("query", "known"),
        [
            ("cafes near me", True),
            ("RESTAURANTS NEAR ME", True),
            ("what is near me", True),
            ("where is the nearest hospital", True),
            ("nearest bus stop", True),
            ("how far is Victoria from here", True),
            ("how do I get to my hotel", True),
            ("Italian restaurants near me", True),
            ("zebras near Harbour", True),
            ("where is Victoria, Goza", True),
            ("cafes near Victoria, Seychelles", True),
            ("Don't Stand So Close to Me", False),
            ("Throw Your Arms Around Me", False),
            ("Close to Us", False),
            ("close to me", False),
            ("stars near us", False),
            ("where is the closest galaxy", False),
            ("distance from here to the moon", False),
            ("how far is Hawaii from US", False),
            ("Around the World in Eighty Days", False),
            ("where is Victoria, Seychelles", False),
        ],
    )
    def test_what_only_sounds_like_a_place(
        self, ops: ZimOperations, map_zim: Path, query: str, known: bool
    ) -> None:
        """Songs, films and stars are not on a map that somebody also has."""
        question = parse_map_question(query)
        with zim_archive(map_zim) as archive:
            found = question and ops.map_knows(archive, map_zim, question, wait=True)
        assert (found is not None) is known

    def test_a_name_that_reads_like_us(self, ask: Any) -> None:
        assert _where_nobody_knows(MapQuestion("far", "US", "Harbour")) == ""
        assert _where_nobody_knows(MapQuestion("where", "", "US")) == ""
        assert _where_nobody_knows(MapQuestion("where", "", "us")) == ""
        assert _where_nobody_knows(MapQuestion("where", "", "my hotel")) != ""
        assert _where_nobody_knows(MapQuestion("near", "", "us")) != ""

    def test_which_name_is_missing(self, ask: Any) -> None:
        """Not the one that another way to read the question left over."""
        answer = ask("distance between Harbour and Nowhere and Victoria")
        assert 'No place called "Nowhere and Victoria"' in answer

    @pytest.mark.parametrize(
        ("query", "place"),
        [
            ("where is the Citadel, Goza", "- Citadel (museum"),
            ("what is near the Citadel, Victoria", "near Citadel"),
            ("where is Citadel in the Goza", "- Citadel (museum"),
            ("where is Church Street, Oldtown, Goza", "near Victoria: 46.20"),
            ("where is Northend, Goza", "- Northend (village): 46.4"),
            ("how far is Northend, Goza from Victoria", "22"),
            ("where is the Citadel", "- Citadel (museum"),
            ("where is the marina", "- Boats of Harbour (marina)"),
            ("where is Marina", "- Marina (jewelry"),
            ("where is the basilica", "- Basilica of the Sea"),
            ("where is the basilica in Harbour", "- Basilica of the Sea"),
            ("where is St Olaf, Harbour", "- Collegiate Chapel"),
            ("where is St Olaf", "- Saint Olaf (village)"),
            ("where is San Polo, Goza", "- San Polo Hill (quarter)"),
            ("where is Santa Luzia, Goza", "- Santa Luzija (hamlet)"),
            ("where is Northend, Harbour", "- Northend (bar)"),
            ("where is Otherton, Harbour", "- Otherton (town)"),
            ("where is Far Point, Goza", "- Far Point (village)"),
            ("where is St Olaf, Farland", "- Saint Olaf (village)"),
            ("where is the Hypogeum, Farland", "- Saflieni Hypogeum"),
            ("where is the Hypogeum, Nowhere", "- Saflieni Hypogeum"),
            ("where is Lusk", "- Lusk (town)"),
        ],
    )
    def test_a_place_in_an_area(self, ask: Any, query: str, place: str) -> None:
        answer = ask(query)
        first = answer.split("\n- ")[1] if query.startswith("where") else answer
        assert place in f"- {first}"
        assert "in the Citadel" not in first[:60]
        assert "Northend" not in query or "Sailor" not in answer

    def test_on_an_island_and_not_beyond_it(self, ask: Any) -> None:
        answer = ask("where is Church Street, Goza")
        assert "near Victoria" in answer and "near Harbour" not in answer
        assert "Oldtown (suburb)" not in ask("where is Oldtown, Goza")

    def test_a_part_of_a_name_in_another_town(self, ask: Any) -> None:
        """The Hypogeum is in Harbour, and Otherton has none."""
        assert "No place called" in ask("bars near the Hypogeum, Otherton")
        assert "Saflieni Hypogeum" in ask("bars near the Hypogeum, Harbour")

    def test_commas_with_nothing_between_them(self, ask: Any) -> None:
        answer = ask("where is Church Street,,,, Victoria")
        assert "near Victoria: 46.20" in answer and "Nothing on this" not in answer
        assert "Nothing on this" not in ask("where is Harbour, 46.5, 15.0")

    @pytest.mark.parametrize("name", ["Paris", "the World", "the Hypogeum, Nowhere"])
    def test_not_a_part_of_another_name(self, ask: Any, name: str) -> None:
        assert f'No place called "{name}"' in ask(f"restaurants near {name}")

    @pytest.mark.parametrize(
        "query",
        [
            "where is Victoria, Seychelles",
            "how far is Victoria, Seychelles from Harbour",
            "directions from Victoria, Seychelles to Church Street, Victoria",
            "what is near Victoria, Seychelles",
        ],
    )
    def test_an_area_that_is_not_on_the_map(self, ask: Any, query: str) -> None:
        answer = ask(query)
        assert "Victoria (town)" in answer or "Victoria" in answer
        assert 'Nothing on this map is called "Seychelles"' in answer
        assert len(ask(query, max_chars=600)) <= 600
        assert "Nothing on this map" not in ask(query.replace("Seychelles", "Goza"))

    @pytest.mark.parametrize(
        "query",
        [
            "where is the nearest hospital from Harbour",
            "where is the nearest hospital Harbour",
            "where is the closest hospital, Harbour?",
            "nearest hospital by Harbour",
            "where is the nearest hospital in Harbour",
            "nearest hospital to Harbour",
        ],
    )
    def test_the_nearest_to_a_place(self, ask: Any, query: str) -> None:
        answer = ask(query)
        assert "General Hospital" in answer and "Vaccination" not in answer

    @pytest.mark.parametrize(
        ("query", "what", "place"),
        [
            ("nearest galaxy to Earth", "galaxy", "Earth"),
            ("nearest Italian restaurant Harbour", "Italian restaurant", "Harbour"),
            ("closest bus stop", "bus stop", "here"),
            ("near Harbour", "", "Harbour"),
        ],
    )
    def test_what_is_the_nearest_to_what(
        self, query: str, what: str, place: str
    ) -> None:
        assert parse_map_question(query) == MapQuestion("near", what, place)

    def test_peaks_are_not_cliffs(self, ask: Any) -> None:
        answer = ask("peaks near Harbour")
        assert "Steep Hill" in answer and "Steep Cliffs" not in answer

    def test_a_name_with_many_commas(self, ask: Any) -> None:
        begun = time.perf_counter()
        many = ", ".join(f"x{n} in y{n}" for n in range(12))
        assert "No place called" in ask(f"what is near {many}")
        assert time.perf_counter() - begun < 2

    def test_what_kind_of_place_it_measured(self, ask: Any) -> None:
        answer = ask("how far is Elephant and Castle from Victoria")
        assert "Elephant and Castle (station)" in answer

    def test_its_namesakes(self, ask: Any) -> None:
        answer = ask("how far is Church Street from Harbour")
        assert "Other places with that name" in answer

    def test_a_number_for_those_that_are_not_listed(self, ask: Any) -> None:
        few = ask("how far is Church Street from Harbour")
        assert "more. Ask again" not in few
        many = ask("how far is Long Street from Harbour")
        assert re.search(r"; and \d+ more\. Ask again", many)

    def test_between_two_positions(self, ask: Any) -> None:
        assert "()" not in ask("how far is 46.5, 15.0 from 46.2, 15.3")
        assert "( " not in ask("how far is 46.5, 15.0 from 46.2, 15.3")

    @pytest.mark.parametrize(
        ("query", "station"),
        [
            ("how far is Harbour from the nearest station", "Elephant and Castle"),
            ("how far is the nearest station from Harbour", "Elephant and Castle"),
            ("how far is Goods Yard from the nearest station", "Otherton Halt"),
            ("how far is the nearest station from Goods Yard", "Otherton Halt"),
        ],
    )
    def test_the_nearest_to_the_other_end(
        self, ask: Any, query: str, station: str
    ) -> None:
        assert station in ask(query)

    def test_a_place_without_a_name(self, ask: Any) -> None:
        answer = ask("how far is the nearest bank from Harbour")
        assert "Unnamed bank" in answer

    def test_where_the_only_one_of_a_kind_is(self, ask: Any) -> None:
        """ "Where is the station" lists them. Which one is not said."""
        assert ask("where is the station").count("(station)") == 3

    @pytest.mark.parametrize("query", ["what is near Church", "what is near Elephant"])
    def test_one_word_of_a_name(self, ask: Any, query: str) -> None:
        answer = ask(query)
        if "Church" in query:
            assert "It is part of other names: Church Street" in answer
        else:
            assert "Elephant and Castle" in answer and "No place called" not in answer

    def test_nothing_like_it(self, ask: Any) -> None:
        answer = ask("what is near Xyzzy")
        assert 'No place called "Xyzzy"' in answer and "other names" not in answer

    def test_coordinates_have_no_name(self, ask: Any) -> None:
        answer = ask("where is 46.5, 15.0")
        assert "- 46.50000, 15.00000" in answer and "- :" not in answer


class TestANameThatIsKnownByOneWord:
    """Of a longer label, or in another language."""

    @pytest.mark.parametrize(
        ("query", "place"),
        [
            ("what is near the hypogeum", "Saflieni Hypogeum"),
            ("directions from Hypogeum to Harbour", "Saflieni Hypogeum"),
            ("what is near Marriott", "Harbour Marriott Hotel"),
            ("what is near Gigantia", "Temples of Giants"),
            ("what is near Spinoza", "# Named places near Spinoza Bay"),
            ("what is near Marriott, Harbour", "Harbour Marriott Hotel"),
        ],
    )
    def test_is_that_place(self, ask: Any, query: str, place: str) -> None:
        answer = ask(query)
        assert place in answer or "No way" in answer
        assert "No place called" not in answer

    def test_in_the_area_that_was_said(self, ask: Any) -> None:
        """Two towns are called Rabat, and one of them is on the other island."""
        assert "Oldtown (46.501" in ask("how far is Oldtown, Harbour from Kings Cross")
        answer = ask("where is Oldtown, Goza")
        assert "- Victoria (town)" in answer
        answer = ask("how far is Oldtown, Goza from Harbour")
        assert "Victoria (town)" in answer

    def test_a_town_of_a_country(self, ask: Any) -> None:
        """A country is as far as its middle, where there is a bar of that name."""
        answer = ask("where is Lusk, Farland")
        assert answer.index("- Lusk (town)") < answer.index("- Lusk (bar)")

    def test_not_of_one_in_another_language(self, ask: Any) -> None:
        """Only its other name has the word, and that is not on the map to see."""
        assert 'No place called "Mill"' in ask("what is near Mill")

    def test_after_what_has_it_on_its_label(self, ask: Any) -> None:
        """The museum has the better rank, and "Mill Road" in another language."""
        answer = ask("where is Mill Road")
        assert answer.index("- Mill Road (") < answer.index("- Grain Museum (")

    def test_before_there_is_an_index(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The city has the lower rank, but it is only also called Oldtown."""
        monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
        tile = tile_of(10, *HARBOUR)
        labels = [
            (1, [pixel(*tile, *point)], {"class": "town", **tags})
            for point, tags in (
                ((46.52, 15.03), {"name": "Victoria", "name_xx": "Oldtown", "rank": 1}),
                (HARBOUR, {"name": "Oldtown", "rank": 9}),
            )
        ]
        config = '{"bounds": [14.5, 45.5, 15.5, 47.0]}'
        rows = [
            ("index.html", "index.html", HTML, "<p>map</p>"),
            ("map-config.json", "map-config.json", "application/json", config),
            *tile_rows({tile: {"place": labels}}),
        ]
        path = write_zim(tmp_path / "maps_en_old.zim", rows)
        ops = make_zim_ops(str(tmp_path))
        answer = ops.answer_map_question(
            str(path), "how far is 46.6, 15.0 from Oldtown"
        )
        assert answer and "of Oldtown (town)" in answer


class TestTwoPlacesOfOneName:
    def test_each_stays_where_it_is(self, tmp_path: Path) -> None:
        """A village of a town's name, 20 km from it, is not in the town."""
        town, village = (46.50, 15.00), (46.50, 15.27)
        tile = tile_of(10, *town)
        label = (1, [pixel(*tile, *town)], {"name": "Ashford", "class": "town"})
        pages = [("Ashford, North", 46.51, 15.01), ("Ashford, South", *village)]
        rows = [
            ("index.html", "index.html", HTML, "<p>map</p>"),
            (
                "map-config.json",
                "map-config.json",
                "application/json",
                '{"bounds": [14.5, 45.5, 15.5, 47.0]}',
            ),
            (
                "search/Ashford (disambiguation)",
                "Ashford (disambiguation)",
                HTML,
                disambiguation_page("Ashford", pages),
            ),
            *tile_rows({tile: {"place": [label]}}),
        ]
        path = write_zim(tmp_path / "maps_en_two.zim", rows)
        ops = make_zim_ops(str(tmp_path))
        answer = ops.answer_map_question(str(path), "where is Ashford")
        assert answer and "15.0" in answer and "46.50000, 15.27000" in answer


class TestWhatIsAround:
    @pytest.mark.parametrize(
        ("query", "names"),
        [
            ("villages near Harbour", ["Village 0", "Village 3"]),
            ("villages near Harbour island", None),
            ("peaks near Harbour", ["Steep Hill"]),
            ("towns near Harbour", ["Victoria", "Otherton"]),
        ],
    )
    def test_what_a_tile_from_far_out_leaves_out(
        self, ask: Any, query: str, names: Any
    ) -> None:
        if names:
            answer = ask(query)
            assert all(f"- {name}" in answer for name in names)

    def test_without_an_index_too(
        self, monkeypatch: pytest.MonkeyPatch, map_zim: Path
    ) -> None:
        monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
        ops = make_zim_ops(str(map_zim.parent))
        answer = ops.answer_map_question(str(map_zim), "villages near Harbour")
        assert answer and "- Village 0" in answer

    def test_a_kind_is_counted_once(self, tmp_path: Path) -> None:
        """What is just past the edge of a tile is on the next one as well."""
        tile = tile_of(14, *HARBOUR)
        beside = (tile[0], tile[1] + 1, tile[2])
        tags = {"name": "Uno", "class": "cafe"}
        rows = [
            ("index.html", "index.html", HTML, "<p>map</p>"),
            (
                "map-config.json",
                "map-config.json",
                "application/json",
                '{"bounds": [14.5, 45.5, 15.5, 47.0]}',
            ),
            *tile_rows(
                {
                    tile: {"poi": [(1, [(4090, 2000)], tags)]},
                    beside: {"poi": [(1, [(-6, 2000)], tags)]},
                }
            ),
        ]
        path = write_zim(tmp_path / "maps_en_edge.zim", rows)
        ops = make_zim_ops(str(tmp_path))
        answer = ops.answer_map_question(str(path), "what is near 46.5, 15.0")
        assert answer and "cafe (1)" in answer


class TestHowAQuestionIsPut:
    @pytest.mark.parametrize(
        ("query", "start", "end"),
        [
            (
                "directions from Elephant and Castle to Kings Cross",
                "Elephant and Castle",
                "Kings Cross",
            ),
            (
                "directions to Elephant and Castle from Kings Cross",
                "Kings Cross",
                "Elephant and Castle",
            ),
            (
                "how far is it between Elephant and Castle and Kings Cross",
                "Elephant and Castle",
                "Kings Cross",
            ),
            (
                "how far is Elephant and Castle from Kings Cross",
                "Kings Cross",
                "Elephant and Castle",
            ),
            (
                "distance from Elephant and Castle to Kings Cross",
                "Elephant and Castle",
                "Kings Cross",
            ),
        ],
    )
    def test_a_name_with_and_in_it(
        self, ops: ZimOperations, query: str, start: str, end: str
    ) -> None:
        question = parse_map_question(query)
        assert question is not None
        readings = [(q.what, q.place) for q in question.readings]
        assert (start, end) in readings

    def test_the_reading_that_is_on_the_map(self, ask: Any) -> None:
        answer = ask("how far is it between Elephant and Castle and Kings Cross")
        assert answer.startswith("Kings Cross (station)")
        assert "of Elephant and Castle (station)" in answer

    @pytest.mark.parametrize(
        ("query", "mode"),
        [
            ("fastest route by bike from A to B", "bike"),
            ("directions by bike from A to B", "bike"),
            ("route on foot from A to B", "foot"),
            ("directions for walking from A to B", "foot"),
            ("directions from A to B by bus", ""),
        ],
    )
    def test_how_to_travel_comes_first(self, query: str, mode: str) -> None:
        question = parse_map_question(query)
        if mode:
            assert question == MapQuestion("route", "A", "B", mode)

    @pytest.mark.parametrize(
        "text",
        [
            "35.898, 14.512",
            "35.898 14.512",
            "35.898° N, 14.512° E",
            "35.898°N 14.512°E",
            "N 35.898, E 14.512",
            "35°53'52.8\"N 14°30'43.2\"E",
            "35° 53′ 52.8″ N, 14° 30′ 43.2″ E",
            "(35.898, 14.512)",
            "35.898N, 14.512E",
        ],
    )
    def test_ways_to_write_a_position(self, text: str) -> None:
        assert parse_coordinates(text) == pytest.approx((35.898, 14.512), abs=1e-6)

    @pytest.mark.parametrize(
        ("text", "point"),
        [
            ("33.86° S, 151.21° E", (-33.86, 151.21)),
            ("40.71 N 74.0 W", (40.71, -74.0)),
            ("\u221233.86, 151.21", (-33.86, 151.21)),
            ("151.21° E, 33.86° S", (-33.86, 151.21)),
        ],
    )
    def test_south_and_west(self, text: str, point: Tuple[float, float]) -> None:
        assert parse_coordinates(text) == pytest.approx(point)

    @pytest.mark.parametrize(
        "text", ["10 20", "Route 66 12", "95, 200", "12 N", "5 E 6 E", "2020 2021"]
    )
    def test_two_numbers_are_not_always_one(self, text: str) -> None:
        assert parse_coordinates(text) is None

    @pytest.mark.parametrize(
        "query",
        [
            "directions from 46.5011, 14.999 to 46.5012, 15.001",
            "directions from 46.5011, 14.999, to 46.5012, 15.001, by bike",
            "directions from Church Street, Harbour to Station Road, Harbour",
            "how far is it from Church Street, Harbour to Station Road, Victoria",
        ],
    )
    def test_a_comma_is_part_of_a_place(
        self, ops: ZimOperations, map_zim: Path, query: str
    ) -> None:
        answer = SimpleToolsHandler(ops).handle_zim_query(query, str(map_zim), {})
        assert "Multi-Entity" not in str(answer)
        assert "straight line" in str(answer) or "about 1 min" in str(answer)


class TestWhatIsNoPosition:
    @pytest.mark.parametrize(
        "text",
        ["95.1, 14.5", "35.8, 200.5", "N35.9N, 14.5E", "35.9 N, 14.5 N", "9" * 5_000],
    )
    def test_is_left_to_be_a_name(self, text: str) -> None:
        assert parse_coordinates(text) is None

    @pytest.mark.parametrize(
        ("foot", "inch", "degree"), [(0x2019, 0x201D, 0xB0), (0x2032, 0x2033, 0xBA)]
    )
    def test_marks_that_look_alike(self, foot: int, inch: int, degree: int) -> None:
        marks = {"'": chr(foot), '"': chr(inch), "*": chr(degree)}
        text = "35*53'52.8\"N 14*30'43.2\"E".translate(str.maketrans(marks))
        assert parse_coordinates(text) == pytest.approx((35.898, 14.512))


class TestWhatIsMeantByAnd:
    def test_may_be_either(self) -> None:
        question = parse_map_question("directions between A and B and C")
        assert question and [(r.what, r.place) for r in question.readings] == [
            ("A", "B and C"),
            ("A and B", "C"),
        ]

    @pytest.mark.parametrize(
        "query",
        [
            "how far is Elephant and Castle from Kings Cross and Bank",
            "directions from Rum and Coke to Gin and Tonic",
            "directions between A and B",
        ],
    )
    def test_is_known_where_only_one_reading_is_left(self, query: str) -> None:
        question = parse_map_question(query)
        assert question and question.readings == [question]


class TestNamesInOtherScripts:
    @pytest.mark.parametrize(
        ("marked", "plain"),
        [
            ([0x5D9, 0x5B0, 0x5E8, 0x5D5], [0x5D9, 0x5E8, 0x5D5]),
            ([0x645, 0x64F, 0x62F, 0x646], [0x645, 0x62F, 0x646]),
            ([0x6F, 0x338], [0x6F]),
        ],
    )
    def test_marks_that_are_mostly_left_out(
        self, marked: List[int], plain: List[int]
    ) -> None:
        """The vowels of Hebrew and Arabic, and a stroke through a letter."""
        assert fold_name("".join(map(chr, marked))) == "".join(map(chr, plain))

    @pytest.mark.parametrize(
        ("name", "typed"),
        [
            ("Kāneʻohe", "Kaneohe"),
            ("Kāneʻohe", "Kane'ohe"),
            ("Kāne‘ohe", "kaneohe"),
            ("Hawaiʼi", "Hawaii"),
            ("L’Aquila", "L'Aquila"),
            ("Zürich", "Zurich"),
            ("Διονύσιος", "Διονυσιος"),
            ("مُحَمَّد", "محمد"),
        ],
    )
    def test_marks_that_are_left_out(self, name: str, typed: str) -> None:
        assert fold_name(name) == fold_name(typed)

    @pytest.mark.parametrize(
        ("one", "other"),
        [
            ("バス", "ハス"),
            ("バス", "パス"),
            ("दिल्ली", "दल"),
            ("เชียงใหม่", "เชยงใหม"),
        ],
    )
    def test_marks_that_make_another_word(self, one: str, other: str) -> None:
        assert fold_name(one) != fold_name(other)

    @pytest.mark.parametrize("name", ["दिल्ली", "ঢাকা", "เชียงใหม่", "ကျောင်း"])
    def test_a_word_stays_whole(self, name: str) -> None:
        assert len(fold_name(name).split()) == 1

    def test_found_by_name(self, ask: Any) -> None:
        assert "- दिल्ली (bar)" in ask("where is दिल्ली")
        assert "Kāneʻohe Pub" in ask("where is Kaneohe Pub")

    @pytest.mark.parametrize(
        ("name", "folded"),
        [
            ("St Paul's", "saint pauls"),
            ("St. Julian's", "saint julians"),
            ("Church St", "church street"),
            ("St John St", "saint john street"),
            ("Old Mill Rd.", "old mill road"),
            ("St", "saint"),
        ],
    )
    def test_saint_or_street(self, name: str, folded: str) -> None:
        assert fold_name(name) == folded


class TestWithoutAnIndex:
    def test_one_that_cannot_be_made(
        self, monkeypatch: pytest.MonkeyPatch, map_zim: Path
    ) -> None:
        """What the answer leaves out is said, and the next question tries again."""

        def broken(archive: Any) -> MapIndex:
            raise sqlite3.OperationalError("unable to open database file")

        ops = make_zim_ops(str(map_zim.parent))
        with monkeypatch.context() as patched:
            patched.setattr(MapIndex, "in_memory", broken)
            answer = ops.answer_map_question(str(map_zim), "banks near Harbour")
        assert answer and "could not be indexed" in answer
        monkeypatch.setattr(registry, "RETRY_AFTER_S", 0.0)
        answer = ops.answer_map_question(str(map_zim), "banks near Harbour")
        assert answer and "could not be indexed" not in answer

    def test_labels_that_take_too_long(
        self, monkeypatch: pytest.MonkeyPatch, map_zim: Path
    ) -> None:
        monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
        monkeypatch.setattr("openzim_mcp.map_questions._MOST_SECONDS_FOR_LABELS", -1.0)
        ops = make_zim_ops(str(map_zim.parent))
        answer = ops.answer_map_question(str(map_zim), "how far is Goza from Otherton")
        assert answer and "No place called" in answer

    def test_labels_that_unpack_to_too_much(
        self, monkeypatch: pytest.MonkeyPatch, map_zim: Path
    ) -> None:
        monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
        question = "how far is Goza from Otherton"
        ops = make_zim_ops(str(map_zim.parent))
        answer = ops.answer_map_question(str(map_zim), question)
        assert answer and "Goza (island)" in answer
        monkeypatch.setattr("openzim_mcp.zim.maps._MAX_UNPACKED_LABELS", 1)
        answer = ops.answer_map_question(str(map_zim), question)
        assert not answer or "Goza (island)" not in answer

    def test_a_search_says_that_it_is_missing(
        self, monkeypatch: pytest.MonkeyPatch, map_zim: Path
    ) -> None:
        def broken(archive: Any) -> MapIndex:
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(MapIndex, "in_memory", broken)
        ops = make_zim_ops(str(map_zim.parent))
        text = ops.search_zim_file(str(map_zim), "Church Street")
        assert "could not be indexed" in text


class TestSearch:
    def test_the_others_of_a_name(self, ops: ZimOperations, map_zim: Path) -> None:
        """A page called so is not all there is."""
        found = ops.search_zim_file_data(str(map_zim), "Harbour", 10, 0)
        titles = [row["title"] for row in found["results"]]
        assert titles[0] == "Harbour"
        assert "Harbour International" in titles
