"""Directions worked out from the roads on a map's tiles (#524).

A tile draws roads and does not say which of them meet. These tests draw small
layouts the way a tile builder does, cut at tile edges, and check the way found.
"""

from __future__ import annotations

import re
from pathlib import Path
from random import Random
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from openzim_mcp import map_routes
from openzim_mcp.map_questions import MapQuestion, NamedPlace, parse_map_question
from openzim_mcp.map_routes import (
    FoundRoutes,
    Route,
    TooManyRoadsError,
    find_route,
    render_route,
)
from tests._map_archive_helpers import (
    EXTENT,
    LINE,
    _field,
    _uint,
    add_line,
    place_page,
    tile_of,
    tile_rows,
    write_zim,
)
from tests.conftest_v2_fixtures import make_zim_ops

Point = Tuple[float, float]
LAT, LON = 46.5, 15.0


def at(east: float, north: float) -> Point:
    """A position in metres from the middle of the layout."""
    return LAT + north / 111_195, LON + east / 76_542


class Town:
    """Tiles with roads on them."""

    def __init__(self) -> None:
        self.tiles: Dict[Any, Any] = {}

    def road(
        self,
        points: Sequence[Tuple[float, float]],
        name: str = "",
        kind: str = "minor",
        zooms: Sequence[int] = (14,),
        number: str = "",
        **tags: Any,
    ) -> "Town":
        line = [at(*point) for point in points]
        for zoom in zooms:
            add_line(self.tiles, "transportation", line, {"class": kind, **tags}, zoom)
            if name or number:
                # "English / Local", as an answer writes it.
                english, _, local = name.rpartition(" / ")
                named = {"class": kind, "name:en": english, "name": local}
                named["ref"] = number
                named = {key: value for key, value in named.items() if value}
                add_line(self.tiles, "transportation_name", line, named, zoom)
        return self

    def route(self, start: Point, end: Point, mode: str = "car") -> Optional[Route]:
        rows = {path: body for path, _t, _m, body in tile_rows(self.tiles)}
        return find_route(at(*start), at(*end), mode, rows.get)

    def find(self, start: Point, end: Point, mode: str = "car") -> Route:
        route = self.route(start, end, mode)
        assert route is not None
        return route


def roads(route: Route) -> List[str]:
    return [step.road for step in route.steps]


def turns(route: Route) -> List[str]:
    return [step.turn for step in route.steps]


class TestTheWay:
    def test_along_one_street(self) -> None:
        route = (
            Town().road([(-500, 0), (500, 0)], "Long Street").find((-400, 0), (400, 0))
        )
        assert route.metres == pytest.approx(800, rel=0.01)
        assert roads(route) == ["Long Street"]
        assert turns(route) == ["Start heading east on"]

    def test_the_quicker_way_is_not_always_the_shorter(self) -> None:
        town = Town()
        town.road([(0, 0), (2_000, 0)], "Back Lane", kind="service")
        town.road([(0, 0), (0, 300), (2_000, 300), (2_000, 0)], "Ring", kind="trunk")
        assert roads(town.find((0, 0), (2_000, 0))) == ["Ring"]
        # On foot the short way is the quick way.
        assert roads(town.find((0, 0), (2_000, 0), "foot")) == ["Back Lane"]

    def test_a_one_way_street_is_not_driven_against(self) -> None:
        town = Town()
        town.road([(0, 0), (500, 0)], "One Way", oneway=1)
        town.road([(500, 0), (500, 300), (0, 300), (0, 0)], "Round")
        assert roads(town.find((0, 0), (500, 0))) == ["One Way"]
        assert roads(town.find((500, 0), (0, 0))) == ["Round"]
        assert roads(town.find((500, 0), (0, 0), "bike")) == ["Round"]
        assert roads(town.find((500, 0), (0, 0), "foot")) == ["One Way"]

    def test_a_one_way_street_drawn_backwards(self) -> None:
        town = Town().road([(0, 0), (500, 0)], "One Way", oneway=-1)
        town.road([(500, 0), (500, 300), (0, 300), (0, 0)], "Round")
        assert roads(town.find((500, 0), (0, 0))) == ["One Way"]
        assert roads(town.find((0, 0), (500, 0))) == ["Round"]

    def test_one_way_holds_for_a_start_and_end_on_the_same_street(self) -> None:
        town = Town().road([(0, 0), (600, 0)], "One Way", oneway=1)
        town.road([(600, 0), (600, 200), (0, 200), (0, 0)], "Round")
        assert town.find((100, 0), (400, 0)).metres == pytest.approx(300, abs=5)
        around = town.find((400, 0), (100, 0))
        assert around.metres == pytest.approx(200 + 200 + 600 + 200 + 100, abs=10)

    def test_across_many_tiles(self) -> None:
        town = Town()
        town.road([(-6_000, -40), (6_000, 5_000)], "Diagonal", zooms=(11, 14))
        route = town.find((-6_000, -40), (6_000, 5_000))
        assert route.metres == pytest.approx(13_015, rel=0.01)
        assert roads(route) == ["Diagonal"]

    def test_already_there(self) -> None:
        route = Town().road([(0, 0), (500, 0)], "Here").find((100, 0), (100, 0))
        assert route.metres == pytest.approx(0, abs=1)


class TestWhereRoadsMeet:
    def test_a_side_street_meets_the_middle_of_a_road(self) -> None:
        # The main road has no point where the side street ends on it.
        town = Town().road([(-500, 0), (500, 0)], "Main")
        town.road([(37, 0), (37, 400)], "Side")
        route = town.find((-500, 0), (37, 400))
        assert roads(route) == ["Main", "Side"]
        assert turns(route)[1] == "Turn left onto"
        assert route.metres == pytest.approx(937, rel=0.01)

    def test_a_bridge_does_not_meet_the_road_below(self) -> None:
        town = Town().road([(-500, 0), (500, 0)], "Below")
        town.road([(0, -500), (0, 500)], "Bridge", brunnel="bridge")
        assert town.route((-500, 0), (0, 500)) is None

    def test_streets_that_cross_meet(self) -> None:
        # Neither has a point where they cross.
        town = Town().road([(-500, 0), (500, 20)], "Across")
        town.road([(-30, -500), (10, 500)], "Up")
        route = town.find((-500, 0), (10, 500))
        assert roads(route) == ["Across", "Up"]

    @pytest.mark.parametrize("tags", [{"brunnel": "tunnel"}, {"layer": 1}])
    def test_a_road_at_another_height_is_not_met(self, tags: Dict[str, Any]) -> None:
        town = Town().road([(-500, 0), (500, 20)], "Across")
        town.road([(-30, -500), (10, 500)], "Up", **tags)
        assert town.route((-500, 0), (10, 500)) is None

    def test_a_dead_end_below_a_bridge_does_not_meet_it(self) -> None:
        town = Town().road([(0, 0), (0, 500)], "Dead End")
        town.road([(-500, 0), (500, 0)], "Bridge", brunnel="bridge")
        assert town.route((0, 500), (500, 0)) is None

    def test_a_road_goes_on_at_the_end_of_a_bridge(self) -> None:
        # Half a metre apart, as two tiles may round it.
        town = Town().road([(-500, 0), (0, 0)], "Bridge", brunnel="bridge")
        town.road([(0.5, 0.5), (500, 0)], "Road")
        assert roads(town.find((-500, 0), (500, 0))) == ["Bridge", "Road"]

    def test_streets_that_nearly_touch_do_not_meet(self) -> None:
        town = Town().road([(0, 0), (500, 0)], "One")
        town.road([(515, 0), (900, 0)], "Other")
        assert town.route((0, 0), (900, 0)) is None

    def test_a_dead_end_near_a_sloping_road_does_not_meet_it(self) -> None:
        # Inside the box around the road, and 280 m from the road itself.
        town = Town().road([(-300, -300), (300, 300)], "Slope")
        town.road([(200, -200), (200, -400)], "Stub")
        assert town.route((-300, -300), (200, -400)) is None

    def test_a_road_that_stops_short_of_another_does_not_cross_it(self) -> None:
        # Drawn on, it would. It ends 15 m before.
        town = Town().road([(0, 0), (400, 400)], "Slope")
        town.road([(100, 300), (215, 236)], "Short")
        assert roads(town.find((0, 0), (100, 300))) == ["Slope"]

    def test_a_line_past_the_corner_of_a_tile_is_not_on_it(self) -> None:
        assert map_routes._clip((-10, 5), (5, -10), 100) is None
        assert map_routes._clip((-10, 15), (15, -10), 100) == ((0, 5), (5, 0))

    def test_a_detailed_tile_meets_a_coarse_one(self) -> None:
        # Exact tiles are read around each end only.
        town = Town()
        town.road([(-30_000, 100), (30_000, 900)], "Highway", "trunk", zooms=(11, 14))
        route = town.find((-30_000, 100), (30_000, 900))
        assert route.metres == pytest.approx(60_005, rel=0.01)
        assert roads(route) == ["Highway"]


def test_a_bend_that_touches_a_road_joins_it() -> None:
    # The bend is the eastern end of one road and the whole width of the other.
    town = (
        Town()
        .road([(0, 0), (100, 0), (0, 50)], "Bend")
        .road([(100, -200), (100, 200)], "Straight")
    )
    assert roads(town.find((20, 0), (100, 200))) == ["Bend", "Straight"]


class TestWhoMayUseIt:
    @pytest.mark.parametrize(
        ("mode", "expected"),
        [("car", "Motorway"), ("bike", "Lane"), ("foot", "Lane")],
    )
    def test_a_motorway_is_for_cars(self, mode: str, expected: str) -> None:
        town = Town().road([(0, 0), (3_000, 0)], "Motorway", "motorway")
        town.road([(0, 0), (0, 200), (3_000, 200), (3_000, 0)], "Lane")
        assert roads(town.find((0, 0), (3_000, 0), mode)) == [expected]

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [("car", "Road"), ("bike", "Road"), ("foot", "Steps")],
    )
    def test_steps_are_for_walkers(self, mode: str, expected: str) -> None:
        town = Town().road([(0, 0), (200, 0)], "Steps", "path", subclass="steps")
        town.road([(0, 0), (0, 300), (200, 300), (200, 0)], "Road")
        assert roads(town.find((0, 0), (200, 0), mode)) == [expected]

    @pytest.mark.parametrize("tags", [{"access": "no"}, {"access": "private"}])
    def test_a_private_road_is_not_used(self, tags: Dict[str, str]) -> None:
        town = Town().road([(0, 0), (500, 0)], "Private", **tags)
        assert town.route((0, 0), (500, 0)) is None

    @pytest.mark.parametrize("kind", ["rail", "minor_construction", "aerialway"])
    def test_what_is_not_a_road_is_not_used(self, kind: str) -> None:
        town = Town().road([(0, 0), (500, 0)], "Line", kind)
        for mode in ("car", "bike", "foot"):
            assert town.route((0, 0), (500, 0), mode) is None

    @pytest.mark.parametrize(
        ("kind", "tags", "mode", "kmh"),
        [
            ("motorway", {}, "car", 105),
            ("motorway", {"ramp": 1}, "car", 45),
            ("path", {}, "foot", 4.8),
            ("path", {"subclass": "steps"}, "foot", 2.5),
            ("minor", {}, "bike", 16),
            ("track", {}, "bike", 10),
            # A footpath is for pushing a bike along, unless it says otherwise.
            ("path", {}, "bike", 5),
            ("path", {"subclass": "cycleway"}, "bike", 16),
            ("path", {"bicycle": "yes"}, "bike", 16),
        ],
    )
    def test_how_fast(
        self, kind: str, tags: Dict[str, Any], mode: str, kmh: float
    ) -> None:
        route = Town().road([(0, 0), (900, 0)], "", kind, **tags)
        found = route.find((0, 0), (900, 0), mode)
        assert found.metres / found.seconds * 3.6 == pytest.approx(kmh, rel=0.01)

    def test_nobody_walks_along_an_expressway(self) -> None:
        town = Town().road([(0, 0), (900, 0)], "", "trunk", expressway=1)
        assert town.route((0, 0), (900, 0), "foot") is None
        assert town.route((0, 0), (900, 0), "car") is not None

    def test_a_ferry_is_named_and_takes_its_time(self) -> None:
        town = Town().road([(-500, 0), (0, 0)], "Quay")
        town.road([(0, 0), (3_000, 0)], "Island Ferry", "ferry")
        town.road([(3_000, 0), (3_500, 0)], "Harbour")
        route = town.find((-500, 0), (3_500, 0))
        assert roads(route) == ["Quay", "Island Ferry", "Harbour"]
        assert turns(route)[1] == "Take the ferry"
        assert route.seconds > 20 * 60

    def test_a_ferry_is_not_taken_to_save_a_minute(self) -> None:
        town = Town().road([(0, 0), (1_000, 0)], "Ferry", "ferry")
        town.road([(0, 0), (0, 600), (1_000, 600), (1_000, 0)], "Bridge Road")
        assert roads(town.find((0, 0), (1_000, 0))) == ["Bridge Road"]

    def test_ferries_that_cross_at_sea_do_not_meet(self) -> None:
        """Nobody changes ships there."""
        town = Town().road([(-300, 0), (0, 0)], "North Quay")
        town.road([(0, 0), (4_000, 4_000)], "East Ferry", "ferry")
        town.road([(0, 4_000), (4_000, 0)], "West Ferry", "ferry")
        town.road([(4_000, 0), (4_300, 0)], "South Quay")
        assert town.route((-300, 0), (4_300, 0)) is None

    def test_a_change_of_ship_is_a_step_of_its_own(self) -> None:
        town = Town().road([(-300, 0), (0, 0)], "Quay")
        town.road([(0, 0), (2_000, 0)], "First Ferry", "ferry")
        town.road([(2_000, 0), (4_000, 0)], "Second Ferry", "ferry")
        town.road([(4_000, 0), (4_300, 0)], "Harbour")
        route = town.find((-300, 0), (4_300, 0))
        assert roads(route) == ["Quay", "First Ferry", "Second Ferry", "Harbour"]

    def test_lines_that_share_a_stretch_are_one_ship(self) -> None:
        town = Town().road([(-300, 0), (0, 0)], "Quay")
        town.road([(0, 0), (130, 0)], "Island Ferry", "ferry")
        town.road([(130, 0), (160, 0)], "Harbour Cruise", "ferry")
        town.road([(160, 0), (4_000, 0)], "Island Ferry", "ferry")
        town.road([(4_000, 0), (4_300, 0)], "Harbour")
        route = town.find((-300, 0), (4_300, 0))
        assert roads(route) == ["Quay", "Island Ferry", "Harbour"]


class TestStartAndEnd:
    def test_from_beside_the_road(self) -> None:
        town = Town().road([(-500, 0), (500, 0)], "Street")
        route = town.find((-400, 80), (400, -30))
        assert route.start_gap_m == pytest.approx(80, abs=2)
        assert route.end_gap_m == pytest.approx(30, abs=2)
        assert route.metres == pytest.approx(800, rel=0.01)

    def test_a_driveway_that_joins_nothing_is_passed_over(self) -> None:
        town = Town().road([(-500, 0), (500, 0)], "Street")
        town.road([(-400, 40), (-380, 60)], "Drive")
        route = town.find((-400, 50), (400, 0))
        assert roads(route) == ["Street"]
        assert route.start_gap_m == pytest.approx(50, abs=2)

    def test_separate_islands_have_no_way_between(self) -> None:
        town = Town().road([(0, 0), (500, 0)], "One")
        town.road([(5_000, 0), (5_500, 0)], "Other")
        assert town.route((0, 0), (5_500, 0)) is None

    @pytest.mark.parametrize("flip", [False, True])
    def test_a_street_nothing_leads_to_is_passed_over(self, flip: bool) -> None:
        # It comes in from beyond the edge of the map, one way.
        town = Town().road([(-500, 0), (500, 0)], "Street")
        town.road([(400, 300), (400, 0)], "From Outside", oneway=-1 if flip else 1)
        ends = [(-400, 0), (400, 120)]
        route = town.find(*(ends[::-1] if flip else ends))
        assert roads(route) == ["Street"]
        gap = route.start_gap_m if flip else route.end_gap_m
        assert gap == pytest.approx(120, abs=2)

    def test_a_street_that_leads_nowhere_is_passed_over(self) -> None:
        # It leaves the map, one way, so nobody can set off along it.
        town = Town().road([(-500, 0), (500, 0)], "Street")
        town.road([(400, 0), (400, 300)], "To Outside", oneway=1)
        route = town.find((400, 120), (-400, 0))
        assert roads(route) == ["Street"]
        assert route.start_gap_m == pytest.approx(120, abs=2)

    def test_five_kilometres_is_measured_in_every_direction(self) -> None:
        town = Town().road([(0, 0), (500, 0)], "Street")
        assert town.route((-4_500, 0), (500, 0)) is not None
        # 4.5 km each way is 6.4 km off.
        assert town.route((-4_500, 4_500), (500, 0)) is None

    @pytest.mark.parametrize("flip", [False, True])
    def test_across_the_date_line(self, flip: bool) -> None:
        tiles: Dict[Any, Any] = {}
        line = [(-17.0, 179.98), (-17.0, 180.02)]
        add_line(tiles, "transportation", line, {"class": "minor"})
        rows = {path: body for path, _t, _m, body in tile_rows(tiles)}
        ends = [(-17.0, 179.985), (-17.0, -179.985)]
        route = find_route(*(ends[::-1] if flip else ends), "car", rows.get)
        assert route is not None
        assert route.metres == pytest.approx(3_190, rel=0.01)

    def test_no_road_for_miles(self) -> None:
        town = Town().road([(0, 0), (500, 0)], "Street")
        assert town.route((0, 0), (0, 9_000)) is None

    def test_a_long_way_round_is_found_all_the_same(self) -> None:
        # Two points either side of a fjord.
        town = Town()
        shore = [(0, 0), (0, 14_000), (400, 14_000), (400, 0)]
        town.road(shore, "Fjord Road", "primary", zooms=(11, 14))
        route = town.find((0, 0), (400, 0))
        assert route.metres == pytest.approx(28_400, rel=0.01)

    def test_a_farm_far_up_a_small_road(self) -> None:
        """From far out a tile leaves small roads away, also near the ends."""
        town = Town().road([(0, 0), (40_000, 0)], "Main", "primary", zooms=(11, 14))
        town.road([(20_000, 0), (20_000, 15_000)], "Valley Road")
        route = town.find((0, 0), (20_000, 15_000))
        assert roads(route) == ["Main", "Valley Road"]
        assert route.metres == pytest.approx(35_000, rel=0.01)

    def test_more_roads_than_there_is_time_for(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """That is not the same as no way, and is not worked out again."""
        town = Town().road([(0, 0), (900, 0)], "Street")
        monkeypatch.setattr(map_routes, "_MAX_SEGMENTS", 0)
        with pytest.raises(TooManyRoadsError):
            town.route((0, 0), (900, 0))
        rows = {path: body for path, _t, _m, body in tile_rows(town.tiles)}
        asked: List[str] = []

        def read(path: str) -> Any:
            asked.append(path)
            return rows.get(path)

        kept = FoundRoutes()
        ends = at(0, 0), at(900, 0)
        for _ in range(2):
            with pytest.raises(TooManyRoadsError):
                kept.find("map", *ends, "car", read)
            before, asked = len(asked), asked
        assert len(asked) == before
        question = MapQuestion("route", "A", "B", "car")
        a, b = (NamedPlace(name, "", *end) for name, end in zip("AB", ends))
        answer = render_route(
            question,
            a,
            b,
            lambda one, other, mode: kept.find("map", one, other, mode, read),
            limit=10,
            offset=0,
        )
        assert "No way" not in answer and "too many roads" in answer


class TestWhatIsRead:
    @pytest.mark.parametrize(("km", "between"), [(100, 11), (200, 9)])
    def test_the_further_the_coarser(self, km: int, between: int) -> None:
        asked: List[str] = []

        def read(path: str) -> None:
            asked.append(path)

        assert find_route(at(0, 0), at(km * 1_000, 0), "car", read) is None
        zooms = [int(path.split("/")[1]) for path in asked]
        assert min(zooms) == between
        assert zooms.count(between) < 700
        # Every street is read near both ends.
        ends = [tile_of(14, *at(*end)) for end in ((0, 0), (km * 1_000, 0))]
        assert {f"tiles/{z}/{x}/{y}.pbf" for z, x, y in ends} <= set(asked)


class TestFoundBefore:
    def _town(self) -> Tuple[Dict[str, Any], List[str]]:
        town = Town().road([(0, 0), (900, 0)], "Street")
        return {path: body for path, _t, _m, body in tile_rows(town.tiles)}, []

    def test_each_way_of_travelling_is_its_own_answer(self) -> None:
        rows, _ = self._town()
        kept = FoundRoutes()
        by = {
            mode: kept.find("map", at(0, 0), at(900, 0), mode, rows.get)
            for mode in ("car", "foot", "bike")
        }
        assert len({route.seconds for route in by.values() if route}) == 3

    def test_only_the_last_few_are_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(map_routes, "_MAX_KEPT", 2)
        rows, asked = self._town()

        def read(path: str) -> Any:
            asked.append(path)
            return rows.get(path)

        def worked_out(end: int) -> bool:
            asked.clear()
            assert kept.find("map", at(0, 0), at(end, 0), "car", read) is not None
            return bool(asked)

        kept = FoundRoutes()
        assert [worked_out(end) for end in (100, 200, 300)] == [True] * 3
        assert not worked_out(300)
        assert not worked_out(200)
        assert worked_out(100)


class TestSteps:
    def test_turns_are_told_apart(self) -> None:
        town = Town()
        town.road([(0, 0), (300, 0)], "First")
        town.road([(300, 0), (300, -300)], "Right")
        town.road([(300, -300), (600, -400)], "Left")
        town.road([(600, -400), (900, -480)], "Straight")
        town.road([(900, -480), (700, -380)], "Back")
        route = town.find((0, 0), (700, -380))
        assert list(zip(turns(route), roads(route))) == [
            ("Start heading east on", "First"),
            ("Turn right onto", "Right"),
            ("Turn left onto", "Left"),
            ("Continue onto", "Straight"),
            ("Turn sharp left onto", "Back"),
        ]

    def test_steps_add_up(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "First")
        town.road([(300, 0), (300, 700)], "Second")
        route = town.find((50, 0), (300, 600))
        assert [round(s.metres, -1) for s in route.steps] == [250, 600]
        assert sum(s.metres for s in route.steps) == pytest.approx(route.metres)

    def test_a_few_metres_without_a_name_are_not_a_step(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "First")
        town.road([(300, 0), (320, 0)])
        town.road([(320, 0), (600, 0)], "First")
        assert roads(town.find((0, 0), (600, 0))) == ["First"]

    def test_a_road_without_a_name_is_described(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "First")
        town.road([(300, 0), (300, 400)], kind="track")
        route = town.find((0, 0), (300, 400), "foot")
        assert roads(route) == ["First", "unnamed track"]

    def test_a_number_holds_a_road_together(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "Beggen Street", number="N 7")
        town.road([(300, 0), (700, 0)], "Mill Street", number="N 7;B 1")
        town.road([(700, 0), (1_000, 0)], number="N 7")
        route = town.find((0, 0), (1_000, 0))
        assert roads(route) == ["N 7"]
        assert route.steps[0].metres == pytest.approx(1_000, rel=0.01)

    def test_a_name_for_most_of_the_way_is_kept(self) -> None:
        town = Town().road([(0, 0), (800, 0)], "Beggen Street", number="7")
        town.road([(800, 0), (1_000, 0)], number="7;8")
        town.road([(1_000, 0), (1_500, 0)], number="8")
        route = town.find((0, 0), (1_500, 0))
        assert roads(route) == ["Beggen Street (7)", "road 8"]

    def test_a_road_translated_in_places_is_one_road(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "Triq San Pawl")
        town.road([(300, 0), (800, 0)], "Saint Paul Street / Triq San Pawl")
        route = town.find((0, 0), (800, 0))
        assert roads(route) == ["Saint Paul Street / Triq San Pawl"]

    def test_the_scraps_of_a_junction_are_not_steps(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "Long Road")
        town.road([(300, 0), (300, 6)], "Cross Street")
        town.road([(300, 6), (600, 6)], "Long Road")
        town.road([(600, 6), (600, 300)], "End Road")
        town.road([(600, 300), (605, 300)], "Last Scrap")
        route = town.find((0, 0), (605, 300))
        assert roads(route) == ["Long Road", "End Road"]
        assert sum(s.metres for s in route.steps) == pytest.approx(route.metres)

    def test_a_scrap_at_the_start_is_not_a_step(self) -> None:
        town = Town().road([(0, 0), (8, 0)], "First Scrap")
        town.road([(8, 0), (8, 400)], "Long Road")
        route = town.find((0, 0), (8, 400))
        assert roads(route) == ["Long Road"]
        assert turns(route) == ["Start heading north on"]

    def test_two_scraps_are_still_directions(self) -> None:
        town = Town().road([(0, 0), (6, 0)], "One").road([(6, 0), (6, 6)], "Two")
        assert len(town.find((0, 0), (6, 6)).steps) == 1

    def test_a_motorway_unnamed_on_a_coarse_tile_goes_on(self) -> None:
        town = Town()
        for start in (-30_000, -10_000, 10_000):
            line = [(start, 0), (start + 20_000, 0)]
            name = "" if start == -10_000 else "A1"
            town.road(line, kind="motorway", zooms=(11, 14), number=name)
        route = town.find((-30_000, 0), (30_000, 0))
        assert roads(route) == ["A1"]

    def test_a_name_left_out_of_a_coarse_tile_is_looked_up(self) -> None:
        town = Town()
        for start, number in ((-30_000, "A1"), (-10_000, "B7"), (10_000, "A1")):
            line = [(start, 0), (start + 20_000, 0)]
            drawn = "" if number == "B7" else number
            town.road(line, kind="trunk", zooms=(11,), number=drawn)
            town.road(line, kind="trunk", zooms=(14,), number=number)
        # Another road beside it is not mistaken for it.
        town.road([(-10_000, 30), (10_000, 30)], "Farm Lane")
        route = town.find((-30_000, 0), (30_000, 0))
        assert roads(route) == ["A1", "B7", "A1"]

    def test_an_unnamed_street_is_not_given_the_name_before_it(self) -> None:
        town = Town().road([(0, 0), (300, 0)], "First")
        town.road([(300, 0), (700, 0)])
        route = town.find((0, 0), (700, 0))
        assert roads(route) == ["First", "unnamed street"]

    def test_a_ferry_that_is_named_only_in_part(self) -> None:
        town = Town().road([(-300, 0), (0, 0)], "Quay")
        town.road([(0, 0), (2_000, 0)], "Island Ferry", "ferry")
        town.road([(2_000, 0), (4_000, 0)], kind="ferry")
        town.road([(4_000, 0), (4_300, 0)], "Harbour")
        route = town.find((-300, 0), (4_300, 0))
        assert roads(route) == ["Quay", "Island Ferry", "Harbour"]

    def test_a_ferry_drawn_in_pieces_is_one_crossing(self) -> None:
        town = Town().road([(-500, 0), (0, 0)], "Quay")
        town.road([(0, 0), (2_000, 0)], "Island Ferry", "ferry")
        town.road([(2_000, 0), (2_004, 0)], kind="ferry")
        town.road([(2_004, 0), (4_000, 0)], "Island Ferry", "ferry")
        town.road([(4_000, 0), (4_500, 0)], "Harbour")
        route = town.find((-500, 0), (4_500, 0))
        assert roads(route) == ["Quay", "Island Ferry", "Harbour"]
        assert route.seconds < 40 * 60


class TestDamagedTiles:
    @pytest.mark.parametrize("seed", range(40))
    def test_nothing_in_a_tile_stops_the_search(self, seed: int) -> None:
        random = Random(seed)
        town = (
            Town().road([(-500, 0), (500, 0)], "Main").road([(0, 0), (0, 400)], "Side")
        )
        rows = {path: body for path, _t, _m, body in tile_rows(town.tiles)}
        for path, body in rows.items():
            damaged = bytearray(body)
            for _ in range(random.randrange(1, 8)):
                damaged[random.randrange(len(damaged))] = random.randrange(256)
            rows[path] = bytes(damaged)
        find_route(at(-500, 0), at(0, 400), "car", rows.get)

    def test_a_road_that_cannot_be_read_does_not_hide_the_others(self) -> None:
        town = Town().road([(-500, 0), (500, 0)], "Main")
        rows = {path: body for path, _t, _m, body in tile_rows(town.tiles)}
        # A line whose last number is cut off, on a layer of its own.
        line = _field(2, _field(2, b"\0\0") + _uint(3, LINE) + _field(4, b"\x09\x80"))
        broken = _field(1, b"transportation") + line + _field(3, b"class")
        broken += _field(4, _field(1, b"minor")) + _uint(5, EXTENT) + _uint(15, 2)
        rows = {path: _field(3, broken) + body for path, body in rows.items()}
        assert find_route(at(-500, 0), at(500, 0), "car", rows.get) is not None

    def test_an_endless_tile_is_given_up_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(map_routes, "_MAX_SEGMENTS", 3)
        town = Town()
        for n in range(6):
            town.road([(0, n * 50), (500, n * 50)], f"Road {n}")
        with pytest.raises(TooManyRoadsError):
            town.route((0, 0), (500, 250))

    def test_a_tangle_of_names_is_given_up_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        town = Town().road([(n * 10, 0) for n in range(50)])
        for _ in range(60):
            line = [at(0, 0), at(490, 0)]
            tags = {"class": "minor", "name": "Main"}
            add_line(town.tiles, "transportation_name", line, tags)
        assert roads(town.find((0, 0), (490, 0))) == ["Main"]
        monkeypatch.setattr(map_routes, "_MAX_CHECKS", 1_000)
        with pytest.raises(TooManyRoadsError):
            town.route((0, 0), (490, 0))

    @pytest.mark.parametrize(
        ("roads", "checks"),
        [
            # One road back and forth beside itself.
            ([[(n % 2 * 90, n * 2) for n in range(200)]], 2_500),
            # The same across itself, where comparing alone is not too much.
            ([[(n % 2 * 90, n % 7) for n in range(200)]], 50_000),
            # Loose ends lying beside each other.
            ([[(n % 20, n), (n % 20 + 5, n + 0.5)] for n in range(100)], 5_000),
        ],
        ids=["pairs", "crossings", "ends"],
    )
    def test_a_tangle_is_given_up_on(
        self, roads: Any, checks: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        town = Town()
        for road in roads:
            town.road(road)
        start, end = roads[0][0], roads[0][-1]
        assert town.route(start, end) is not None
        monkeypatch.setattr(map_routes, "_MAX_CHECKS", checks)
        with pytest.raises(TooManyRoadsError):
            town.route(start, end)

    def test_long_roads_are_not_filed_without_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Each is on some two hundred squares of the grid, before any comparing.
        town = Town()
        for n in range(10):
            town.road([(0, n * 9), (1_500, 1_400 + n * 9)])
        monkeypatch.setattr(map_routes, "_crossings", lambda *_args: iter(()))
        assert town.route((0, 0), (1_500, 1_400)) is not None
        monkeypatch.setattr(map_routes, "_MAX_CHECKS", 1_000)
        with pytest.raises(TooManyRoadsError):
            town.route((0, 0), (1_500, 1_400))

    def test_names_are_not_filed_without_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        town = Town().road([(0, 0), (490, 0)])
        for _ in range(60):
            line = [at(0, 400), at(490, 400)]
            tags = {"class": "minor", "name": "Main"}
            add_line(town.tiles, "transportation_name", line, tags)
        assert town.route((0, 0), (490, 0)) is not None
        monkeypatch.setattr(map_routes, "_MAX_CHECKS", 200)
        with pytest.raises(TooManyRoadsError):
            town.route((0, 0), (490, 0))


class TestReadingTheQuestion:
    @pytest.mark.parametrize(
        ("query", "mode"),
        [
            ("directions from Old Town to New Town", "car"),
            ("Directions from Old Town to New Town?", "car"),
            ("driving directions from Old Town to New Town", "car"),
            ("route from Old Town to New Town", "car"),
            ("how do I get from Old Town to New Town", "car"),
            ("how do I get to New Town from Old Town", "car"),
            ("directions to New Town from Old Town", "car"),
            ("drive from Old Town to New Town", "car"),
            ("fastest way from Old Town to New Town by car", "car"),
            ("walk from Old Town to New Town", "foot"),
            ("how long does it take to walk from Old Town to New Town", "foot"),
            ("walking distance between Old Town and New Town", "foot"),
            ("how do I get from Old Town to New Town on foot", "foot"),
            ("directions from Old Town to New Town walking", "foot"),
            ("cycle route between Old Town and New Town", "bike"),
            ("how to get to New Town from Old Town by bike", "bike"),
            ("how far is it to drive from Old Town to New Town", "car"),
            ("directions Old Town to New Town", "car"),
        ],
    )
    def test_ways_to_ask(self, query: str, mode: str) -> None:
        expected = MapQuestion("route", "Old Town", "New Town", mode)
        assert parse_map_question(query) == expected

    @pytest.mark.parametrize(
        "query", ["directions to New Town", "how do I get to New Town"]
    )
    def test_without_a_start(self, query: str) -> None:
        assert parse_map_question(query) == MapQuestion("route", "", "New Town", "car")

    @pytest.mark.parametrize(
        "query",
        [
            "how far is Old Town from New Town",
            "distance from New Town to Old Town",
        ],
    )
    def test_a_distance_stays_a_distance(self, query: str) -> None:
        question = parse_map_question(query)
        assert question is not None
        assert question.ask == "far"

    @pytest.mark.parametrize(
        "query", ["walk of fame", "route 66", "directions", "drive", "the way of tea"]
    )
    def test_other_uses_of_the_words(self, query: str) -> None:
        question = parse_map_question(query)
        assert question is None or question.ask != "route"


@pytest.fixture(scope="module")
def map_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    town = Town().road([(-500, 0), (500, 0)], "Main Street")
    town.road([(37, 0), (37, 400)], "Side Street")
    for n in range(10):
        corner = 2_000 + 200 * n
        town.road([(corner, corner), (corner, corner + 200)], f"North Lane {n}")
        town.road([(corner, corner + 200), (corner + 200, corner + 200)], f"East {n}")
    rows = [
        ("index.html", "index.html", "text/html", "<p>map</p>"),
        ("tiles/0/0/0.pbf", "world", "application/x-protobuf", b""),
        ("search/West", "West", "text/html", place_page("West", *at(-450, 0))),
        ("search/North", "North", "text/html", place_page("North", *at(37, 390))),
        ("search/Isle", "Isle", "text/html", place_page("Isle", *at(0, 60_000))),
        ("search/Zig", "Zig", "text/html", place_page("Zig", *at(2_000, 2_000))),
        ("search/Zag", "Zag", "text/html", place_page("Zag", *at(4_000, 4_000))),
        ("search/Far", "Far", "text/html", place_page("Far", 20.0, 100.0)),
        *tile_rows(town.tiles),
    ]
    return write_zim(tmp_path_factory.mktemp("roads") / "maps_en_roads.zim", rows)


class TestTheAnswer:
    def _ask(self, zim: Path, query: str, **options: Any) -> str:
        ops = make_zim_ops(str(zim.parent))
        answer = ops.answer_map_question(str(zim), query, **options)
        assert answer is not None
        return answer

    def test_directions(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "directions from West to North")
        assert answer.startswith("# West to North by car")
        assert "880 m, about 2 min" in answer
        assert "1. Start heading east on Main Street, 490 m" in answer
        assert "2. Turn left onto Side Street, 390 m" in answer
        assert "3. Arrive at North" in answer
        assert "turn restrictions" in answer

    def test_on_foot(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "walk from West to North")
        assert answer.startswith("# West to North on foot")
        assert "about 11 min" in answer

    def test_no_road_there(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "directions from West to Isle")
        assert "No way by car from West to Isle was found on this map" in answer
        assert "60.0 km" in answer

    def test_too_far(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "directions from West to Far")
        assert "more than 1,000 km" in answer
        answer = self._ask(map_zim, "walk from West to Isle")
        assert "more than 50 km" in answer
        assert "by car" in answer

    def test_without_a_start(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "directions to North")
        assert "`directions from <place> to North`" in answer

    def test_an_unknown_end(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "directions from West to Atlantis")
        assert 'No place called "Atlantis" on this map' in answer

    def test_a_distance_says_how_to_ask_for_the_way(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "how far is North from West")
        assert "`directions from West to North`" in answer

    def test_a_long_list_of_steps_is_paged(self, map_zim: Path) -> None:
        answer = self._ask(map_zim, "directions from West to North", limit=1)
        assert "2. Turn" not in answer
        assert "pass `offset=1` for the other 2 steps" in answer
        answer = self._ask(map_zim, "directions from West to North", limit=5, offset=1)
        assert "1. Start" not in answer
        assert "2. Turn left onto Side Street" in answer

    def test_the_next_page_does_not_work_the_way_out_again(
        self, map_zim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops = make_zim_ops(str(map_zim.parent))
        query = "walk from Zig to Zag"
        first = ops.answer_map_question(str(map_zim), query, limit=2)
        monkeypatch.setattr(map_routes, "find_route", None)
        second = ops.answer_map_question(str(map_zim), query, limit=2, offset=2)
        assert first is not None and "2. " in first
        assert second is not None and "3. " in second
        # The other way round is another way.
        with pytest.raises(TypeError):
            ops.answer_map_question(str(map_zim), "walk from Zag to Zig")

    def test_a_replaced_map_is_read_again(self, tmp_path: Path) -> None:
        def draw(name: str) -> Path:
            town = Town().road([(-500, 0), (500, 0)], name)
            rows = [
                ("index.html", "index.html", "text/html", "<p>map</p>"),
                ("tiles/0/0/0.pbf", "world", "application/x-protobuf", b""),
                *tile_rows(town.tiles),
            ]
            return write_zim(tmp_path / f"{name}.zim", rows)

        zim = tmp_path / "map.zim"
        start, end = at(-400, 0), at(400, 0)
        query = f"directions from {start[0]}, {start[1]} to {end[0]}, {end[1]}"
        ops = make_zim_ops(str(tmp_path))
        draw("Old Street").replace(zim)
        assert "Old Street" in str(ops.answer_map_question(str(zim), query))
        draw("Longer New Street").replace(zim)
        assert "Longer New Street" in str(ops.answer_map_question(str(zim), query))

    def test_a_short_budget_drops_steps_not_words(self, map_zim: Path) -> None:
        whole = self._ask(map_zim, "walk from Zig to Zag")
        short = self._ask(map_zim, "walk from Zig to Zag", max_chars=900)
        assert len(whole) > 900 >= len(short)
        assert "20. " in whole
        shown = [line for line in short.splitlines() if re.match(r"\d+\. ", line)]
        assert f"pass `offset={len(shown)}` for the other {21 - len(shown)}" in short
        assert "follow the signs" in short
