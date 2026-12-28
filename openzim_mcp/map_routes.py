"""Find the way between two places from the roads drawn on a map's tiles.

A tile holds the lines of its roads, cut at its edges, with their class and
which way they run. It does not say which roads meet, so that is worked out:

- roads that share a point meet there,
- roads that cross, and a road that ends on another, meet with no such point too,
  because builders drop the points a drawing can do without,
- a bridge or a tunnel meets the roads around it at its two ends only.

Reading every road between two cities would take minutes. Exact tiles are read
around both ends and coarse ones, which hold the main roads, in between.

The map has no turn restrictions, so an answer is a good guess at the way and
says so. Like ``map_questions`` this module is given a function that reads a
tile and knows nothing about archives.
"""

from __future__ import annotations

import heapq
import logging
import math
import threading
from bisect import bisect_right
from collections import Counter, OrderedDict, defaultdict
from itertools import count, islice
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from openzim_mcp.map_entries import (
    _LINE,
    _MAX_ZOOM,
    _ROADS,
    TILE_ERRORS,
    _Feature,
    _label,
    _one_line,
    _path_vertices,
    _Tile,
)
from openzim_mcp.map_questions import (
    _EARTH_RADIUS_M,
    _STREET_LAYER,
    MapQuestion,
    NamedPlace,
    Point,
    ReadTile,
    _distance,
    _pixels,
    features_of,
    metres,
    metres_between,
)
from openzim_mcp.map_view import Drawing

logger = logging.getLogger(__name__)

# Positions are whole units of the deepest tiles, counted from the map's top
# left corner: 0.4 m at 50 degrees north.
_TILE_UNITS = 4_096
_MAP_UNITS: int = 2**_MAX_ZOOM * _TILE_UNITS
_Spot = Tuple[int, int]

_ROAD_LAYER = "transportation"
_FERRY = "ferry"
_FERRY_KMH = 20.0
# Waiting for it and boarding.
_FERRY_WAIT_S = 1_200.0

CAR, FOOT, BIKE = "car", "foot", "bike"
MODE_WORDS = {CAR: "by car", FOOT: "on foot", BIKE: "by bike"}
# Straight-line limits. Paths are on the deepest tiles only, so on foot and by
# bike every tile between the two ends has to be read.
LIMITS_KM = {CAR: 1_000, FOOT: 50, BIKE: 50}

_CAR_KMH = {
    "motorway": 105.0,
    "trunk": 80.0,
    "primary": 60.0,
    "secondary": 50.0,
    "tertiary": 45.0,
    "minor": 30.0,
    "service": 15.0,
}
_RAMP_KMH = 45.0
_WALK_KMH, _STEPS_KMH = 4.8, 2.5
_BIKE_KMH, _TRACK_KMH, _PUSH_KMH = 16.0, 10.0, 5.0
_OPEN_TO_ALL = frozenset({"yes", "designated", "permissive"})
_WALKED = frozenset({"path", "track"}) | frozenset(_CAR_KMH) - {"motorway"}
_FASTEST_KMH = {CAR: 105.0, FOOT: 20.0, BIKE: 20.0}

# Every road is read this close to the two ends, and the larger ones in between.
_EXACT_WITHIN_M = 4_000.0
# How far outside the straight line to look: first a little, then, when that
# finds nothing, a lot, and last for a small road that goes on for longer. As
# (times the distance, plus metres, metres from the ends with every road).
_DETOURS = (
    (1.25, 6_000.0, _EXACT_WITHIN_M),
    (2.5, 40_000.0, _EXACT_WITHIN_M),
    (1.25, 6_000.0, 20_000.0),
)
_COARSE_ZOOM, _COARSER_ZOOM = 11, 9
_COARSER_FROM_M = 150_000.0
# About the roads of a small country.
_MAX_SEGMENTS = 1_500_000
# Comparing roads with each other. Amsterdam to Utrecht takes a million.
_MAX_CHECKS = 20_000_000
_CROSSING_CHECKS = 10
_MAX_GAP_M = 5_000.0
# The nearest road may be a drive that joins nothing. The next one is taken when
# it is at most this much further: as (times the distance, plus metres).
_NEXT_ROAD = (1.5, 250.0)

# Two ends this close, in units of the tile they are on, are one.
_JOIN_UNITS = 2.5
_COARSE_JOIN_UNITS = 3.75
_GRID = 256
# A name is drawn on a line of its own, along the road it names.
_NAME_UNITS = 8.0
# What is shorter than this between two roads is part of a junction. Coarse tiles
# are off by several times as much.
_JUNCTION_M, _NAMED_JUNCTION_M = 40.0, 15.0
_COARSE_TIMES = 4
_SAME_SHIP_M = 500.0
_LOOK_UP_M = 500.0
_MAX_KEPT = 32
_TURN_LOOK_M = 30.0
# How far a drawn line may be from the road, and the most points it has. With
# more, that distance is doubled until they do.
_LINE_UNITS = 4.0
_MAX_LINE = 1_000


class Step(NamedTuple):
    """One line of directions."""

    turn: str
    road: str
    metres: float


class Route(NamedTuple):
    """The way found. The gaps are from each end to the nearest road."""

    metres: float
    seconds: float
    steps: List[Step]
    start_gap_m: float
    end_gap_m: float
    line: Sequence[Point] = ()


class _Segment(NamedTuple):
    """A straight piece of road between two spots. ``one_way`` is 1, 0 or -1."""

    a: _Spot
    b: _Spot
    kmh: float
    one_way: int
    zoom: int
    kind: str
    level: Any


class _Edge(NamedTuple):
    """A way from one spot to the next."""

    origin: _Spot
    to: _Spot
    metres: float
    seconds: float
    segment: _Segment


class _Snap(NamedTuple):
    """Where a place meets a road: ``along`` is 0 at ``a`` and 1 at ``b``."""

    gap_m: float
    segment: _Segment
    along: float
    spot: _Spot


# Stand-ins, off the map, for a spot along a road where the way starts or ends.
_START: _Spot = (-(2**40), 0)
_GOAL: _Spot = (-(2**40), 1)


class TooManyRoadsError(Exception):
    """The tiles hold more roads than there is time to search."""


def find_route(start: Point, end: Point, mode: str, read: ReadTile) -> Optional[Route]:
    """The quickest way between two positions, or ``None`` when there is none.

    Raises ``TooManyRoadsError`` when it could not look at all of them.
    """
    a, b = _spot(start), _spot(end)
    # The short way round the date line.
    if b[0] - a[0] > _MAP_UNITS / 2:
        b = (b[0] - _MAP_UNITS, b[1])
    elif a[0] - b[0] > _MAP_UNITS / 2:
        b = (b[0] + _MAP_UNITS, b[1])
    for times, plus, exact_m in _DETOURS:
        if exact_m > _EXACT_WITHIN_M and mode != CAR:
            break
        longest_m = metres(start, end) * times + plus
        try:
            tiles = _tiles_between(a, b, mode, longest_m, exact_m)
            route = _Roads(tiles, mode, read).route(a, b)
        except TooManyRoadsError:
            logger.info("too many roads between %s and %s", start, end)
            raise
        if route is not None:
            return route
    return None


class FoundRoutes:
    """The ways a server worked out last.

    A long way takes seconds to find, and its next page asks for it again.
    """

    def __init__(self) -> None:
        """Start with none."""
        self._kept: "OrderedDict[Tuple[Any, ...], Optional[Route] | TooManyRoadsError]"
        self._kept = OrderedDict()
        self._lock = threading.Lock()

    def find(
        self, source: str, start: Point, end: Point, mode: str, read: ReadTile
    ) -> Optional[Route]:
        """``find_route`` on the map that ``source`` names, or what it said before."""
        key = (source, start, end, mode)
        found: Optional[Route] | TooManyRoadsError
        with self._lock:
            known = key in self._kept
            found = self._kept.get(key)
        if not known:
            try:
                found = find_route(start, end, mode, read)
            except TooManyRoadsError as e:
                found = e.with_traceback(None)
        with self._lock:
            self._kept[key] = found
            self._kept.move_to_end(key)
            while len(self._kept) > _MAX_KEPT:
                self._kept.popitem(last=False)
        if isinstance(found, TooManyRoadsError):
            raise TooManyRoadsError
        return found


# --- Which tiles to read ---------------------------------------------------


def _spot(point: Point) -> _Spot:
    x, y = _pixels(_MAX_ZOOM, *point)
    return round(x * _TILE_UNITS), round(y * _TILE_UNITS)


def _unit_metres(y: float) -> float:
    """What one unit is worth on the ground at a height on the map."""
    around = 2 * math.pi * _EARTH_RADIUS_M / _MAP_UNITS
    return around / math.cosh(math.pi * (1 - 2 * y / _MAP_UNITS))


def _tiles_between(
    a: _Spot, b: _Spot, mode: str, longest_m: float, exact_m: float
) -> Iterator[_Tile]:
    """Tiles a way of at most ``longest_m`` could cross, coarse in the middle."""
    unit = _unit_metres((a[1] + b[1]) / 2)
    longest = longest_m / unit
    exact = exact_m / unit
    apart = math.dist(a, b)
    zoom = _MAX_ZOOM
    if mode == CAR:
        zoom = _COARSE_ZOOM if apart * unit < _COARSER_FROM_M else _COARSER_ZOOM
    size = _MAP_UNITS // 2**zoom
    margin = (longest - apart) / 2
    for x in range(
        math.floor((min(a[0], b[0]) - margin) / size),
        math.floor((max(a[0], b[0]) + margin) / size) + 1,
    ):
        for y in range(
            max(0, math.floor((min(a[1], b[1]) - margin) / size)),
            min(2**zoom, math.floor((max(a[1], b[1]) + margin) / size) + 1),
        ):
            yield from _split(_Tile(zoom, x, y), a, b, longest, exact)


def _split(
    tile: _Tile, a: _Spot, b: _Spot, longest: float, exact: float
) -> Iterator[_Tile]:
    """``tile``, or the tiles inside it near ``a`` and ``b``."""
    size = _MAP_UNITS // 2**tile.z
    from_a, from_b = _tile_gap(tile, size, a), _tile_gap(tile, size, b)
    if from_a + from_b > longest:
        return
    if tile.z == _MAX_ZOOM or min(from_a, from_b) > exact:
        yield tile
        return
    zoom = _COARSE_ZOOM if tile.z < _COARSE_ZOOM else _MAX_ZOOM
    times = 2 ** (zoom - tile.z)
    for x in range(tile.x * times, (tile.x + 1) * times):
        for y in range(tile.y * times, (tile.y + 1) * times):
            yield from _split(_Tile(zoom, x, y), a, b, longest, exact)


def _tile_gap(tile: _Tile, size: int, spot: _Spot) -> float:
    """How far a spot is outside a tile."""
    x, y = tile.x * size, tile.y * size
    return math.hypot(
        max(x - spot[0], 0, spot[0] - x - size), max(y - spot[1], 0, spot[1] - y - size)
    )


# --- The roads -------------------------------------------------------------


def _speed(mode: str, tags: Dict[str, Any]) -> float:
    """How fast one may go on a road in km/h; 0 when one may not."""
    kind, narrow = str(tags.get("class")), tags.get("subclass")
    if kind == _FERRY:
        return _FERRY_KMH
    closed = tags.get("access") in ("no", "private")
    if mode == CAR:
        kmh = 0.0 if closed else _CAR_KMH.get(kind, 0.0)
        return min(kmh, _RAMP_KMH) if tags.get("ramp") else kmh
    allowed = tags.get("foot" if mode == FOOT else "bicycle")
    if kind not in _WALKED or allowed == "no" or tags.get("expressway"):
        return 0.0
    if closed and allowed not in _OPEN_TO_ALL:
        return 0.0
    if mode == FOOT:
        return _STEPS_KMH if narrow == "steps" else _WALK_KMH
    if narrow == "steps":
        return 0.0
    if kind == "path" and narrow != "cycleway" and allowed not in _OPEN_TO_ALL:
        return _PUSH_KMH
    return _TRACK_KMH if kind == "track" else _BIKE_KMH


class _Roads:
    """The roads on some tiles, and which of them meet."""

    def __init__(self, tiles: Iterable[_Tile], mode: str, read: ReadTile) -> None:
        self._mode = mode
        self._read = read
        self._edges: Dict[_Spot, List[_Edge]] = defaultdict(list)
        # Every road between two junctions, both ways as one.
        self._pieces: List[_Segment] = []
        segments: List[_Segment] = []
        for tile in tiles:
            room = _MAX_SEGMENTS + 1 - len(segments)
            segments += islice(self._segments(tile), room)
            if len(segments) > _MAX_SEGMENTS:
                raise TooManyRoadsError
        self._connect(segments)

    def _segments(self, tile: _Tile) -> Iterator[_Segment]:
        content = self._read(tile.path)
        if content is None:
            return
        for feature in features_of(content, frozenset({_ROAD_LAYER})):
            kmh = _speed(self._mode, feature.tags)
            if feature.kind != _LINE or not kmh:
                continue
            one_way = feature.tags.get("oneway")
            if self._mode == FOOT or one_way not in (1, -1):
                one_way = 0
            level = (feature.tags.get("brunnel"), feature.tags.get("layer"))
            kind = str(feature.tags.get("class"))
            if feature.tags.get("ramp"):
                kind = "ramp"
            for a, b in _lines_on(tile, feature):
                yield _Segment(a, b, kmh, int(one_way), tile.z, kind, level)

    def _connect(self, segments: List[_Segment]) -> None:
        """Cut the segments where others meet them and link the pieces."""
        cuts, joints = _junctions(segments)
        for number, segment in enumerate(segments):
            along = {spot: _along(segment, spot)[0] for spot in cuts.get(number, ())}
            spots = sorted(along, key=lambda spot: along[spot])
            for one, other in zip([segment.a, *spots], [*spots, segment.b]):
                if one != other:
                    self._link(segment._replace(a=one, b=other))
        for joint in joints:
            self._link(joint)
        # A ferry is waited for wherever it is boarded.
        for edges in self._edges.values():
            ashore = any(edge.segment.kind != _FERRY for edge in edges)
            for i, edge in enumerate(edges):
                if ashore and edge.segment.kind == _FERRY:
                    edges[i] = edge._replace(seconds=edge.seconds + _FERRY_WAIT_S)

    def _link(self, piece: _Segment) -> None:
        length = _length(piece.a, piece.b)
        seconds = length / (piece.kmh / 3.6)
        self._pieces.append(piece)
        if piece.one_way >= 0:
            self._edges[piece.a].append(_Edge(piece.a, piece.b, length, seconds, piece))
        if piece.one_way <= 0:
            self._edges[piece.b].append(_Edge(piece.b, piece.a, length, seconds, piece))

    # --- Searching ---

    def route(self, a: _Spot, b: _Spot) -> Optional[Route]:
        """The quickest way between two spots."""
        for islands in (self._islands, self._ways_round):
            island = islands()
            starts, ends = self._snaps(a, island), self._snaps(b, island)
            shared = sorted(
                starts.keys() & ends.keys(),
                key=lambda i: starts[i].gap_m + ends[i].gap_m,
            )
            for i in shared[:2]:
                start, end = starts[i], ends[i]
                path = self._search(start, end)
                if path is not None:
                    return Route(
                        sum(edge.metres for edge in path),
                        sum(edge.seconds for edge in path),
                        self._steps((start.spot, end.spot), path),
                        start.gap_m,
                        end.gap_m,
                        _line((start.spot, end.spot), path),
                    )
        return None

    def _islands(self) -> Dict[_Spot, _Spot]:
        """For each spot, one that stands for all the roads joined to it."""
        parent: Dict[_Spot, _Spot] = {}

        def top(spot: _Spot) -> _Spot:
            while (above := parent.setdefault(spot, spot)) != spot:
                parent[spot] = parent[above]
                spot = parent[spot]
            return spot

        for piece in self._pieces:
            parent[top(piece.a)] = top(piece.b)
        return {spot: top(spot) for spot in list(parent)}

    def _ways_round(self) -> Dict[_Spot, _Spot]:
        """The same for the spots one can go to and come back from.

        A one-way street can lead off the map, or start beyond it. This is
        Kosaraju's method: whatever the search from a spot meets against the
        traffic, taken in the right order, can also be reached from it.
        """
        if all(piece.one_way == 0 for piece in self._pieces):
            return {}
        against: Dict[_Spot, List[_Spot]] = defaultdict(list)
        for spot, edges in self._edges.items():
            for edge in edges:
                against[edge.to].append(spot)
        order: List[_Spot] = []
        seen: Set[_Spot] = set()
        for first in list(self._edges):
            # The second visit to a spot comes after all it leads to.
            stack = [(first, False)]
            while stack:
                spot, finished = stack.pop()
                if finished:
                    order.append(spot)
                elif spot not in seen:
                    seen.add(spot)
                    stack.append((spot, True))
                    stack += [(e.to, False) for e in self._edges.get(spot, ())]
        group: Dict[_Spot, _Spot] = {}
        for first in reversed(order):
            left = [first]
            while left:
                spot = left.pop()
                if spot not in group:
                    group[spot] = first
                    left += against.get(spot, ())
        return group

    def _snaps(self, spot: _Spot, island: Dict[_Spot, _Spot]) -> Dict[_Spot, _Snap]:
        """The nearest road on each island of roads close to a spot."""
        unit = _unit_metres(spot[1])
        reach = _MAX_GAP_M / unit
        nearest: Dict[_Spot, _Snap] = {}
        if not island:
            return nearest
        for piece in self._pieces:
            (ax, ay), (bx, by) = piece.a, piece.b
            if (
                piece.kind == _FERRY
                or island.get(piece.a) != island.get(piece.b)
                or min(ax, bx) - reach > spot[0]
                or max(ax, bx) + reach < spot[0]
                or min(ay, by) - reach > spot[1]
                or max(ay, by) + reach < spot[1]
            ):
                continue
            along, gap = _along(piece, spot)
            known = nearest.get(island[piece.a])
            if gap <= reach and (known is None or gap * unit < known.gap_m):
                on = round(ax + along * (bx - ax)), round(ay + along * (by - ay))
                nearest[island[piece.a]] = _Snap(gap * unit, piece, along, on)
        if not nearest:
            return {}
        times, plus = _NEXT_ROAD
        furthest = min(snap.gap_m for snap in nearest.values()) * times + plus
        return {i: snap for i, snap in nearest.items() if snap.gap_m <= furthest}

    def _search(self, start: _Snap, end: _Snap) -> Optional[List[_Edge]]:
        """A* over the junctions, from a spot on one road to a spot on another."""
        # A straight line at full speed is never slower than the road.
        smallest = min(_unit_metres(start.spot[1]), _unit_metres(end.spot[1]))
        rate = smallest * 0.9 / (_FASTEST_KMH[self._mode] / 3.6)
        into = dict(_ways_onto(end))
        best: Dict[_Spot, float] = {}
        came: Dict[_Spot, _Edge] = {}
        order = count()
        queue: List[Tuple[float, int, float, _Edge]] = []

        def add(edge: _Edge, seconds: float) -> None:
            seconds += edge.seconds
            if seconds < best.get(edge.to, math.inf):
                best[edge.to] = seconds
                left = 0.0 if edge.to == _GOAL else math.dist(edge.to, end.spot)
                heapq.heappush(
                    queue, (seconds + left * rate, next(order), seconds, edge)
                )

        for edge in _ways_off(start, end):
            add(edge, 0.0)
        while queue:
            _least, _n, seconds, edge = heapq.heappop(queue)
            here = edge.to
            if here in came:
                continue
            came[here] = edge
            if here == _GOAL:
                return _walk_back(came)
            for onward in self._edges.get(here, ()):
                if onward.to not in came:
                    add(onward, seconds)
            if here in into:
                add(into[here], seconds)
        return None

    # --- Describing ---

    def _steps(self, ends: Tuple[_Spot, _Spot], path: List[_Edge]) -> List[Step]:
        """The way as a list of roads, with the turn onto each."""
        names = _Names(self._read)
        runs: List[_Run] = []
        for edge in path:
            a = ends[0] if edge.origin == _START else edge.origin
            b = ends[1] if edge.to == _GOAL else edge.to
            if a != b:
                name, number = names.along(edge.segment, a, b)
                run = _Run(edge.segment, name, number, [a, b], edge.metres)
                if runs and runs[-1].is_like(run):
                    runs[-1].add(run)
                else:
                    runs.append(run)
        for run in runs:
            names.look_up(run)
        steps: List[Step] = []
        last: Optional[_Run] = None
        for run in _whole_roads(runs):
            if run.ferry:
                turn = "Take the ferry"
            elif last is None:
                turn = f"Start heading {_COMPASS[round(run.heading() / 45) % 8]} on"
            else:
                turn = _turn(last.heading(leaving=True), run.heading())
            steps.append(Step(turn, run.road, run.metres))
            last = run
        return steps


# --- The way as a line -----------------------------------------------------


def _line(ends: Tuple[_Spot, _Spot], path: List[_Edge]) -> List[Point]:
    spots = [ends[0], *(edge.to for edge in path if edge.to != _GOAL), ends[1]]
    return [_degrees(spot) for spot in _thinned(spots, _MAX_LINE)]


def _degrees(spot: _Spot) -> Point:
    """The position of a spot, past 180 degrees on a way over the date line."""
    x, y = spot[0] / _MAP_UNITS, spot[1] / _MAP_UNITS
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y)))), x * 360 - 180


def _thinned(spots: List[_Spot], most: int) -> List[_Spot]:
    """``spots`` without those a line can do without, and at most ``most``."""
    reach = _LINE_UNITS
    while True:
        thin = _straightened(spots, reach)
        if len(thin) <= most:
            return thin
        reach *= 2


def _straightened(spots: List[_Spot], reach: float) -> List[_Spot]:
    """The spots to join so that no other is further than ``reach`` from the line.

    From each spot kept, the directions that pass close enough to all that came
    after it are a wedge, which every further one makes narrower. The first one
    outside it, or on the way back, needs the spot before it kept.
    """
    if len(spots) < 3:
        return list(spots)
    kept = [spots[0]]
    last = spots[0]
    low, high, furthest, ahead = -math.pi, math.pi, 0.0, 0.0
    for spot in spots[1:]:
        away = math.dist(kept[-1], spot)
        turn = _angle(kept[-1], spot, ahead)
        if furthest and (away < furthest - reach or not low <= turn <= high):
            kept.append(last)
            low, high, furthest = -math.pi, math.pi, 0.0
            away = math.dist(last, spot)
        if away > reach:
            if not furthest:
                ahead = _angle(kept[-1], spot, 0.0)
            turn = _angle(kept[-1], spot, ahead)
            aside = math.asin(reach / away)
            low, high = max(low, turn - aside), min(high, turn + aside)
            furthest = max(furthest, away)
        last = spot
    return [*kept, last]


def _angle(a: _Spot, b: _Spot, ahead: float) -> float:
    """The direction from ``a`` to ``b``, counted from the one ``ahead``."""
    return math.remainder(math.atan2(b[1] - a[1], b[0] - a[0]) - ahead, math.tau)


# --- Where roads meet ------------------------------------------------------


def _lines_on(tile: _Tile, feature: _Feature) -> List[Tuple[_Spot, _Spot]]:
    """The straight pieces of a line that are on its own tile.

    A tile repeats a little of its neighbours past its edge. Cut exactly at the
    edge, a road runs on from one tile to the next.
    """
    extent = feature.extent
    scale = 2 ** (_MAX_ZOOM - tile.z) * _TILE_UNITS / extent
    left, top = (n * 2 ** (_MAX_ZOOM - tile.z) * _TILE_UNITS for n in (tile.x, tile.y))
    pieces: List[Tuple[_Spot, _Spot]] = []
    last: Optional[Tuple[int, int]] = None
    try:
        for starts, x, y in _path_vertices(feature.geometry):
            kept = None if starts or last is None else _clip(last, (x, y), extent)
            if kept:
                (ax, ay), (bx, by) = kept
                a = round(left + ax * scale), round(top + ay * scale)
                b = round(left + bx * scale), round(top + by * scale)
                if a != b:
                    pieces.append((a, b))
            last = (x, y)
    except TILE_ERRORS as e:
        logger.debug("unreadable road: %s", e)
    return pieces


def _clip(a: _Spot, b: _Spot, size: int) -> Optional[Tuple[_Spot, _Spot]]:
    """The part of a line inside a square, by Liang and Barsky's method."""
    (ax, ay), (bx, by) = a, b
    if 0 <= ax <= size and 0 <= ay <= size and 0 <= bx <= size and 0 <= by <= size:
        return a, b
    dx, dy = bx - ax, by - ay
    enters, leaves = 0.0, 1.0
    for step, room in ((-dx, ax), (dx, size - ax), (-dy, ay), (dy, size - ay)):
        if step == 0:
            if room < 0:
                return None
        elif step < 0:
            enters = max(enters, room / step)
        else:
            leaves = min(leaves, room / step)
    if enters > leaves:
        return None
    return (
        (round(ax + enters * dx), round(ay + enters * dy)),
        (round(ax + leaves * dx), round(ay + leaves * dy)),
    )


def _along(segment: _Segment, spot: _Spot) -> Tuple[float, float]:
    """How far along a segment a spot is, from 0 to 1, and how far off it."""
    (ax, ay), (bx, by) = segment.a, segment.b
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    along = ((spot[0] - ax) * dx + (spot[1] - ay) * dy) / length if length else 0.0
    along = min(1.0, max(0.0, along))
    return along, math.hypot(ax + along * dx - spot[0], ay + along * dy - spot[1])


def _length(a: _Spot, b: _Spot) -> float:
    return math.dist(a, b) * _unit_metres((a[1] + b[1]) / 2)


class _Checks:
    """Count comparisons, and stop when a tile was made to need too many."""

    def __init__(self) -> None:
        self._left = _MAX_CHECKS

    def spend(self, count: int) -> None:
        self._left -= count
        if self._left < 0:
            raise TooManyRoadsError


def _junctions(
    segments: List[_Segment],
) -> Tuple[Dict[int, List[_Spot]], List[_Segment]]:
    """Where roads meet without sharing a point.

    Returns the spots that cut a segment, by its number, and a short link for
    each two ends that lie next to each other.
    """
    uses = Counter(spot for segment in segments for spot in (segment.a, segment.b))
    loose = {
        spot: segment
        for segment in segments
        for spot in (segment.a, segment.b)
        if uses[spot] == 1
    }
    cuts: Dict[int, List[_Spot]] = defaultdict(list)
    joints: List[_Segment] = []
    checks = _Checks()
    # One grid for each size of tile, so that no segment spans many cells.
    for zoom in {segment.zoom for segment in segments}:
        scale = 2 ** (_MAX_ZOOM - zoom)
        cell = _GRID * scale
        reach = scale * (_JOIN_UNITS if scale == 1 else _COARSE_JOIN_UNITS)
        numbers = [n for n, segment in enumerate(segments) if segment.zoom == zoom]
        for number, joint in _met_at_ends(
            segments, numbers, loose, reach, cell, checks
        ):
            if joint.a == joint.b:
                cuts[number].append(joint.a)
            else:
                joints.append(joint)
        roads: Dict[_Spot, List[int]] = defaultdict(list)
        for number in numbers:
            for at in _cells(segments[number].a, segments[number].b, 0, cell):
                roads[at].append(number)
        for at, close in roads.items():
            for one, other, spot in _crossings(segments, close, checks):
                # The one cell that holds the crossing counts it.
                if (spot[0] // cell, spot[1] // cell) == at:
                    cuts[one].append(spot)
                    cuts[other].append(spot)
    return cuts, joints


def _met_at_ends(
    segments: List[_Segment],
    numbers: List[int],
    loose: Dict[_Spot, _Segment],
    reach: float,
    cell: int,
    checks: _Checks,
) -> Iterator[Tuple[int, _Segment]]:
    """Each segment, by its number, that the ``loose`` end of another meets."""
    ends: Dict[_Spot, List[_Spot]] = defaultdict(list)
    for spot in loose:
        ends[spot[0] // cell, spot[1] // cell].append(spot)
    for number in numbers:
        segment = segments[number]
        west, east = sorted((segment.a[0], segment.b[0]))
        north, south = sorted((segment.a[1], segment.b[1]))
        for at in _cells(segment.a, segment.b, reach, cell):
            nearby = ends.get(at, ())
            checks.spend(1 + len(nearby))
            for spot in nearby:
                # Most of a cell is nowhere near the segment.
                if (
                    west - reach <= spot[0] <= east + reach
                    and north - reach <= spot[1] <= south + reach
                ):
                    joint = _meet_at_end(segment, spot, loose[spot], reach)
                    if joint is not None:
                        yield number, joint


def _cells(a: _Spot, b: _Spot, reach: float, cell: int) -> Iterator[_Spot]:
    """The cells of a grid that the box around two spots touches."""
    low_x, high_x = (a[0], b[0]) if a[0] < b[0] else (b[0], a[0])
    low_y, high_y = (a[1], b[1]) if a[1] < b[1] else (b[1], a[1])
    for x in range(int(low_x - reach) // cell, int(high_x + reach) // cell + 1):
        for y in range(int(low_y - reach) // cell, int(high_y + reach) // cell + 1):
            yield x, y


def _meet_at_end(
    segment: _Segment, spot: _Spot, other: _Segment, reach: float
) -> Optional[_Segment]:
    """How the end of another road meets a segment, or ``None``.

    A link to one end of the segment, or one of no length where it is cut.
    """
    if spot in (segment.a, segment.b) or _along(segment, spot)[1] > reach:
        return None
    end = min((segment.a, segment.b), key=lambda e: math.dist(e, spot))
    if math.dist(end, spot) <= reach:
        return segment._replace(a=spot, b=end, one_way=0)
    if other.level != segment.level:
        return None
    return segment._replace(a=spot, b=spot)


def _crossings(
    segments: List[_Segment], numbers: List[int], checks: _Checks
) -> Iterator[Tuple[int, int, _Spot]]:
    """Each two of some segments that cross at one level, and where."""
    boxed = []
    for number in numbers:
        (ax, ay), (bx, by) = segments[number].a, segments[number].b
        west, east = (ax, bx) if ax < bx else (bx, ax)
        north, south = (ay, by) if ay < by else (by, ay)
        boxed.append((west, east, north, south, number))
    boxed.sort()
    for at, (_west, east, north, south, number) in enumerate(boxed):
        one = segments[number]
        # Those further on start east of where this one ends.
        until = bisect_right(boxed, (east, math.inf), at + 1)
        checks.spend(until - at)
        for _low, _east, top, bottom, second in boxed[at + 1 : until]:
            if top > south or bottom < north:
                continue
            other = segments[second]
            if _FERRY in (one.kind, other.kind):
                # Ships pass each other there, and go under the bridge.
                continue
            if one.level != other.level or not {one.a, one.b}.isdisjoint(
                (other.a, other.b)
            ):
                continue
            spot = _crossing(one, other)
            if spot:
                checks.spend(_CROSSING_CHECKS)
                yield number, second, spot


def _crossing(one: _Segment, other: _Segment) -> Optional[_Spot]:
    (ax, ay), (cx, cy) = one.a, other.a
    dx, dy = one.b[0] - ax, one.b[1] - ay
    ex, ey = other.b[0] - cx, other.b[1] - cy
    turn = dx * ey - dy * ex
    if turn == 0:
        return None
    along = ((cx - ax) * ey - (cy - ay) * ex) / turn
    beside = ((cx - ax) * dy - (cy - ay) * dx) / turn
    if not (0 <= along <= 1 and 0 <= beside <= 1):
        return None
    return round(ax + along * dx), round(ay + along * dy)


# --- Leaving the first road and reaching the last --------------------------


def _ways_off(start: _Snap, end: _Snap) -> Iterator[_Edge]:
    """From a spot on a road to the ends of it, or straight to the goal."""
    piece = start.segment
    if piece is end.segment:
        ahead = end.along - start.along
        if ahead == 0 or (ahead > 0) == (piece.one_way >= 0) or piece.one_way == 0:
            yield _part_of(piece, _START, _GOAL, abs(ahead))
    if piece.one_way >= 0:
        yield _part_of(piece, _START, piece.b, 1 - start.along)
    if piece.one_way <= 0:
        yield _part_of(piece, _START, piece.a, start.along)


def _ways_onto(end: _Snap) -> Iterator[Tuple[_Spot, _Edge]]:
    """From the ends of a road to a spot on it, by the end it is reached from."""
    piece = end.segment
    if piece.one_way >= 0:
        yield piece.a, _part_of(piece, piece.a, _GOAL, end.along)
    if piece.one_way <= 0:
        yield piece.b, _part_of(piece, piece.b, _GOAL, 1 - end.along)


def _part_of(piece: _Segment, origin: _Spot, to: _Spot, share: float) -> _Edge:
    length = _length(piece.a, piece.b) * share
    return _Edge(origin, to, length, length / (piece.kmh / 3.6), piece)


def _walk_back(came: Dict[_Spot, _Edge]) -> List[_Edge]:
    path = [came[_GOAL]]
    while path[-1].origin != _START:
        path.append(came[path[-1].origin])
    return path[::-1]


# --- Putting it into words -------------------------------------------------

_COMPASS = (
    "north",
    "northeast",
    "east",
    "southeast",
    "south",
    "southwest",
    "west",
    "northwest",
)


class _Run:
    """A stretch of the way on one road."""

    def __init__(
        self,
        segment: _Segment,
        name: str,
        number: str,
        spots: List[_Spot],
        length: float,
    ) -> None:
        self.segment = segment
        self.kind, self.ferry = segment.kind, segment.kind == _FERRY
        self.coarse = segment.zoom < _MAX_ZOOM
        self.spots, self.metres = spots, length
        self.label(name, number)

    def label(self, name: str, number: str) -> None:
        # Road numbers in the order the map has them: "A1;A2".
        self.numbers = [n.strip() for n in number.split(";") if n.strip()]
        self.names = Counter({name: self.metres} if name else {})

    @property
    def is_scrap(self) -> bool:
        """Whether it is so short that it is part of a junction."""
        named = self.names or self.numbers
        shortest = _NAMED_JUNCTION_M if named else _JUNCTION_M
        return self.metres < shortest * (_COARSE_TIMES if self.coarse else 1)

    def is_like(self, other: "_Run") -> bool:
        """Whether two stretches are drawn alike."""
        return (self.kind, self.coarse, self.numbers, self.names.keys()) == (
            other.kind,
            other.coarse,
            other.numbers,
            other.names.keys(),
        )

    def goes_on_as(self, other: "_Run") -> bool:
        """Whether the next stretch is the same road under another label."""
        if self.ferry or other.ferry:
            mine, others = set(self.names), set(other.names)
            same = not (mine and others) or not mine.isdisjoint(others)
            # Two lines share the first stretch out of a port under either name.
            short = min(self.metres, other.metres) < _SAME_SHIP_M
            return self.ferry and other.ferry and (same or short)
        if not other.names and not other.numbers:
            # Coarse tiles leave many names out.
            return self.kind == other.kind and (
                other.coarse or not (self.names or self.numbers)
            )
        if not set(self.numbers).isdisjoint(other.numbers):
            return True
        # "Saint Paul Street / Triq San Pawl" and "Triq San Pawl" are one.
        mine = {part for name in self.names for part in name.split(" / ")}
        return any(not mine.isdisjoint(name.split(" / ")) for name in other.names)

    def add(self, other: "_Run", *, same_road: bool = True) -> None:
        """Make the next stretch part of this one."""
        self.spots += other.spots[1:]
        self.metres += other.metres
        self.coarse = other.coarse
        if same_road:
            self.names.update(other.names)
            shared = [n for n in self.numbers if n in other.numbers]
            self.numbers = shared or self.numbers or other.numbers

    def heading(self, *, leaving: bool = False) -> float:
        """Its direction in degrees at its start, or at its end."""
        spots = self.spots[::-1] if leaving else self.spots
        look = _TURN_LOOK_M * (_COARSE_TIMES if self.coarse else 1)
        look /= _unit_metres(spots[0][1])
        # The first few metres of a road can point anywhere.
        far = next((s for s in spots if math.dist(s, spots[0]) >= look), spots[-1])
        a, b = (far, spots[0]) if leaving else (spots[0], far)
        return math.degrees(math.atan2(b[0] - a[0], a[1] - b[1])) % 360

    @property
    def road(self) -> str:
        """What to call it: a name it has most of the way, or its number."""
        number = "/".join(self.numbers)
        if self.names:
            # One name in two languages says more than in one.
            parts = Counter[str]()
            for name, length in self.names.items():
                parts[name.rpartition(" / ")[2]] += length
            local, length = parts.most_common(1)[0]
            if length * 2 >= self.metres or not number:
                name = max(
                    (n for n in self.names if n.rpartition(" / ")[2] == local), key=len
                )
                return f"{name} ({number})" if number and number != name else name
        if number:
            return f"road {number}" if number[0].isdigit() else number
        return "" if self.ferry else f"unnamed {_ROADS.get(self.kind, self.kind)}"


def _whole_roads(runs: List[_Run]) -> List[_Run]:
    """``runs`` without junctions, and with each road in one piece."""
    kept: List[_Run] = []
    for run in runs:
        if kept and run.is_scrap and not run.ferry:
            kept[-1].add(run, same_road=False)
        elif kept and kept[-1].goes_on_as(run):
            kept[-1].add(run)
        elif len(kept) == 1 and kept[0].is_scrap and not kept[0].ferry:
            run.metres += kept[0].metres
            kept = [run]
        else:
            kept.append(run)
    return kept


def _turn(before: float, after: float) -> str:
    """What to do where one heading becomes another."""
    angle = (after - before + 180) % 360 - 180
    side = "right" if angle > 0 else "left"
    if abs(angle) < 30:
        return "Continue onto"
    if abs(angle) < 60:
        return f"Bear {side} onto"
    return f"Turn {side} onto" if abs(angle) < 135 else f"Turn sharp {side} onto"


class _NameLine(NamedTuple):
    """A piece of the line a name is drawn along."""

    a: _Spot
    b: _Spot
    kind: str
    name: str
    number: str


class _Names:
    """What the roads on the tiles along the way are called."""

    def __init__(self, read: ReadTile) -> None:
        self._read = read
        self._tiles: Dict[_Tile, Dict[_Spot, List[_NameLine]]] = {}
        self._checks = _Checks()

    def along(self, segment: _Segment, a: _Spot, b: _Spot) -> Tuple[str, str]:
        """The name and number drawn along the road from ``a`` to ``b``."""
        found = self._nearest(segment, a, b, segment.zoom)
        return (found.name, found.number) if found else ("", "")

    def look_up(self, run: "_Run") -> None:
        """Name a long stretch whose name a coarse tile leaves out."""
        if run.coarse and not (run.names or run.numbers) and run.metres > _LOOK_UP_M:
            pieces = zip(run.spots, run.spots[1:])
            a, b = max(pieces, key=lambda piece: math.dist(*piece))
            found = self._nearest(run.segment, a, b, _MAX_ZOOM, run.kind)
            if found:
                run.label(found.name, found.number)

    def _nearest(
        self, segment: _Segment, a: _Spot, b: _Spot, zoom: int, kind: str = ""
    ) -> Optional[_NameLine]:
        scale = 2 ** (_MAX_ZOOM - zoom)
        middle = (a[0] + b[0]) // 2, (a[1] + b[1]) // 2
        size, cell = scale * _TILE_UNITS, scale * _GRID
        tile = _Tile(zoom, middle[0] // size, middle[1] // size)
        if tile not in self._tiles:
            self._tiles[tile] = self._named_on(tile, cell)
        # As far off as the road itself may be drawn.
        reach = _NAME_UNITS * 2 ** (_MAX_ZOOM - segment.zoom)
        found: Optional[_NameLine] = None
        for at in _cells(middle, middle, reach, cell):
            lines = self._tiles[tile].get(at, ())
            self._checks.spend(len(lines))
            for line in lines:
                _on, gap = _along(segment._replace(a=line.a, b=line.b), middle)
                if gap < reach and kind in ("", line.kind) and _is_beside(a, b, line):
                    reach, found = gap, line
        return found

    def _named_on(self, tile: _Tile, cell: int) -> Dict[_Spot, List[_NameLine]]:
        grid: Dict[_Spot, List[_NameLine]] = defaultdict(list)
        content = self._read(tile.path) or b""
        for feature in features_of(content, frozenset({_STREET_LAYER})):
            tags = feature.tags
            number = _one_line(tags.get("ref") or "")
            name = _label({**tags, "ref": ""})
            if feature.kind == _LINE and (name or number):
                for a, b in _lines_on(tile, feature):
                    line = _NameLine(a, b, str(tags.get("class")), name, number)
                    for at in _cells(a, b, 0, cell):
                        self._checks.spend(1)
                        grid[at].append(line)
        return dict(grid)


def _is_beside(a: _Spot, b: _Spot, line: _NameLine) -> bool:
    """Whether two lines run the same way, give or take 30 degrees."""
    ax, ay = b[0] - a[0], b[1] - a[1]
    bx, by = line.b[0] - line.a[0], line.b[1] - line.a[1]
    return abs(ax * by - ay * bx) <= 0.5 * math.hypot(ax, ay) * math.hypot(bx, by)


def render_route(
    question: MapQuestion,
    start: NamedPlace,
    end: NamedPlace,
    find: Callable[[Point, Point, str], Optional[Route]],
    *,
    limit: int,
    offset: int,
    max_chars: Optional[int] = None,
    drawing: Optional[Drawing] = None,
) -> str:
    """The answer to a question about the way from one place to another.

    ``max_chars`` shortens the list of steps, never below one, so that the
    offset it gives for the next page names the first step it left out.
    """
    here, there, mode = question.what, question.place, question.mode
    how = MODE_WORDS[mode]
    apart = metres_between(start, end)
    limit_km = LIMITS_KM[mode]
    if apart > limit_km * 1_000:
        text = (
            f"{here} and {there} are {_distance(apart)} apart in a straight line. "
            f"That is more than {limit_km:,} km, the furthest this can work out a "
            f"way {how}."
        )
        if mode != CAR and apart <= LIMITS_KM[CAR] * 1_000:
            text += f" Ask for `directions from {here} to {there} by car` instead."
        return text
    try:
        route = find(start.point, end.point, mode)
    except TooManyRoadsError:
        return (
            f"There are too many roads around {here} and {there} to work out the way "
            f"{how}. They are {_distance(apart)} apart in a straight line. Ask for a "
            "part of the way, to a place in between."
        )
    if drawing is not None and route is not None:
        drawing.line = route.line
    if route is None:
        return (
            f"No way {how} from {here} to {there} was found on this map. They are "
            f"{_distance(apart)} apart in a straight line."
        )
    text = _render_steps(question, start, end, route, limit, offset)
    while max_chars is not None and len(text) > max_chars and limit > 1:
        limit -= 1
        text = _render_steps(question, start, end, route, limit, offset)
    return text


def _render_steps(
    question: MapQuestion,
    start: NamedPlace,
    end: NamedPlace,
    route: Route,
    limit: int,
    offset: int,
) -> str:
    here, there = question.what, question.place
    rows: List[str] = []
    for step in route.steps:
        road = step.road
        if road.startswith("unnamed "):
            road = f"an {road}"
        rows.append(
            f"{' '.join(filter(None, (step.turn, road)))}, {_distance(step.metres)}"
        )
    rows.append(f"Arrive at {there}")
    page = [
        f"{number}. {row}"
        for number, row in enumerate(rows[offset : offset + limit], offset + 1)
    ]
    left = len(rows) - offset - len(page)
    if left > 0:
        steps = "step" if left == 1 else "steps"
        page.append(
            f"\nThese are not all: pass `offset={offset + len(page)}` for the other "
            f"{left} {steps}."
        )
    lines = [
        f"# {here} to {there} {MODE_WORDS[question.mode]}",
        "",
        f"{_distance(route.metres)}, about {_duration(route.seconds)}.",
        f"From {_described(start, route.start_gap_m)}.",
        f"To {_described(end, route.end_gap_m)}.",
        "",
        *(page or ["There are no more steps."]),
        "",
        (
            "Worked out from the roads drawn on the map. It holds no turn restrictions, "
            "traffic or closures, so follow the signs."
        ),
    ]
    return "\n".join(lines)


def _described(place: NamedPlace, gap_m: float) -> str:
    text = f"{place.lat:.5f}, {place.lon:.5f}"
    if place.label:
        text = f"{place.described}: {text}"
    if gap_m >= 100:
        text += f", {_distance(gap_m)} from the road"
    return text


def _duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"
