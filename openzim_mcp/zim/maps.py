"""Map questions for ``ZimOperations``.

This mixin connects ``map_questions`` to an open archive: it recognises a map,
finds the place a question starts from, and hands over the tiles around it.

``zim_archive`` and ``SuggestionSearcher`` are accessed through
``openzim_mcp.zim_operations`` so test patches against the shim's symbols work
here as they do in the other mixins.
"""

import json
import logging
import math
import zlib
from functools import partial
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Tuple,
    Union,
)

from libzim.reader import Archive  # type: ignore[import-untyped]

import openzim_mcp.zim_operations as _zim_ops_mod
from openzim_mcp.bundle import open_archive_token
from openzim_mcp.exceptions import OpenZimMcpError, OpenZimMcpValidationError
from openzim_mcp.map_entries import (
    _MAX_ZOOM,
    ROADS,
    _Tile,
    _tiles_above,
    place_positions,
    render_map_entry,
    tile_path,
    tile_pointer,
    unpacked,
)
from openzim_mcp.map_questions import (
    _STREET_LAYER,
    HERE,
    SIGHTS,
    TOWN_CLASSES,
    LookFurther,
    MapQuestion,
    NamedPlace,
    Nearby,
    _wanted,
    _Wanted,
    distinct_places,
    fold_name,
    how_far,
    is_kind,
    metres_between,
    nearest_features,
    parse_coordinates,
    parse_map_question,
    places_named,
    render_far,
    render_nearby,
)
from openzim_mcp.map_routes import FoundRoutes, render_route
from openzim_mcp.map_view import Drawing, place_in, without_the_map
from openzim_mcp.mapindex.reader import IndexedFeature, MapIndex
from openzim_mcp.mapindex.registry import IndexState, MapIndexes

logger = logging.getLogger(__name__)

# maps2zim and StreetZim each describe their map in a file of their own.
_CONFIG_PATHS = ("content/config.json", "map-config.json")
_MAX_CONFIG_BYTES = 4_000_000
_FRONT_PAGE = "index.html"
# Town labels are on tiles from zoom 10. A map too wide to read whole at that
# zoom is read further out, where only its larger places are labelled.
_LABEL_ZOOM = 10
_MAX_LABEL_TILES = 2_048
# About two seconds of reading.
_MAX_LABEL_BYTES = 12_000_000
# The same tiles without their compression, which can hide a thousand times more.
_MAX_UNPACKED_LABELS = 60_000_000
_MAX_PLACES = 10
_MAX_SIMILAR = 3
_WHICHEVER = frozenset({"a", "an", "closest", "nearest", "the"})
_NAMED_AFTER_OTHERS = ROADS | {"bus stop"}
_LINKS_A_NAME = frozenset(
    "at by da de del di du from in near of on ta tal to van von".split()
)
# A page for a name lists the places that share it; published ones, two.
_MAX_ON_PAGE = 100
# How far from a town's label its streets may be, and the longest name to look
# for a town at the end of.
_IN_TOWN_M = 15_000
_MAX_PLACE_WORDS = 8
_MAX_AREAS = 3
_MAX_NAME_SHOWN = 60
_MAX_FROM_LABEL_M = 12_000
# Places in a list, or steps on the way.
_DEFAULT_ROWS = {"in": 20, "near": 20, "route": 50}
_MAX_ROWS = 100
_MOST_DRAWN = 10
_MOST_DRAWN_BYTES = 4_000_000


class _Bounds(NamedTuple):
    """The area a map covers. ``east`` is past 180 across the date line."""

    west: float
    south: float
    east: float
    north: float

    @property
    def middle(self) -> Tuple[float, float]:
        lon = (self.west + self.east) / 2
        return (self.south + self.north) / 2, (lon + 180) % 360 - 180

    def cover(self, lat: float, lon: float) -> bool:
        """Whether a point is on the map."""
        inside = any(self.west <= at <= self.east for at in (lon, lon + 360))
        return inside and self.south <= lat <= self.north


_WHOLE_WORLD = _Bounds(-180.0, -85.0, 180.0, 85.0)


def _map_bounds(archive: Archive) -> Optional[_Bounds]:
    """The area an archive's map covers, or ``None`` when it is not a map."""
    for path in _CONFIG_PATHS:
        if not archive.has_entry_by_path(path):
            continue
        try:
            item = archive.get_entry_by_path(path).get_item()
            if item.size > _MAX_CONFIG_BYTES:
                continue
            config = json.loads(bytes(item.content))
            box = config.get("boundingBox") or config.get("bounds")
            numbers = [
                float(number)
                for part in box
                for number in (part if isinstance(part, list) else [part])
            ]
            west, south, east, north = numbers
        except (
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
            OverflowError,
        ) as e:
            logger.debug("unreadable map description %s: %s", path, e)
            continue
        if not (-90 <= south < north <= 90 and abs(west) <= 180 and abs(east) <= 180):
            continue
        return _Bounds(west, south, east if east > west else east + 360, north)
    if archive.has_entry_by_path(_Tile(0, 0, 0).path):
        return _WHOLE_WORLD
    return None


def is_map(archive: Archive) -> bool:
    """Whether an archive is an OpenStreetMap map."""
    return _map_bounds(archive) is not None


def _reader(archive: Archive) -> Callable[[str], Optional[bytes]]:
    def read(path: str) -> Optional[bytes]:
        if not archive.has_entry_by_path(path):
            return None
        return bytes(archive.get_entry_by_path(path).get_item().content)

    return read


def _label_tiles(archive: Archive, bounds: _Bounds) -> List[Tuple[_Tile, bytes]]:
    """The tiles that label the towns of a whole map."""
    for z in range(_LABEL_ZOOM, -1, -1):
        n = 2**z
        columns = range(
            int((bounds.west + 180) / 360 * n), int((bounds.east + 180) / 360 * n) + 1
        )
        rows = range(_row(bounds.north, n), _row(bounds.south, n) + 1)
        if len(columns) * len(rows) > _MAX_LABEL_TILES:
            continue
        tiles = _read_tiles(
            archive, [_Tile(z, x % n, y) for x in columns for y in rows]
        )
        if tiles and _is_little(tiles):
            return tiles
    return []


def _is_little(tiles: List[Tuple[_Tile, bytes]]) -> bool:
    """Whether some tiles can all be read while somebody waits."""
    if sum(len(content) for _tile, content in tiles) > _MAX_LABEL_BYTES:
        return False
    size = 0
    for _spot, content in tiles:
        try:
            size += len(unpacked(content))
        except (ValueError, zlib.error):
            # Reading it will say so again, and go no further.
            continue
        if size > _MAX_UNPACKED_LABELS:
            return False
    return True


def _read_tiles(archive: Archive, tiles: List[_Tile]) -> List[Tuple[_Tile, bytes]]:
    read = _reader(archive)
    return [
        (tile, content)
        for tile in dict.fromkeys(tiles)
        if (content := read(tile.path)) is not None
    ]


def _on_its_label(archive: Archive, place: NamedPlace, name: str) -> NamedPlace:
    """``place`` moved to where the map labels the town of that name.

    A Kiwix page gives the middle of an administrative area, which for Suva is
    10 km from the town. A StreetZim page is already on the label, and says what
    kind of place it is, so it is left alone.
    """
    if place.kind:
        return place
    middle = next(_tiles_above(place.lat, place.lon, _LABEL_ZOOM))
    around = [
        _Tile(middle.z, (middle.x + dx) % 2**middle.z, middle.y + dy)
        for dx in (-1, 0, 1)
        for dy in (-1, 0, 1)
    ]
    labels = places_named(name, _read_tiles(archive, around), TOWN_CLASSES)
    if not labels:
        return place
    label = min(labels, key=lambda label: metres_between(place, label))
    if metres_between(place, label) > _MAX_FROM_LABEL_M:
        # A village may have the name of a town in the next valley.
        return place
    if metres_between(place, label) < 1_000:
        # The same spot, and the page has it to more decimals.
        return label._replace(lat=place.lat, lon=place.lon)
    return label


def _row(lat: float, n: int) -> int:
    mercator = math.asinh(math.tan(math.radians(max(-85.0, min(85.0, lat)))))
    return min(n - 1, max(0, int((1 - mercator / math.pi) / 2 * n)))


def _place_pages(archive: Archive, name: str) -> List[NamedPlace]:
    """The places whose own page is titled ``name``."""
    wanted = fold_name(name)
    paths = [f"search/{name}", f"search/{name} (disambiguation)"]
    if archive.has_title_index:
        searcher = _zim_ops_mod.SuggestionSearcher(archive)
        paths += searcher.suggest(name).getResults(0, _MAX_PLACES * 2)
    found: List[NamedPlace] = []
    for path in dict.fromkeys(paths):
        if not path.startswith("search/") or not archive.has_entry_by_path(path):
            continue
        entry = archive.get_entry_by_path(path)
        # StreetZim titles a page "English name (middle dot) local name".
        titles = entry.title.replace(" (disambiguation)", "").split(f" {chr(0xB7)} ")
        if wanted not in (fold_name(title) for title in titles):
            continue
        found += [
            NamedPlace(place.label, place.kind, float(place.lat), float(place.lon))
            for place in place_positions(bytes(entry.get_item().content))
        ]
    places = [_on_its_label(archive, place, name) for place in found[:_MAX_ON_PAGE]]
    places.sort(key=lambda place: place.kind not in TOWN_CLASSES)
    return distinct_places(places)


class _Lookup:
    """The index of a map for the length of one question, fetched when needed.

    The first use may wait seconds for it, so what a page or a tile can answer
    is asked of them first.
    """

    def __init__(
        self, indexes: MapIndexes, archive: Archive, path: Path, *, start: bool = True
    ) -> None:
        self._get = partial(indexes.get, archive, path)
        self._start = start
        self._name = path.name
        self._state: Optional[IndexState] = None
        # What only has a word of the name asked for in its own.
        self.similar: List[NamedPlace] = []
        # The "Morocco" of "Rabat, Morocco", when only a Rabat is on the map.
        self.not_here = ""

    def if_ready(self) -> Optional[MapIndex]:
        """The index if there is one already."""
        if self._state is None:
            state = self._get(start=False)
            if state.map_index is None:
                return None
            self._state = state
        return self._state.map_index

    def wait(self) -> Optional[MapIndex]:
        """The index, made now if the map is small enough."""
        if self._state is None:
            self._state = self._get(start=self._start)
        return self._state.map_index

    @property
    def doubt(self) -> str:
        """What to add when a place was found, but not the area it is in."""
        if not self.not_here:
            return ""
        return (
            f'\n\nNothing on this map is called "{self.not_here}", so this may be '
            "another place of the same name."
        )

    @property
    def note(self) -> str:
        """What to add to an answer that went without the index it needed."""
        status = self._state.status if self._state else "ready"
        limits = (
            "only its towns and landmarks can be found by name, and only the 6 km "
            "around a place is searched"
        )
        if status == "building":
            return (
                f"\n\nThis map is still being indexed. Until it is, {limits}. Ask "
                "again in a few seconds for the rest."
            )
        if status == "too_large":
            return (
                f"\n\nThis map is too large to index while answering, so {limits}. "
                f"`openzim-mcp build map-index {self._name}`, run once where the "
                "server is, lifts both limits."
            )
        if status == "failed":
            return (
                f"\n\nThis map could not be indexed, so {limits}. The log of the "
                "server says why, and it tries again in a minute."
            )
        return ""

    @property
    def search_note(self) -> str:
        """The same for a search by name, which looks at no tile."""
        status = self._state.status if self._state else "ready"
        if status == "ready":
            return ""
        note = "Only the pages of its towns were searched by name. "
        if status == "building":
            return note + "This map is still being indexed: ask again in a few seconds."
        if status == "failed":
            return note + "This map could not be indexed: the server's log says why."
        if status == "too_large":
            return note + (
                "This map is too large to index while answering. `openzim-mcp build "
                f"map-index {self._name}`, run once where the server is, makes all of "
                "it searchable."
            )
        if not self._start:
            note += "Search this archive alone to look through everything on the map."
        return note.strip()


class _Finder:
    """Finds what has a name on one map. Reads the labels of its towns once."""

    def __init__(self, archive: Archive, bounds: _Bounds, lookup: _Lookup) -> None:
        self._archive = archive
        self._bounds = bounds
        self._lookup = lookup
        self._labels: Optional[List[Tuple[_Tile, bytes]]] = None

    def area(self, name: str) -> Optional[NamedPlace]:
        """The town, island or country that a place was said to be in.

        The first that is known of "Sliema, Malta, Europe". What follows says
        which one it is: "Rabat, Gozo" is not the Rabat of the main island.
        """
        found: Optional[NamedPlace] = None
        parts = [part for part in name.split(",") if fold_name(part)]
        for part in reversed(parts[:_MAX_AREAS]):
            places = self.called(part, found)
            if places:
                found = (_in_area(places, found) if found else places)[0]
        return found

    def called(self, name: str, area: Optional[NamedPlace]) -> List[NamedPlace]:
        """What has exactly that name, or has it without its "the".

        "The marina" is one, and not the jeweller's that is called Marina.
        """
        forms = _forms(name)
        if is_kind(forms[-1]):
            forms = forms[:1]
        found = (self._called(form, area) for form in forms)
        return next(filter(None, found), [])

    def _called(self, name: str, area: Optional[NamedPlace]) -> List[NamedPlace]:
        """A page or a label is found without waiting for the index."""
        places = _place_pages(self._archive, name)
        if not places and not self._lookup.if_ready():
            if self._labels is None:
                self._labels = _label_tiles(self._archive, self._bounds)
            places = places_named(name, self._labels)
        wanted = fold_name(name)
        if area is None:
            # Victoria is also called Rabat, and there is a town called just that.
            places.sort(key=lambda place: wanted not in _folded_labels(place))
            settled = bool(places) and wanted in _folded_labels(places[0])
        else:
            # A country is named by its middle, so what is in it may be far off.
            settled = bool(places) and (
                area.kind not in TOWN_CLASSES or bool(_close_to(area, places))
            )
        if settled:
            return places
        near = area.point if area else None
        others = _in_index(self._lookup, name, whole=True, near=near)
        if area:
            # A village at the far end of the island, and a statue in the middle
            # that has its name in another language.
            called_so = [
                place
                for place in others
                if place.kind in TOWN_CLASSES or wanted in _folded_labels(place)
            ]
            others = called_so or others
        return others or places


def _forms(name: str) -> List[str]:
    """ "The Citadel", and "Citadel"."""
    name = name.strip()
    return [name, name[4:]] if name.lower().startswith("the ") else [name]


def _folded_labels(place: Union[NamedPlace, IndexedFeature]) -> List[str]:
    return [fold_name(label) for label in place.label.split(" / ")]


def _close_to(area: NamedPlace, places: List[NamedPlace]) -> List[NamedPlace]:
    """Those of ``places`` that are in a town or on a small island."""
    ordered = sorted(places, key=lambda place: metres_between(place, area))
    return [place for place in ordered if metres_between(place, area) <= _IN_TOWN_M]


def _in_area(places: List[NamedPlace], area: NamedPlace) -> List[NamedPlace]:
    """``places`` from the nearest to the ``area`` they were said to be in.

    Those far from it are left out, unless they all are, or it is a country. A
    town goes first then: "Lusaka, Zambia" is not the inn of that name in the
    middle of the country. An island may be as large, so its towns count too.
    """
    close = _close_to(area, places) if area.kind in TOWN_CLASSES else []
    if close and area.kind != "island":
        return close
    if any(place.kind in TOWN_CLASSES for place in close):
        places = close
    elif close and not any(place.kind in TOWN_CLASSES for place in places):
        places = close
    return sorted(
        places,
        key=lambda place: (
            place.kind not in TOWN_CLASSES,
            metres_between(place, area),
        ),
    )


def _find_places(
    archive: Archive,
    bounds: _Bounds,
    name: str,
    lookup: _Lookup,
    *,
    loosely: bool = False,
    around: Optional[Tuple[float, float]] = None,
) -> List[NamedPlace]:
    """Where a question starts from: coordinates, a page, a label, or the index.

    One word that is only part of a longer name does not count, unless ``loosely``:
    "Lawrence of Rome" is not Rome. Of a kind of place, "the airport", it is the
    one nearest to ``around``, or to the middle of the map.
    """
    point = parse_coordinates(name)
    if point:
        return [NamedPlace("", "", *point)]
    finder = _Finder(archive, bounds, lookup)
    # "Sliema, Malta" and "High Street in Sliema" say which one is meant.
    parts = [
        tuple(name.split(mark, 1)) for mark in (",", " in ") if mark in name.strip(", ")
    ]
    for candidate, area_name in [(name, ""), *parts]:
        if not fold_name(candidate):
            continue
        area = finder.area(area_name)
        places = finder.called(candidate, area)
        if not places:
            places = _nearest_of_a_kind(lookup, candidate, around or bounds.middle)
            places = places if loosely else places[:1]
        # "Valletta, Malta" is a town, not the "Law Courts of Valletta, Malta".
        # Nor is "the World in Eighty Days" a bar called "Top of the World".
        if not places and (area or not parts or (loosely and area_name)):
            in_part = partial(_named_in_part, lookup, town=area, loosely=loosely)
            # "The cathedral" is the "Cathedral of the Assumption" at best.
            places = next(filter(None, map(in_part, _forms(candidate))), [])
            if area and area.kind in TOWN_CLASSES:
                places = _close_to(area, places)
        elif area:
            places = _closer_by(lookup, name, candidate, area, places) or places
        if places:
            if area_name and not area:
                lookup.not_here = _name_of_an_area(area_name)
            return _in_area(places, area) if area else places
    # "High Street Sliema", with nothing to show where the town begins.
    words = name.split()
    if 1 < len(words) <= _MAX_PLACE_WORDS and lookup.wait():
        for at in range(len(words) - 1, 0, -1):
            towns = [
                place
                for place in _in_index(lookup, " ".join(words[at:]), whole=True)
                if place.kind in TOWN_CLASSES
            ]
            if not towns:
                continue
            street = " ".join(words[:at])
            places = _in_index(lookup, street, near=towns[0].point)
            if places:
                return _in_area(places, towns[0])
    return []


def _closer_by(
    lookup: _Lookup, full: str, name: str, area: NamedPlace, places: List[NamedPlace]
) -> List[NamedPlace]:
    """What else ``name`` can be in ``area``, when ``places`` are all far from it.

    "Santa Lucia, Gozo" is all of the name of a hamlet there, and "St Lawrence,
    Birgu" is a church, not the village of that name.
    """
    if area.kind not in TOWN_CLASSES or _close_to(area, places):
        return []
    towns = [
        place
        for place in _in_index(lookup, full, near=area.point)
        if place.kind in TOWN_CLASSES
    ]
    found = _close_to(area, towns)
    if not found and area.kind != "island" and " " in fold_name(name):
        named = _in_index(lookup, name, near=area.point, parts_too=True)
        found = _close_to(area, named)
    return found


def _name_of_an_area(text: str) -> str:
    """The first name in "Morocco, Africa"."""
    parts = (part.strip() for part in text.split(","))
    named = (part for part in parts if any(ch.isalpha() for ch in part))
    return next(named, "")[:_MAX_NAME_SHOWN]


def _without_article(name: str) -> str:
    """ "Airport" for "the nearest airport"."""
    words = name.lower().split()
    while words and words[0] in _WHICHEVER:
        words.pop(0)
    return " ".join(words)


def _nearest_of_a_kind(
    lookup: _Lookup, name: str, around: Tuple[float, float]
) -> List[NamedPlace]:
    """For "the airport" or "the nearest hospital"."""
    kind = _without_article(name)
    map_index = lookup.wait() if is_kind(kind) else None
    if map_index is None:
        return []
    found = map_index.nearest(*around, _wanted(kind), limit=_MAX_PLACES)
    return [_as_place(map_index, item) for item in found]


def _as_place(map_index: MapIndex, found: IndexedFeature) -> NamedPlace:
    label = found.label or f"Unnamed {found.kind}"
    near = ""
    if found.layer != "place":
        near = map_index.town_near(found.lat, found.lon)
    return NamedPlace(label, found.kind, found.lat, found.lon, near)


def _is_the_name_in(word: str, label: List[str]) -> bool:
    """Whether ``word`` is what others would call something of a longer name."""
    if word not in label:
        return False
    before = [other for other in label[: label.index(word)] if other != "the"]
    return not before or before[-1] not in _LINKS_A_NAME


def _named_in_part(
    lookup: _Lookup, name: str, town: Optional[NamedPlace], *, loosely: bool
) -> List[NamedPlace]:
    """What has the words of ``name`` in a longer one."""
    places = _in_index(lookup, name, near=town.point if town else None)
    wanted = fold_name(name).removeprefix("the ")
    if loosely or " " in wanted:
        return places
    # "Hypogeum" is a museum with a longer name. Rome is no street or bus stop,
    # and "Lawrence of Rome" is a saint.
    meant = [
        place
        for place in places
        if place.kind in TOWN_CLASSES
        or place.kind not in _NAMED_AFTER_OTHERS
        and any(
            _is_the_name_in(wanted, label.split()) for label in _folded_labels(place)
        )
    ]
    if not meant:
        lookup.similar = places[:_MAX_SIMILAR]
    # "Spinola Bay" goes by that more often than "Ferry Terminal Spinola" does.
    return sorted(
        meant,
        key=lambda place: not any(
            label.startswith(wanted) for label in _folded_labels(place)
        ),
    )


def _is_surely(name: str, places: List[NamedPlace]) -> bool:
    """Whether ``places`` are what somebody who says ``name`` has in mind.

    A map has a butcher called London and a street called after Rome. Its towns,
    a kind of place ("the airport") and a whole name of several words are meant.
    """
    said = fold_name(name)
    wanted = said.removeprefix("the ")
    # "The aquarium" is one, whatever it is called in full.
    if is_kind(wanted) or (said != wanted and wanted in places[0].kind.split()):
        return True
    called = [place for place in places if wanted in _folded_labels(place)]
    return any(" " in wanted or place.kind in TOWN_CLASSES for place in called)


def _in_index(
    lookup: _Lookup,
    name: str,
    *,
    whole: bool = False,
    parts_too: bool = False,
    near: Optional[Tuple[float, float]] = None,
) -> List[NamedPlace]:
    """What the index has by that name; with ``whole``, by exactly that name.

    In any language: Gozo has a town that is Victoria, and Rabat to those there.
    What has the name on its label goes before that, and otherwise the nearest to
    a point, if there is one.
    """
    map_index = lookup.wait()
    if map_index is None:
        return []
    kept: List[NamedPlace] = []
    has_it = map_index.named(name, near=near, whole=whole, parts_too=parts_too)
    has_it.sort(
        key=lambda found: (
            fold_name(name) not in _folded_labels(found),
            # The Citadel is worth a visit, the insurance of that name is not.
            near is None and found.layer != "place" and found.kind not in SIGHTS,
        )
    )
    for found in has_it:
        # A town has a label and a node; a chain has branches streets apart.
        apart = 100 if found.layer == "poi" else 1_000
        place = NamedPlace(found.label, found.kind, found.lat, found.lon)
        if any(
            place.label == other.label and metres_between(place, other) < apart
            for other in kept
        ):
            continue
        if found.layer != "place":
            # What is named after a town and stands in it was not the question.
            if kept and any(
                other.kind in TOWN_CLASSES and metres_between(place, other) < _IN_TOWN_M
                for other in kept
            ):
                continue
            place = place._replace(near=map_index.town_near(found.lat, found.lon))
        kept.append(place)
    return kept


class MapMatches(NamedTuple):
    """What a map has for a search, the best first.

    ``origin`` is the place it was measured from, for a search such as "hospitals
    near X". ``complete`` says there are no others, and ``indexed`` that the
    names on the whole map were looked through.
    """

    found: List[Union[IndexedFeature, Nearby]]
    complete: bool
    indexed: bool
    hint: str = ""
    origin: Optional[NamedPlace] = None


def _matches_near(
    archive: Archive, bounds: _Bounds, question: MapQuestion, lookup: _Lookup, most: int
) -> Optional[MapMatches]:
    """For "hospitals near X"; ``None`` when there is no such place."""
    places = _find_places(archive, bounds, question.place, lookup)
    if not places:
        return None
    place = places[0]
    found = nearest_features(
        place.lat,
        place.lon,
        question.what,
        _reader(archive),
        # The place itself is among what is near it, and is left out below.
        enough=most + 1,
        too_few=1 if question.ask == "in" else None,
        look_further=_further(lookup),
    )
    near: List[Union[IndexedFeature, Nearby]] = []
    complete = False
    if found:
        # A place is not near itself, and its streets are not what is asked for.
        near += [
            item
            for item in found.features
            if (item.layer, item.label) != ("place", place.label)
            and (question.what or item.layer != _STREET_LAYER)
        ]
        everywhere = found.radius_m is None or question.ask == "in"
        complete = found.complete and everywhere
    nothing = ""
    if not near and question.what:
        nothing = f"Nothing found for `{question.what}` near {place.label or 'there'}"
        if complete:
            nothing += ", or anywhere else on this map"
        nothing += "."
    return MapMatches(
        near,
        complete,
        lookup.if_ready() is not None,
        f"{nothing}{_namesakes(places)}{lookup.note}".strip(),
        place,
    )


def _matches_named(
    archive: Archive, bounds: _Bounds, name: str, lookup: _Lookup, most: int
) -> MapMatches:
    """For the name of a place, or for a kind of place without saying where."""
    map_index = lookup.wait()
    if map_index is None:
        return MapMatches([], False, False, lookup.search_note)
    if is_kind(name):
        found = map_index.nearest(*bounds.middle, _wanted(name), limit=most)
        if found:
            return MapMatches(
                list(found),
                len(found) < most,
                True,
                "From the middle of the map outwards. For those around a place, "
                f"search for `{name} near <place>`.",
            )
    found = map_index.named(name, limit=most, parts_too=True)
    if not found:
        # "High Street, Sliema" says which one is meant.
        places = _find_places(archive, bounds, name, lookup, loosely=True)
        found = [
            IndexedFeature(p.label, p.kind, "" if p.near else "place", p.lat, p.lon, 0)
            for p in places
        ]
    return MapMatches(list(found), len(found) < most, True)


def _further(lookup: _Lookup) -> LookFurther:
    def look_further(
        at: Tuple[float, float], wanted: _Wanted, most: int
    ) -> Optional[List[IndexedFeature]]:
        map_index = lookup.wait()
        return None if map_index is None else map_index.nearest(*at, wanted, limit=most)

    return look_further


class _MapMixin:
    """Map methods for ZimOperations."""

    if TYPE_CHECKING:

        _found_routes: FoundRoutes
        _map_indexes: MapIndexes
        _known_maps: Dict[Tuple[str, str], bool]

        def _validate_zim_path(self, zim_file_path: str) -> Path:
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

        def list_zim_files_data(
            self, name_filter: Optional[str] = None
        ) -> List[Dict[str, Any]]:
            """Resolve via ``ZimOperations`` on the concrete coordinator."""

    def answer_map_question(
        self,
        zim_file_path: str,
        query: str,
        *,
        topic: str = "",
        limit: Optional[int] = None,
        offset: int = 0,
        max_chars: Optional[int] = None,
        drawing: Optional[Drawing] = None,
    ) -> Optional[str]:
        """Answer "where is X" or "hospitals near X" from a map archive.

        ``topic`` is what the query is about when it only names something. On a
        map with no text to search, that is asked as "where is <topic>".

        ``max_chars`` makes a list shorter so that it fits. A ``drawing`` takes
        down the places the answer names, and the way. With one, the map has to
        answer: there is no article to fall back on.

        ``None`` means this is not a map or not a question it can answer, and
        the caller should treat the query as it would for any other archive.
        """
        question = parse_map_question(query)
        if question is None and not topic:
            return None
        path = self._validate_zim_path(zim_file_path)
        with _zim_ops_mod.zim_archive(path) as archive:
            bounds = _map_bounds(archive)
            if bounds is None:
                return None
            if question is None:
                if archive.has_fulltext_index and drawing is None:
                    return None
                question = MapQuestion("where", "", topic)
            unknown = _where_nobody_knows(question)
            if unknown:
                return unknown
            if question.ask == "route" and not question.what:
                return (
                    "Say where the way starts too, by name or coordinates: "
                    f"`directions from <place> to {question.place}`."
                )
            lookup = _Lookup(self._map_indexes, archive, path)
            starts, places = _both_ends(archive, bounds, question, lookup)
            if not (starts and places):
                for reading in question.readings[1:]:
                    ends = _both_ends(archive, bounds, reading, lookup)
                    if all(ends):
                        question, (starts, places) = reading, ends
                        break
            if not (places and starts):
                # An article may still answer it, when there are any to search.
                # None gives directions.
                may_be_told = question.ask == "where" or (
                    question.ask != "route" and archive.has_fulltext_index
                )
                if may_be_told and drawing is None:
                    return None
                missing = question.what if places else question.place
                return (
                    f'No place called "{missing}" on this map.{_similar(lookup)} Use '
                    "the name of a town, street or landmark, or coordinates such as "
                    f"`{_example_question(question, bounds)}`.{lookup.note}"
                )
            if drawing is not None:
                _mark_asked(drawing, question, starts, places)
            if question.ask == "far":
                far = render_far(question, starts[0], places[0])
                return far + _namesakes(starts) + _namesakes(places) + lookup.doubt
            if question.ask == "where":
                return _render_where(archive, places) + lookup.doubt
            limit = max(1, min(limit or _DEFAULT_ROWS[question.ask], _MAX_ROWS))
            offset = max(0, offset)
            if question.ask == "route":
                note = _namesakes(starts) + _namesakes(places) + lookup.doubt
                if max_chars is not None:
                    max_chars -= len(note)
                source = f"{path}:{open_archive_token(path)}"
                read = _reader(archive)
                return (
                    render_route(
                        question,
                        starts[0],
                        places[0],
                        lambda a, b, mode: self._found_routes.find(
                            source, a, b, mode, read
                        ),
                        limit=limit,
                        offset=offset,
                        max_chars=max_chars,
                        drawing=drawing,
                    )
                    + note
                )
            return _render_near(
                archive,
                question,
                places,
                lookup,
                limit=limit,
                offset=offset,
                max_chars=max_chars,
                drawing=drawing,
            )

    def map_knows(
        self, archive: Archive, path: Path, question: MapQuestion, *, wait: bool
    ) -> Optional[List[str]]:
        """Whether a map covers the places a question names: ``None`` if not.

        Otherwise, those of them that may well mean something else. Without
        ``wait``, a map that was not indexed yet knows its towns and landmarks
        only.
        """
        bounds = _map_bounds(archive)
        if bounds is None:
            return None
        names = _names_in(question)
        elsewhere = [name for name in names if not _is_here(name)]
        if elsewhere != names:
            if question.ask in ("near", "in"):
                # "Cafes near me", not "Don't Stand So Close to Me".
                what = question.what
                return [] if not what or _is_a_kind(what) else None
            names = elsewhere
        lookup = _Lookup(self._map_indexes, archive, path, start=wait)
        doubtful = []
        for name in names:
            point = parse_coordinates(name)
            if point:
                if not bounds.cover(*point):
                    return None
                continue
            places = _find_places(archive, bounds, name, lookup)
            if not places or (lookup.not_here and question.ask == "where"):
                return None
            if not _is_surely(name, places):
                doubtful.append(name)
        return doubtful

    def show_on_map(
        self,
        zim_file_path: str,
        query: str,
        *,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """The answer to a question about a map, and what to draw for it.

        A query that asks nothing is the name of a place. Without any place to
        show there is nothing to draw. Fewer places are listed than in an answer
        without a map: the furthest one decides how much of it is seen.
        """
        path = self._validate_zim_path(zim_file_path)
        drawing = Drawing()
        query = without_the_map(query)
        question = parse_map_question(query)
        if question and question.ask in ("near", "in"):
            limit = limit or _MOST_DRAWN
        text = self.answer_map_question(
            str(path),
            query,
            topic=place_in(query),
            limit=limit,
            offset=offset,
            drawing=drawing,
        )
        if text is None:
            raise OpenZimMcpValidationError(
                f"{path.name} is not a map. This works on OpenStreetMap archives, "
                "such as those Kiwix publishes."
            )
        return text, drawing.data(str(path)) if drawing.places else None

    def map_tile(self, zim_file_path: str, z: int, x: int, y: int) -> bytes:
        """One tile of a map, unpacked.

        Empty when the map does not have it, or it is larger than any real one:
        the page would take up all the memory of the chat to draw it.
        """
        if not 0 <= z <= _MAX_ZOOM or not (0 <= x < 2**z and 0 <= y < 2**z):
            raise OpenZimMcpValidationError(f"There is no such tile: {z}/{x}/{y}.")
        path = self._validate_zim_path(zim_file_path)
        with _zim_ops_mod.zim_archive(path) as archive:
            content = _reader(archive)(_Tile(z, x, y).path)
        tile = unpacked(content) if content else b""
        return tile if len(tile) <= _MOST_DRAWN_BYTES else b""

    def map_archives(self, among: Optional[List[str]] = None) -> List[str]:
        """The archives that are maps, of all there are or ``among`` some."""
        if among is None:
            among = [str(file["path"]) for file in self.list_zim_files_data()]
        maps: List[str] = []
        for name in among:
            path = Path(name)
            try:
                # Names this very file, so a replaced archive is looked at anew.
                key = (name, open_archive_token(path))
                if key not in self._known_maps:
                    with _zim_ops_mod.zim_archive(path) as archive:
                        self._known_maps[key] = is_map(archive)
                if self._known_maps[key]:
                    maps.append(name)
            except (OpenZimMcpError, OSError, RuntimeError) as e:
                logger.debug("could not look for a map in %s: %s", name, e)
        return maps

    def _search_the_map(
        self,
        archive: Archive,
        path: Path,
        query: str,
        *,
        most: int,
        start_index: bool,
        only_near: bool = False,
    ) -> Optional[MapMatches]:
        """What a map has for a search; ``None`` when the archive is not one.

        With ``only_near``, also ``None`` unless the search asks for what is
        around a place that the map knows.
        """
        question = parse_map_question(query)
        asks_near = question is not None and question.ask in ("near", "in")
        if only_near and not asks_near:
            return None
        bounds = _map_bounds(archive)
        if bounds is None:
            return None
        lookup = _Lookup(self._map_indexes, archive, path, start=start_index)
        if question is None:
            return _matches_named(archive, bounds, query, lookup, most)
        if not asks_near:
            name = question.place if question.ask == "where" else query
            return _matches_named(archive, bounds, name, lookup, most)
        near = _matches_near(archive, bounds, question, lookup, most)
        if near is None and not only_near:
            missing = f'No place called "{question.place}" on this map.{lookup.note}'
            return MapMatches([], True, lookup.if_ready() is not None, missing)
        return near

    def _map_row(
        self,
        archive: Archive,
        path: Path,
        found: Union[IndexedFeature, Nearby],
        origin: Optional[NamedPlace],
    ) -> Dict[str, Any]:
        """One search result for something on the map.

        Its path is the tile it is on, which reads as a list of all that is.
        """
        lat, lon = found.lat, found.lon
        about = found.kind
        if origin is not None:
            here = origin.label or f"{origin.lat:.5f}, {origin.lon:.5f}"
            about += f", {how_far(origin.point, (lat, lon))} of {here}"
        elif found.layer != "place":
            lookup = _Lookup(self._map_indexes, archive, path, start=False)
            map_index = lookup.if_ready()
            town = map_index.town_near(lat, lon) if map_index else ""
            about += f", near {town}" if town else ""
        label = found.label
        if label in ("", "Unnamed"):
            label = f"Unnamed {found.kind}"
        return {
            "path": tile_path(lat, lon, archive.has_entry_by_path) or _FRONT_PAGE,
            "title": label,
            "snippet": f"{about}: {lat:.5f}, {lon:.5f}".removeprefix(", "),
            "lat": round(lat, 6),
            "lon": round(lon, 6),
        }

    def _map_entry_text(
        self, archive: Archive, path: str, mime_type: str, content: bytes
    ) -> Optional[str]:
        """Text for an entry of a map archive, or ``None`` for any other."""
        if path == _FRONT_PAGE:
            return _front_page(archive)
        return render_map_entry(path, mime_type, content, archive.has_entry_by_path)


def _names_in(question: MapQuestion) -> List[str]:
    """The places that a question names."""
    names = [question.place]
    if question.ask in ("far", "route") and question.what:
        names.append(question.what)
    return names


def _is_here(name: str) -> bool:
    """Whether ``name`` is where somebody is. The US is a country."""
    return name != "US" and fold_name(name) in HERE


def _is_a_kind(what: str) -> bool:
    """Whether ``what`` ends in a kind of place: "Italian restaurants"."""
    return is_kind(what) or is_kind(what.rpartition(" ")[2])


def _where_nobody_knows(question: MapQuestion) -> str:
    """What to say to "cafes near me", or nothing."""
    is_us = question.ask == "where" and fold_name(question.place) == "us"
    if is_us or not any(map(_is_here, _names_in(question))):
        return ""
    return (
        "This server does not know where you are. Ask again with the name of a town, "
        "street or landmark, or with coordinates."
    )


def _both_ends(
    archive: Archive, bounds: _Bounds, question: MapQuestion, lookup: _Lookup
) -> Tuple[List[NamedPlace], List[NamedPlace]]:
    """Where a question starts, and the place it asks about: often the same."""
    if question.ask not in ("far", "route"):
        loosely = question.ask == "where"
        places = _find_places(archive, bounds, question.place, lookup, loosely=loosely)
        return places, places
    find = partial(_find_places, archive, bounds, lookup=lookup)
    # "To the nearest hospital" is the nearest to the other end.
    if is_kind(_without_article(question.place)):
        starts = find(name=question.what)
        around = starts[0].point if starts else None
        return starts, find(name=question.place, around=around)
    places = find(name=question.place)
    around = places[0].point if places else None
    return find(name=question.what, around=around), places


def _similar(lookup: _Lookup) -> str:
    """Names to try instead of one that is not on the map."""
    if not lookup.similar:
        return ""
    listed = "; ".join(place.described for place in lookup.similar)
    return f" It is part of other names: {listed}."


def _example_question(question: MapQuestion, bounds: _Bounds) -> str:
    what = question.what if question.ask == "near" and question.what else "what is"
    lat, lon = bounds.middle
    return f"{what} near {lat:.3f}, {lon:.3f}"


def _render_where(archive: Archive, places: List[NamedPlace]) -> str:
    lines = ["Position on the map (latitude, longitude):", ""]
    for place in places[:_MAX_PLACES]:
        name = f"{place.described}: " if place.label else ""
        lines.append(f"- {name}{place.lat:.5f}, {place.lon:.5f}")
        tiles = tile_pointer(place.lat, place.lon, archive.has_entry_by_path)
        if tiles:
            lines.append(f"  {tiles}")
    left = len(places) - _MAX_PLACES
    if left > 0:
        lines += [
            "",
            f"There are at least {left} more with that name: add the town it is in.",
        ]
    return "\n".join(lines)


def _namesakes(places: List[NamedPlace]) -> str:
    """What to add when the first of ``places`` may not be the one meant."""
    if len(places) < 2:
        return ""
    listed = "; ".join(
        f"{p.described} {p.lat:.5f}, {p.lon:.5f}" for p in places[1:_MAX_PLACES]
    )
    if len(places) > _MAX_PLACES:
        listed += f"; and {len(places) - _MAX_PLACES} more"
    return (
        f"\n\nOther places with that name: {listed}. "
        "Ask again with the coordinates of the one you meant."
    )


def _mark_asked(
    drawing: Drawing,
    question: MapQuestion,
    starts: List[NamedPlace],
    places: List[NamedPlace],
) -> None:
    """Draw the places a question names, all that share a name for a "where"."""
    if question.ask in ("far", "route"):
        drawing.mark(starts[0].label, starts[0].kind, starts[0].point)
    for place in places if question.ask == "where" else places[:1]:
        drawing.mark(place.label, place.kind, place.point, main=place is places[0])


def _render_near(
    archive: Archive,
    question: MapQuestion,
    places: List[NamedPlace],
    lookup: _Lookup,
    *,
    limit: int,
    offset: int,
    max_chars: Optional[int],
    drawing: Optional[Drawing],
) -> str:
    place, note = places[0], _namesakes(places) + lookup.doubt

    def ask(
        max_chars: Optional[int], drawing: Optional[Drawing] = None
    ) -> Optional[str]:
        return render_nearby(
            question,
            place,
            _reader(archive),
            limit=limit,
            offset=offset,
            max_chars=max_chars,
            look_further=_further(lookup),
            drawing=drawing,
        )

    answer = ask(None, drawing)
    if answer is None:
        if drawing is not None:
            drawing.places.clear()
        return f"This map does not cover {place.lat:.5f}, {place.lon:.5f}."
    # Whether the index was missed is known once the question has been answered.
    note += lookup.note
    if max_chars is not None and len(answer) + len(note) > max_chars:
        answer = ask(max_chars - len(note)) or answer
    return answer + note


def _front_page(archive: Archive) -> Optional[str]:
    """What a map archive covers and how to ask it, in place of its viewer."""
    bounds = _map_bounds(archive)
    if bounds is None:
        return None
    about = {}
    for key in ("Title", "Description", "License"):
        if key in archive.metadata_keys:
            text = bytes(archive.get_metadata(key)).decode("utf-8", errors="replace")
            about[key] = " ".join(text.split())[:500]
    east = (bounds.east + 180) % 360 - 180 if bounds.east > 180 else bounds.east
    lat, lon = bounds.middle
    lines = [
        f"# {about.get('Title') or 'Map'}",
        "",
        *([about["Description"], ""] if about.get("Description") else []),
        (
            "This archive is a map, made from OpenStreetMap data. It covers latitude "
            f"{round(bounds.south, 4)} to {round(bounds.north, 4)} and longitude "
            f"{round(bounds.west, 4)} to {round(east, 4)}."
        ),
        "",
        "Questions `zim_query` can answer from it:",
        "",
        (
            "- `where is <place>`, which can be a town, a shop, a street or anything "
            "else named on the map"
        ),
        f"- `what is near <place>`, or `what is near {lat:.3f}, {lon:.3f}`",
        (
            "- `hospitals near <place>`, or any other kind: restaurants, hotels, "
            "pharmacies, bus stops, streets, villages"
        ),
        "- `how far is <place> from <place>`",
        (
            "- `directions from <place> to <place>`, by car unless you add it: "
            "`walk from <place> to <place>`, `cycle from <place> to <place>`"
        ),
    ]
    tiles = tile_pointer(lat, lon, archive.has_entry_by_path)
    if tiles:
        lines += ["", f"A tile reads as a list of what is on it. Middle: {tiles}"]
    if about.get("License"):
        lines += ["", f"License: {about['License']}"]
    return "\n".join(lines)
