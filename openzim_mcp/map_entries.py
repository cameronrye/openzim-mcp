"""Readable text for the entries of an OpenStreetMap archive.

Kiwix publishes map archives (``maps2zim``; StreetZim shares the layout) whose
content is Mapbox vector tiles at ``tiles/{z}/{x}/{y}.pbf`` plus one
``search/<place>`` page per named place. Neither reads as an article: a tile is
protobuf, and a place page is the loading screen of a redirect into a JavaScript
viewer. This module turns a tile into a list of what it names and where, and a
place page into the position it encodes and the tiles that show it.

The two builders name things differently. Kiwix tags a feature ``name`` (local)
and ``name:en``; StreetZim tags it ``name:latin`` (English) and ``name_int``
(local), and writes a page of its own design for each place.

Only the parts of the Mapbox Vector Tile 2.1 format a text listing needs are
decoded, so there is no dependency to carry. Everything read here comes from the
archive and is untrusted: a tile that is malformed or decompresses past
``_MAX_TILE_BYTES`` is reported as unreadable, never raised.
"""

from __future__ import annotations

import logging
import math
import re
import struct
import zlib
from collections import Counter
from html import unescape
from typing import (
    Any,
    Callable,
    Container,
    Dict,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Tuple,
)

logger = logging.getLogger(__name__)

HasEntry = Callable[[str], bool]

_TILE_MIME = "application/x-protobuf"
_TILE_PATH_RE = re.compile(r"tiles/\d{1,2}/\d{1,9}/\d{1,9}\.pbf")
# Published tiles reach about 1.5 MB. The cap bounds a compressed bomb.
_MAX_TILE_BYTES = 16_000_000
_GZIP_MAGIC = b"\x1f\x8b"
_MAX_NAME_CHARS = 200
_MAX_TEXT_BYTES = 4 * _MAX_NAME_CHARS
# Far more than a tile holds: 21,600 features and 77,000 tags on the fullest of
# eight maps. An empty feature takes two bytes of a tile and 260 of memory.
_MAX_FEATURES = 200_000
_MAX_TAGS = 1_000_000

# What decoding a damaged tile can raise.
TILE_ERRORS = (ValueError, IndexError, OverflowError, struct.error, zlib.error)

_POINT, _LINE = 1, 2

# OpenMapTiles layers that carry names, in reading order. A named feature on any
# other layer is still listed, last, so another schema loses nothing.
_SECTIONS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("Places", ("place",)),
    (
        "Landmarks and nature",
        ("aerodrome_label", "park", "mountain_peak", "water_name", "waterway"),
    ),
    ("Points of interest", ("poi",)),
    ("Streets and roads", ("transportation_name",)),
)
_OTHER_SECTION = "Other named features"
_QUALIFIED_CLASSES = frozenset({"information", "pitch", "place_of_worship", "shop"})
# What a map calls a road by how it is drawn.
_ROADS = {
    "minor": "street",
    **{
        name: f"{name} road"
        for name in ("primary", "secondary", "service", "tertiary", "trunk")
    },
}
ROADS = frozenset(_ROADS.values()) | frozenset(
    "bridleway busway cycleway footway motorway path pedestrian raceway steps "
    "track".split()
)

_PLACE_PREFIX = "search/"
_PLACE_LINK_RE = re.compile(
    r"index\.html#lat=(-?\d{1,3}(?:\.\d{1,20})?)&(?:amp;)?lon=(-?\d{1,3}(?:\.\d{1,20})?)"
)
_PLACE_LABEL_RE = re.compile(r'<div class="(?:place-label|location)">([^<]*)</div>')
_STREETZIM_LINK_RE = re.compile(
    r"index\.html#dest=(-?\d{1,3}(?:\.\d{1,20})?),(-?\d{1,3}(?:\.\d{1,20})?)&"
)
_STREETZIM_NAME_RE = re.compile(r"<h1>([^<]*)</h1>")
_STREETZIM_KIND_RE = re.compile(r'<p class="kind">([^<]*)</p>')
# What else a page may say: the operator, other names, an address, web links.
_STREETZIM_DETAIL_RE = re.compile(
    r'<p class="(?!kind"|coords"|credit")[^"]{1,40}">([^<]*)</p>'
    r'|<li><a href="([^"]*)"[^>]*>[^<]*</a></li>'
)
# The closest tile a place can point at, and how many levels out the wider one
# sits: about 2 km and 30 km across at mid latitudes.
_MAX_ZOOM = 14
_AREA_ZOOM_STEP = 4


class _Feature(NamedTuple):
    layer: str
    kind: int
    tags: Dict[str, Any]
    geometry: bytes
    extent: int


class PlacePosition(NamedTuple):
    """One place a page points at. The position is as the page writes it."""

    label: str
    lat: str
    lon: str
    kind: str = ""
    details: Tuple[str, ...] = ()

    @property
    def described(self) -> str:
        return f"{self.label} ({self.kind})" if self.kind else self.label


class _Tile(NamedTuple):
    z: int
    x: int
    y: int

    @property
    def path(self) -> str:
        """The entry that holds this tile. Columns wrap at the date line."""
        return f"tiles/{self.z}/{self.x % 2**self.z}/{self.y}.pbf"

    @property
    def decimals(self) -> int:
        """Decimal places one tile unit is worth at this zoom."""
        return max(1, int(math.log10(2**self.z * 4096 / 360)))

    def position(self, px: float, py: float) -> Tuple[float, float]:
        """``(latitude, longitude)`` at a fraction of the way across the tile."""
        n = 2**self.z
        mercator = math.pi * (1 - 2 * (self.y + py) / n)
        return (
            math.degrees(math.atan(math.sinh(mercator))),
            (self.x + px) / n * 360 - 180,
        )


def render_map_entry(
    path: str, mime_type: str, content: bytes, has_entry: Optional[HasEntry] = None
) -> Optional[str]:
    """Text for a map tile or place page, or ``None`` for any other entry.

    ``has_entry`` says whether the archive holds a path. Tiles are only pointed
    at when it confirms them; without it, none are.
    """
    if not may_be_map_entry(path, mime_type):
        return None
    has_entry = has_entry or (lambda _path: False)
    if path.startswith(_PLACE_PREFIX):
        return _render_place_page(content, has_entry)
    z, x, y = (int(part) for part in path[len("tiles/") : -len(".pbf")].split("/"))
    try:
        if max(x, y) >= 2**z:
            raise ValueError("tile address is off the map")
        return _render_tile(_Tile(z, x, y), _decode_tile(content), has_entry)
    except TILE_ERRORS as e:
        logger.debug("unreadable map tile %s: %s", path, e)
        return f"(Map tile that could not be read: {len(content):,} bytes)"


def may_be_map_entry(path: str, mime_type: str) -> bool:
    """Whether an entry is worth reading for ``render_map_entry``."""
    return (
        mime_type.startswith(_TILE_MIME) and _TILE_PATH_RE.fullmatch(path) is not None
    ) or (mime_type.startswith("text/html") and path.startswith(_PLACE_PREFIX))


def first_lines(text: str, max_words: int) -> str:
    """The whole lines of ``text`` that fit in ``max_words``, at least one.

    Cutting mid-line would leave a place with half of its coordinates.
    """
    kept: List[str] = []
    for line in text.splitlines():
        max_words -= len(line.split())
        if kept and max_words < 0:
            break
        kept.append(line)
    return "\n".join(kept)


# --- Place pages -----------------------------------------------------------


def place_positions(content: bytes) -> List[PlacePosition]:
    """The places a ``search/`` page points at; empty for any other page."""
    html = content.decode("utf-8", errors="replace")
    link = _STREETZIM_LINK_RE.search(html)
    name = _STREETZIM_NAME_RE.search(html)
    if link and name:
        kind = _STREETZIM_KIND_RE.search(html)
        details = tuple(
            _one_line(unescape(text or url))
            for text, url in _STREETZIM_DETAIL_RE.findall(html)
        )
        lat, lon = (f"{float(part):.5f}" for part in link.groups())
        return [
            PlacePosition(
                _one_line(unescape(name[1])),
                lat,
                lon,
                _lower_kind(_one_line(unescape(kind[1]))) if kind else "",
                details,
            )
        ]
    positions = _PLACE_LINK_RE.findall(html)
    labels = _PLACE_LABEL_RE.findall(html)
    if len(labels) == 1:
        # A redirect page repeats its one link in a meta tag and an anchor.
        positions = list(dict.fromkeys(positions))
    if len(positions) != len(labels):
        return []
    return [
        PlacePosition(_one_line(unescape(label)), lat, lon)
        for label, (lat, lon) in zip(labels, positions)
    ]


def _lower_kind(kind: str) -> str:
    """ "Town" as a tile writes it, and "Municipality in Malta" with its name."""
    noun, mark, region = kind.partition(" in ")
    return noun.lower() + mark + region


def _render_place_page(content: bytes, has_entry: HasEntry) -> Optional[str]:
    places = place_positions(content)
    if not places:
        return None
    lines = ["Position on the map (latitude, longitude):", ""]
    for place in places:
        lines.append(f"- {place.described}: {place.lat}, {place.lon}")
        lines += [f"  {detail}" for detail in place.details if detail]
        tiles = tile_pointer(float(place.lat), float(place.lon), has_entry)
        if tiles:
            lines.append(f"  {tiles}")
    return "\n".join(lines)


def tile_pointer(lat: float, lon: float, has_entry: HasEntry) -> str:
    """The tiles that show a position, or nothing when the archive has none."""
    tiles = _tiles_at(lat, lon, has_entry)
    if not tiles:
        return ""
    wider = f"; wider area `{tiles[1].path}`" if len(tiles) > 1 else ""
    return f"Map tile: `{tiles[0].path}`{wider}"


def tile_path(lat: float, lon: float, has_entry: HasEntry) -> str:
    """The closest tile the archive holds of a position, or nothing."""
    tiles = _tiles_at(lat, lon, has_entry)
    return tiles[0].path if tiles else ""


def _tiles_at(lat: float, lon: float, has_entry: HasEntry) -> List[_Tile]:
    """The closest tile the archive holds here, then a wider one."""
    if not (-85 < lat < 85 and -180 <= lon <= 180):
        return []
    closest = next(
        (t for t in _tiles_above(lat, lon, _MAX_ZOOM) if has_entry(t.path)), None
    )
    if closest is None:
        return []
    area = next(
        (
            t
            for t in _tiles_above(lat, lon, closest.z - _AREA_ZOOM_STEP)
            if has_entry(t.path)
        ),
        None,
    )
    return [closest, area] if area else [closest]


def _tiles_above(lat: float, lon: float, zoom: int) -> Iterator[_Tile]:
    """Tiles covering a point, from ``zoom`` outwards."""
    mercator = math.asinh(math.tan(math.radians(lat)))
    for z in range(zoom, -1, -1):
        n = 2**z
        yield _Tile(
            z, int((lon + 180) / 360 * n) % n, int((1 - mercator / math.pi) / 2 * n)
        )


# --- Tile listing ----------------------------------------------------------


def _render_tile(tile: _Tile, features: List[_Feature], has_entry: HasEntry) -> str:
    sections, unnamed = _group(tile, features)
    south, west = tile.position(0, 1)
    north, east = tile.position(1, 0)
    places = tile.decimals
    lines = [
        f"# Map tile {tile.z}/{tile.x}/{tile.y}",
        "",
        (
            f"Covers latitude {south:.{places}f} to {north:.{places}f}, "
            f"longitude {west:.{places}f} to {east:.{places}f}."
        ),
    ]
    nearby = _nearby(tile, has_entry)
    if nearby:
        lines.append(f"Nearby tiles: {nearby}")
    if not any(sections.values()):
        lines += ["", "No named features on this tile."]
    else:
        lines.append("Each entry ends with its latitude, longitude.")
    for heading, rows in sections.items():
        if rows:
            lines += ["", f"## {heading} ({len(rows):,})", "", *rows]
    if unnamed:
        lines += ["", "## Mapped without a name", "", _count_unnamed(unnamed)]
    return "\n".join(lines)


def _nearby(tile: _Tile, has_entry: HasEntry) -> str:
    z, x, y = tile
    around = (
        ("north", _Tile(z, x, y - 1)),
        ("east", _Tile(z, x + 1, y)),
        ("south", _Tile(z, x, y + 1)),
        ("west", _Tile(z, x - 1, y)),
        ("zoom out", _Tile(z - 1, x // 2, y // 2)),
    )
    return ", ".join(f"{name} `{t.path}`" for name, t in around if has_entry(t.path))


def _group(
    tile: _Tile, features: List[_Feature]
) -> Tuple[Dict[str, List[str]], List[_Feature]]:
    """Listing rows by section, most important first, and the unnamed rest."""
    section_of = {
        layer: (heading, order)
        for heading, layers in _SECTIONS
        for order, layer in enumerate(layers)
    }
    found: Dict[str, List[Tuple[int, float, str, str]]] = {
        heading: [] for heading, _layers in _SECTIONS
    }
    found[_OTHER_SECTION] = []
    unnamed: List[_Feature] = []
    streets: set[str] = set()
    for feature in features:
        label = _label(feature.tags)
        if not label:
            unnamed.append(feature)
            continue
        anchor = _anchor(feature)
        if anchor is None:
            continue
        # A street is cut into a piece per junction; one row is enough.
        if feature.layer == "transportation_name":
            if label in streets:
                continue
            streets.add(label)
        heading, order = section_of.get(feature.layer, (_OTHER_SECTION, 0))
        lat, lon = tile.position(*anchor)
        kind = _kind(feature)
        row = (
            f"- {label}{f' ({kind})' if kind else ''} "
            f"{lat:.{tile.decimals}f}, {lon:.{tile.decimals}f}"
        )
        found[heading].append((order, _rank(feature.tags), label.casefold(), row))
    return (
        {
            heading: list(dict.fromkeys(row for *_key, row in sorted(rows)))
            for heading, rows in found.items()
        },
        unnamed,
    )


def _label(tags: Dict[str, Any]) -> str:
    local = _one_line(tags.get("name") or tags.get("name_int") or "")
    english = _one_line(tags.get("name:en") or tags.get("name_en") or "")
    if not english and not tags.get("name"):
        english = _one_line(tags.get("name:latin") or "")
    if english and local and english != local:
        return f"{english} / {local}"
    return english or local or _one_line(tags.get("ref") or "")


def _one_line(value: Any) -> str:
    """Archive text that cannot start a line, a heading or a list of its own."""
    return " ".join(str(value).split())[:_MAX_NAME_CHARS]


def _kind(feature: _Feature) -> str:
    tags = feature.tags
    broad, narrow = tags.get("class"), tags.get("subclass")
    if narrow in (None, "", "yes"):
        narrow = broad
    # On its own the subclass of these is an adjective: "christian", "tennis".
    if broad in _QUALIFIED_CLASSES and narrow != broad:
        narrow = f"{narrow} {broad}"
    if feature.layer == "transportation_name":
        narrow = _ROADS.get(str(narrow), narrow)
    parts = [narrow]
    if feature.layer == "aerodrome_label":
        known = broad not in (None, "", "other")
        parts = [f"{broad} airport" if known else "airport", tags.get("iata")]
    if feature.layer == "mountain_peak" and tags.get("ele") is not None:
        parts.append(f"{tags['ele']} m")
    return ", ".join(_one_line(part).replace("_", " ") for part in parts if part)


def _rank(tags: Dict[str, Any]) -> float:
    rank = tags.get("rank")
    return float(rank) if isinstance(rank, (int, float)) else math.inf


def _count_unnamed(features: List[_Feature]) -> str:
    classes: Dict[str, Counter[str]] = {}
    for feature in features:
        name = _one_line(feature.tags.get("class") or "").replace("_", " ")
        classes.setdefault(feature.layer, Counter())[name] += 1
    out = []
    for layer, counts in sorted(classes.items(), key=lambda kv: -kv[1].total()):
        common = [name for name, _count in counts.most_common(4) if name][:3]
        detail = f" ({', '.join(common)})" if common else ""
        name = _one_line(layer).replace("_", " ")
        out.append(f"{name} {counts.total():,}{detail}")
    return "; ".join(out)


def _anchor(feature: _Feature) -> Optional[Tuple[float, float]]:
    """Where to say a feature is, as fractions of the tile, or ``None``.

    Tiles repeat features from a buffer around them. A point out there belongs
    to the neighbour, which lists it. A street or an area is placed by the part
    of it that is on this tile.
    """
    extent = feature.extent
    inside = [
        (x, y)
        for x, y in _vertices(feature.geometry)
        if 0 <= x < extent and 0 <= y < extent
    ]
    if not inside:
        return None
    if feature.kind == _POINT:
        x, y = inside[0]
    elif feature.kind == _LINE:
        x, y = inside[len(inside) // 2]
    else:
        xs, ys = zip(*inside)
        x, y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    return x / extent, y / extent


# --- Mapbox Vector Tile decoding -------------------------------------------


def unpacked(content: bytes) -> bytes:
    """A tile without the compression some archives store it in."""
    if content.startswith(_GZIP_MAGIC):
        stream = zlib.decompressobj(wbits=31)
        content = stream.decompress(content, _MAX_TILE_BYTES)
        if stream.unconsumed_tail:
            raise ValueError("tile decompresses past the size cap")
    if len(content) > _MAX_TILE_BYTES:
        raise ValueError("tile is past the size cap")
    return content


def _decode_tile(
    content: bytes, layers: Optional[Container[str]] = None
) -> List[_Feature]:
    """Every feature of a tile, or only those on ``layers``."""
    content = unpacked(content)
    features: List[_Feature] = []
    tags = 0
    for number, layer in _fields(content):
        if number != 3:
            continue
        for feature in _decode_layer(_as_bytes(layer), layers):
            features.append(feature)
            tags += len(feature.tags)
            if len(features) > _MAX_FEATURES or tags > _MAX_TAGS:
                raise ValueError("tile holds too much")
    return features


def _decode_layer(data: bytes, wanted: Optional[Container[str]]) -> Iterator[_Feature]:
    name, extent = "", 4096
    keys: List[str] = []
    values: List[Any] = []
    raw_features: List[bytes] = []
    for number, value in _fields(data):
        if number == 1:
            name = _text(value)
            if wanted is not None and name not in wanted:
                return
        elif number == 2:
            raw_features.append(_as_bytes(value))
        elif number == 3:
            keys.append(_text(value))
        elif number == 4:
            values.append(_decode_value(_as_bytes(value)))
        elif number == 5:
            extent = _as_int(value)
        if max(len(raw_features), len(keys), len(values)) > _MAX_FEATURES:
            raise ValueError("tile layer holds too much")
    if extent < 1:
        raise ValueError("tile layer has no extent")
    for raw in raw_features:
        kind, tags, geometry = 0, b"", b""
        for number, value in _fields(raw):
            if number == 2:
                tags = _as_bytes(value)
            elif number == 3:
                kind = _as_int(value)
            elif number == 4:
                geometry = _as_bytes(value)
        indexes = list(_varints(tags))
        yield _Feature(
            name,
            kind,
            {keys[k]: values[v] for k, v in zip(indexes[::2], indexes[1::2])},
            geometry,
            extent,
        )


def _decode_value(data: bytes) -> Any:
    for number, value in _fields(data):
        if number == 1:
            return _text(value)
        if number == 2:
            return struct.unpack("<f", _as_bytes(value))[0]
        if number == 3:
            return struct.unpack("<d", _as_bytes(value))[0]
        if number == 6:
            return _unzigzag(_as_int(value))
        if number == 7:
            return bool(value)
        return _as_int(value)
    return None


def _vertices(geometry: bytes) -> Iterator[Tuple[int, int]]:
    """Every vertex of a feature, in tile units."""
    for _starts_path, x, y in _path_vertices(geometry):
        yield x, y


def _path_vertices(geometry: bytes) -> Iterator[Tuple[bool, int, int]]:
    """Every vertex, with whether it starts a new point, line or ring."""
    numbers = list(_varints(geometry))
    x = y = at = 0
    while at < len(numbers):
        operation, count = numbers[at] & 7, numbers[at] >> 3
        at += 1
        if operation == 7:  # ClosePath carries no coordinates
            continue
        end = at + 2 * count
        # A damaged count may promise more than there is.
        for i in range(at, min(end, len(numbers) - 1), 2):
            dx, dy = numbers[i], numbers[i + 1]
            x += (dx >> 1) ^ -(dx & 1)
            y += (dy >> 1) ^ -(dy & 1)
            yield operation == 1, x, y
        at = end


def _fields(data: bytes) -> Iterator[Tuple[int, Any]]:
    """``(field number, value)`` for each field of a protobuf message."""
    at, end = 0, len(data)
    while at < end:
        # Nearly every key and most sizes are a single byte.
        key = data[at]
        if key < 0x80:
            at += 1
        else:
            key, at = _varint(data, at)
        wire = key & 7
        if wire == 0:
            value, at = _varint(data, at)
            yield key >> 3, value
            continue
        if wire == 2:
            size = data[at]
            if size < 0x80:
                at += 1
            else:
                size, at = _varint(data, at)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError(f"unknown protobuf wire type {wire}")
        if at + size > end:
            raise ValueError("protobuf field runs past the end")
        yield key >> 3, data[at : at + size]
        at += size


def _varints(data: bytes) -> Iterator[int]:
    # Written out rather than calling ``_varint``: a map has tens of millions.
    value = shift = 0
    for byte in data:
        if byte < 0x80:
            yield value | byte << shift
            value = shift = 0
        else:
            value |= (byte & 0x7F) << shift
            shift += 7
            if shift >= 64:
                raise ValueError("protobuf varint is too long")
    if shift:
        raise ValueError("protobuf varint is cut short")


def _varint(data: bytes, at: int) -> Tuple[int, int]:
    value = shift = 0
    while shift < 64:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, at
        shift += 7
    raise ValueError("protobuf varint is too long")


def _unzigzag(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


def _as_bytes(value: Any) -> bytes:
    if not isinstance(value, bytes):
        raise ValueError("protobuf field has the wrong type")
    return value


def _as_int(value: Any) -> int:
    if not isinstance(value, int):
        raise ValueError("protobuf field has the wrong type")
    return value


def _text(value: Any) -> str:
    # One long text may stand on every feature of a tile.
    return _as_bytes(value)[:_MAX_TEXT_BYTES].decode("utf-8", errors="replace")
