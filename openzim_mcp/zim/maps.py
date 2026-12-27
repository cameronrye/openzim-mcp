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
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, NamedTuple, Optional, Tuple

from libzim.reader import Archive  # type: ignore[import-untyped]

import openzim_mcp.zim_operations as _zim_ops_mod
from openzim_mcp.map_entries import (
    _Tile,
    _tiles_above,
    place_positions,
    render_map_entry,
    tile_pointer,
)
from openzim_mcp.map_questions import (
    TOWN_CLASSES,
    MapQuestion,
    NamedPlace,
    distinct_places,
    fold_name,
    metres_between,
    parse_coordinates,
    parse_map_question,
    places_named,
    render_far,
    render_nearby,
)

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
_MAX_PLACES = 10
_DEFAULT_NEARBY = 20
_MAX_NEARBY = 100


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
        except (RuntimeError, ValueError, TypeError, AttributeError) as e:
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
        if tiles and sum(len(content) for _tile, content in tiles) <= _MAX_LABEL_BYTES:
            return tiles
    return []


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
    places = [_on_its_label(archive, place, name) for place in found]
    places.sort(key=lambda place: place.kind not in TOWN_CLASSES)
    return distinct_places(places)


def _find_places(archive: Archive, bounds: _Bounds, name: str) -> List[NamedPlace]:
    """Where a question starts from: coordinates, a page, or a label."""
    point = parse_coordinates(name)
    if point:
        return [NamedPlace("", "", *point)]
    names = [name]
    if name.lower().startswith("the "):
        names.append(name[4:])
    # "Sliema, Malta" and "Sliema in Malta" name one town.
    names += [name.split(mark, 1)[0] for mark in (",", " in ") if mark in name]
    labels: Optional[List[Tuple[_Tile, bytes]]] = None
    for candidate in names:
        if not fold_name(candidate):
            continue
        places = _place_pages(archive, candidate)
        if not places:
            if labels is None:
                labels = _label_tiles(archive, bounds)
            places = places_named(candidate, labels)
        if places:
            return places[:_MAX_PLACES]
    return []


class _MapMixin:
    """Map methods for ZimOperations."""

    if TYPE_CHECKING:

        def _validate_zim_path(self, zim_file_path: str) -> Path:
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
    ) -> Optional[str]:
        """Answer "where is X" or "hospitals near X" from a map archive.

        ``topic`` is what the query is about when it only names something. On a
        map with no text to search, that is asked as "where is <topic>".

        ``max_chars`` makes a list shorter so that it fits.

        ``None`` means this is not a map or not a question it can answer, and
        the caller should treat the query as it would for any other archive.
        """
        question = parse_map_question(query)
        if question is None and not topic:
            return None
        with _zim_ops_mod.zim_archive(
            self._validate_zim_path(zim_file_path)
        ) as archive:
            bounds = _map_bounds(archive)
            if bounds is None:
                return None
            if question is None:
                if archive.has_fulltext_index:
                    return None
                question = MapQuestion("where", "", topic)
            places = _find_places(archive, bounds, question.place)
            starts = places
            if question.ask == "far":
                starts = _find_places(archive, bounds, question.what)
            if not (places and starts):
                # Articles may still answer it when the archive has any indexed.
                if question.ask not in ("near", "far") or archive.has_fulltext_index:
                    return None
                missing = question.what if places else question.place
                return (
                    f'No place called "{missing}" on this map. Use the name of a '
                    "town or landmark, or coordinates such as "
                    f"`{_example_question(question, bounds)}`."
                )
            if question.ask == "far":
                return render_far(starts[0], places[0])
            if question.ask == "where":
                return _render_where(archive, places)
            return _render_near(
                archive,
                question,
                places,
                limit=max(1, min(limit or _DEFAULT_NEARBY, _MAX_NEARBY)),
                offset=max(0, offset),
                max_chars=max_chars,
            )

    def _map_entry_text(
        self, archive: Archive, path: str, mime_type: str, content: bytes
    ) -> Optional[str]:
        """Text for an entry of a map archive, or ``None`` for any other."""
        if path == _FRONT_PAGE:
            return _front_page(archive)
        return render_map_entry(path, mime_type, content, archive.has_entry_by_path)


def _example_question(question: MapQuestion, bounds: _Bounds) -> str:
    what = question.what if question.ask == "near" and question.what else "what is"
    lat, lon = bounds.middle
    return f"{what} near {lat:.3f}, {lon:.3f}"


def _render_where(archive: Archive, places: List[NamedPlace]) -> str:
    lines = ["Position on the map (latitude, longitude):", ""]
    for place in places:
        kind = f" ({place.kind})" if place.kind else ""
        lines.append(f"- {place.label}{kind}: {place.lat:.5f}, {place.lon:.5f}")
        tiles = tile_pointer(place.lat, place.lon, archive.has_entry_by_path)
        if tiles:
            lines.append(f"  {tiles}")
    return "\n".join(lines)


def _render_near(
    archive: Archive,
    question: MapQuestion,
    places: List[NamedPlace],
    *,
    limit: int,
    offset: int,
    max_chars: Optional[int],
) -> str:
    place, *others = places
    note = ""
    if others:
        listed = "; ".join(f"{p.label} {p.lat:.5f}, {p.lon:.5f}" for p in others)
        note = (
            f"\n\nOther places with that name: {listed}. "
            "Ask again with the coordinates of the one you meant."
        )
    answer = render_nearby(
        question,
        place,
        _reader(archive),
        limit=limit,
        offset=offset,
        max_chars=None if max_chars is None else max_chars - len(note),
    )
    if answer is None:
        return f"This map does not cover {place.lat:.5f}, {place.lon:.5f}."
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
        "This archive is a map, made from OpenStreetMap data. It covers latitude "
        f"{round(bounds.south, 4)} to {round(bounds.north, 4)} and longitude "
        f"{round(bounds.west, 4)} to {round(east, 4)}.",
        "",
        "Questions `zim_query` can answer from it:",
        "",
        "- `where is <place>`",
        f"- `what is near <place>`, or `what is near {lat:.3f}, {lon:.3f}`",
        "- `hospitals near <place>`, or any other kind: restaurants, hotels, "
        "pharmacies, bus stops, streets, villages",
        "- `how far is <place> from <place>`",
    ]
    tiles = tile_pointer(lat, lon, archive.has_entry_by_path)
    if tiles:
        lines += ["", f"A tile reads as a list of what is on it. Middle: {tiles}"]
    if about.get("License"):
        lines += ["", f"License: {about['License']}"]
    return "\n".join(lines)
