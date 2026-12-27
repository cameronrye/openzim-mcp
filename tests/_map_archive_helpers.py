"""Build small map archives shaped like the ones Kiwix publishes.

``maps2zim`` writes OpenMapTiles vector tiles at ``tiles/{z}/{x}/{y}.pbf`` and
one ``search/<place>`` page per named place, and turns the full-text index off.
StreetZim keeps the tile layout, indexes text, and names features differently.
The two HTML templates below copy its output (openzim/maps v0.2.1), so the tests
read what a published archive holds. The tile encoder is written from the Mapbox
Vector Tile 2.1 spec and shares no code with the decoder under test.
"""

from __future__ import annotations

import math
import struct
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from libzim.writer import Creator, Hint, Item, StringProvider

TILE_MIME = "application/x-protobuf"
EXTENT = 4096
POINT, LINE, POLYGON = 1, 2, 3

Pixel = Tuple[int, int]
Feature = Tuple[int, Sequence[Pixel], Dict[str, Any]]


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field(number: int, payload: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def _uint(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _zigzag(value: int) -> int:
    return value * 2 if value >= 0 else -value * 2 - 1


def _value(value: Any) -> bytes:
    if isinstance(value, bool):
        return _uint(7, int(value))
    if isinstance(value, int):
        return _uint(6, _zigzag(value))
    if isinstance(value, float):
        return _varint(3 << 3 | 1) + struct.pack("<d", value)
    return _field(1, str(value).encode("utf-8"))


def _geometry(points: Sequence[Pixel]) -> bytes:
    commands: List[int] = []
    x = y = 0
    for index, (px, py) in enumerate(points):
        if index == 0:
            commands.append(1 << 3 | 1)  # MoveTo, once
        elif index == 1:
            commands.append((len(points) - 1) << 3 | 2)  # LineTo, the rest
        commands += [_zigzag(px - x), _zigzag(py - y)]
        x, y = px, py
    return b"".join(_varint(c) for c in commands)


def layer(name: str, features: Iterable[Feature]) -> bytes:
    """Encode one tile layer from ``(geometry type, pixels, tags)`` rows."""
    keys: List[str] = []
    values: List[bytes] = []
    body = _field(1, name.encode())
    for kind, points, tags in features:
        packed = b""
        for key, value in tags.items():
            encoded = _value(value)
            if key not in keys:
                keys.append(key)
            if encoded not in values:
                values.append(encoded)
            packed += _varint(keys.index(key)) + _varint(values.index(encoded))
        body += _field(
            2, _field(2, packed) + _uint(3, kind) + _field(4, _geometry(points))
        )
    body += b"".join(_field(3, key.encode()) for key in keys)
    body += b"".join(_field(4, value) for value in values)
    return _field(3, body + _uint(5, EXTENT) + _uint(15, 2))


def pixel(z: int, x: int, y: int, lat: float, lon: float) -> Pixel:
    """Where ``lat``/``lon`` falls inside tile ``z/x/y`` (Web Mercator)."""
    n = 2**z
    mercator = math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    return (
        round(((lon + 180) / 360 * n - x) * EXTENT),
        round(((1 - mercator / math.pi) / 2 * n - y) * EXTENT),
    )


def tile_of(z: int, lat: float, lon: float) -> Tuple[int, int, int]:
    """The tile at zoom ``z`` that a position falls on."""
    x, y = pixel(z, 0, 0, lat, lon)
    return z, x // EXTENT, y // EXTENT


def point_tiles(
    layers: Dict[str, List[Tuple[float, float, Dict[str, Any]]]], z: int
) -> Iterator[Tuple[str, str, str, bytes]]:
    """Tile rows at zoom ``z`` holding each point on the tile it falls in."""
    by_tile: Dict[Tuple[int, int, int], Dict[str, List[Feature]]] = {}
    for name, points in layers.items():
        for lat, lon, tags in points:
            tile = tile_of(z, lat, lon)
            by_tile.setdefault(tile, {}).setdefault(name, []).append(
                (POINT, [pixel(*tile, lat, lon)], tags)
            )
    yield from tile_rows(by_tile)


def tile_rows(
    by_tile: Dict[Tuple[int, int, int], Dict[str, List[Feature]]],
) -> Iterator[Tuple[str, str, str, bytes]]:
    """Archive rows for tiles given as ``{(z, x, y): {layer: features}}``."""
    for (z, x, y), found in by_tile.items():
        path = f"tiles/{z}/{x}/{y}.pbf"
        body = b"".join(layer(name, features) for name, features in found.items())
        yield path, path, TILE_MIME, body


def add_line(
    by_tile: Dict[Tuple[int, int, int], Dict[str, List[Feature]]],
    name: str,
    points: Sequence[Tuple[float, float]],
    tags: Dict[str, Any],
    z: int = 14,
) -> None:
    """Draw a line on every tile it comes near, as a tile builder does."""
    n = 2**z
    drawn = [pixel(z, 0, 0, lat, lon) for lat, lon in points]
    tiles = set()
    for (ax, ay), (bx, by) in zip(drawn, drawn[1:]):
        steps = max(abs(bx - ax), abs(by - ay)) // 64 + 1
        for step in range(steps + 1):
            px, py = ax + (bx - ax) * step // steps, ay + (by - ay) * step // steps
            # A tile also holds what is just past its edge.
            for dx, dy in ((0, 0), (64, 0), (-64, 0), (0, 64), (0, -64)):
                tiles.add(((px + dx) // EXTENT, (py + dy) // EXTENT))
    for x, y in tiles:
        local = [(px - x * EXTENT, py - y * EXTENT) for px, py in drawn]
        by_tile.setdefault((z, x % n, y), {}).setdefault(name, []).append(
            (LINE, local, tags)
        )


def place_page(label: str, lat: float, lon: float, zoom: int = 6) -> str:
    """The redirect page maps2zim writes for one place."""
    url = f"../index.html#lat={lat}&lon={lon}&zoom={zoom}"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>{label}</title>
    <meta charset="utf-8">
    <link rel="icon" type="image/x-icon" href="../favicon.ico" />
    <meta http-equiv="refresh" content="0;URL='{url}'" />
    <link rel="stylesheet" href="../assets/styles.css">
</head>
<body>
    <div class="container">
        <div class="icon">🗺️</div>
        <h1>Opening Map</h1>
        <div class="subtitle">Navigating to your location...</div>
        <div class="location">{label}</div>
        <div class="spinner"></div>
        <div class="fallback">
            If you're not redirected, <a href="{url}">click here to open the map</a>
        </div>
    </div>
</body>
</html>"""


def disambiguation_page(name: str, places: Sequence[Tuple[str, float, float]]) -> str:
    """The page maps2zim writes when several places share one name."""
    links = "\n".join(
        f'<a href="../index.html#lat={lat}&lon={lon}&zoom=10" class="place-item"> '
        f'<div class="place-label">{label}</div> '
        f'<div class="place-coords">Lat: {lat:.2f}, Lon: {lon:.2f}</div> </a>'
        for label, lat, lon in places
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><title>{name} - Disambiguation</title></head>
<body>
    <div class="container">
        <div class="header">
            <div class="icon">🌍</div>
            <h1>{name}</h1>
            <div class="subtitle">Disambiguation</div>
            <div class="description">
                This place name refers to <span class="count">{len(places)}</span>
                different locations.
            </div>
        </div>
        <div class="places-list">
{links}
        </div>
    </div>
</body>
</html>"""


def streetzim_page(name: str, kind: str, lat: float, lon: float) -> str:
    """The page StreetZim writes for one named place (v1.0, trimmed of CSS)."""
    return (
        f'<!DOCTYPE html><html lang="en"><head><title>{name}</title></head>'
        f'<body data-type="place"><h1>{name}</h1><p class="kind">{kind}</p>'
        f'<div class="cta"><a class="primary" href="../index.html#dest={lat},{lon}'
        f'&label={name}">Directions to here</a><a href="../index.html#map=14/{lat}/'
        f'{lon}">View on map</a></div><p class="coords">{lat:.5f}, {lon:.5f}</p>'
        "</body></html>"
    )


class _Item(Item):
    def __init__(self, path: str, title: str, mime: str, content: Any) -> None:
        super().__init__()
        self._row = (path, title, mime, content)

    def get_path(self) -> str:
        return self._row[0]

    def get_title(self) -> str:
        return self._row[1]

    def get_mimetype(self) -> str:
        return self._row[2]

    def get_contentprovider(self) -> StringProvider:
        return StringProvider(self._row[3])

    def get_hints(self) -> Dict[Hint, bool]:
        return {Hint.FRONT_ARTICLE: self._row[2] == "text/html"}


def write_zim(
    path: Path,
    rows: Iterable[Tuple[str, str, str, Any]],
    *,
    indexed: bool = False,
    metadata: Optional[Dict[str, str]] = None,
) -> Path:
    """Write ``(path, title, mime, content)`` rows; unindexed like maps2zim."""
    with Creator(path).config_indexing(indexed, "eng") as creator:
        for row in rows:
            creator.add_item(_Item(*row))
        for name, value in (metadata or {}).items():
            creator.add_metadata(name, value)
        creator.set_mainpath("index.html")
    return path
