"""Read every tile of a map once and index what it names.

The tiles of the deepest zoom name everything the map does. A shop is a point on
one tile. A street, a river or a park is cut at the edge of each tile, so its
pieces are put back together when they are on tiles that touch.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from openzim_mcp import __version__
from openzim_mcp.map_entries import (
    _MAX_ZOOM,
    _TILE_PATH_RE,
    TILE_ERRORS,
    _Feature,
    _kind,
    _label,
    _rank,
    _Tile,
    _vertices,
)
from openzim_mcp.map_questions import (
    _NAMED_LAYERS,
    CUT_LAYERS,
    _nearest_spot,
    features_of,
    fold_name,
)
from openzim_mcp.sidecar import published

from .schema import SCHEMA_VERSION, TAG_UNITS, create_schema, sort_tables

logger = logging.getLogger(__name__)

Progress = Callable[[int, int], None]
_BATCH = 50_000
_PROGRESS_REPORTS = 50
# A well-known place carries its name in a hundred languages, most the same.
_MAX_NAMES = 150
# Tiles that name nothing are mostly sea, and mostly the same few hundred bytes.
_SMALL_TILE_BYTES = 1_024
_MAX_EMPTY_TILES = 10_000
# Tiles come in the order of their paths, where column 1000 is followed by
# 10000 to 10009 and then 1001.
_OPEN_COLUMNS = 24
# Where numbers grow a digit longer, neighbours are half a map apart in that
# order: 10000 comes first, and 9999 last of all.
_LONG_BEFORE_THE_NEXT = frozenset((10, 100, 1_000, 10_000))


_ROW_BYTES = 100

# Only of interest where one stands, and then the tiles are read.
_STREET_FURNITURE = frozenset(
    "bench block bollard cycle_barrier gate kissing_gate lift_gate stile swing_gate "
    "waste_basket".split()
)


class NotAMapError(ValueError):
    """The archive holds no map."""


class TooMuchToIndexError(Exception):
    """The map holds more than its size lets one expect."""


@dataclass
class BuildStats:
    """Summary of a completed build."""

    feature_count: int
    bytes_written: int


class _Row(NamedTuple):
    label: str
    kind: str
    layer: str
    lat: float
    lon: float
    rank: Optional[float]
    names: Tuple[str, ...]
    tags: Tuple[str, ...]
    narrowest_tag: str


class _Piece(NamedTuple):
    """The part of a street on one tile, and the box it is drawn in."""

    row: _Row
    west: float
    north: float
    east: float
    south: float

    def with_line(self, feature: _Feature) -> "_Piece":
        xs, ys = zip(*_vertices(feature.geometry))
        extent = feature.extent
        return self._replace(
            west=min(self.west, min(xs) / extent),
            north=min(self.north, min(ys) / extent),
            east=max(self.east, max(xs) / extent),
            south=max(self.south, max(ys) / extent),
        )


@dataclass(eq=False)
class _Pieces:
    """One street, river or park, as far as it has been read."""

    rows: Dict[Tuple[int, int], _Piece] = field(default_factory=dict)
    last_column: int = 0

    def continues(self, x: int, y: int, piece: _Piece) -> bool:
        """Whether ``piece`` crosses into a tile this is on already.

        Being on the next tile is not enough: neighbouring villages each have a
        Church Street.
        """
        west, east = self.rows.get((x - 1, y)), self.rows.get((x + 1, y))
        north, south = self.rows.get((x, y - 1)), self.rows.get((x, y + 1))
        return bool(
            (west and piece.west <= 0 and west.east >= 1)
            or (east and piece.east >= 1 and east.west <= 0)
            or (north and piece.north <= 0 and north.south >= 1)
            or (south and piece.south >= 1 and south.north <= 0)
        )

    def may_go_on(self) -> bool:
        """Whether its next tile may still come, long after its last one."""
        return any(x in _LONG_BEFORE_THE_NEXT for x, _y in self.rows)

    def middle(self) -> _Row:
        """The piece half way along, which stands for the whole."""
        at = sorted(self.rows)
        return self.rows[at[len(at) // 2]].row


def build_map_index(
    archive_path: str,
    out_path: Optional[str] = None,
    *,
    force: bool = False,
    progress: Optional[Progress] = None,
) -> BuildStats:
    """Index the map at ``archive_path`` and write the file beside it.

    Raises ``NotAMapError``, and ``FileExistsError`` when the file is already there
    and ``force`` is not set.
    """
    from openzim_mcp.zim.maps import is_map
    from openzim_mcp.zim_operations import zim_archive

    from .reader import map_index_path_for

    # Beside the symlink's target, where the server looks for it.
    out = out_path or map_index_path_for(os.path.realpath(archive_path))
    with zim_archive(Path(archive_path)) as archive:
        if not is_map(archive):
            raise NotAMapError(f"{archive_path} is not a map")
        with published(out, force=force) as tmp_path:
            conn = sqlite3.connect(tmp_path)
            try:
                count = fill(conn, archive, progress=progress)
            finally:
                conn.close()
    return BuildStats(count, Path(out).stat().st_size)


def fill(
    conn: sqlite3.Connection,
    archive: Any,
    *,
    progress: Optional[Progress] = None,
    most_bytes: float = math.inf,
    within_s: float = math.inf,
) -> int:
    """Write the index of ``archive`` to an empty database; return its size.

    Raises ``TooMuchToIndexError`` past ``most_bytes`` of names or ``within_s``
    seconds: a small archive can unpack to a map without end.
    """
    create_schema(conn)
    size = 0
    stop_at = time.monotonic() + within_s
    writer = _Writer(conn)
    pieces = _Joiner(writer)
    for tile, features in _tiles(archive, progress, stop_at):
        pieces.at_column(tile.x)
        # A street has a piece for each of its junctions on the tile.
        cut: Dict[Tuple[str, str], _Piece] = {}
        for feature in features:
            label = _label(feature.tags)
            if not label and not _is_worth_finding(feature):
                continue
            key = (feature.layer, label)
            if key in cut:
                cut[key] = _grown(cut[key], feature)
                continue
            row = _row(tile, feature, label)
            if row is None:
                continue
            size += _ROW_BYTES + sum(map(len, row.names)) + sum(map(len, row.tags))
            if feature.layer in CUT_LAYERS:
                cut[key] = _grown(_Piece(row, 0.5, 0.5, 0.5, 0.5), feature)
            else:
                writer.add(row)
        for piece in cut.values():
            pieces.add(tile, piece)
        if size > most_bytes:
            raise TooMuchToIndexError
    pieces.finish()
    writer.finish(str(archive.uuid))
    return writer.count


def _tiles(
    archive: Any, progress: Optional[Progress], stop_at: float
) -> Iterator[Tuple[_Tile, List[_Feature]]]:
    """The tiles of the deepest zoom that name something."""
    first, last = _deepest_tiles(archive)
    total = last - first
    stride = max(500, total // _PROGRESS_REPORTS)
    empty: Set[bytes] = set()
    for done, entry_id in enumerate(range(first, last)):
        if progress is not None and done % stride == 0:
            progress(done, total)
        if time.monotonic() >= stop_at:
            raise TooMuchToIndexError
        try:
            entry = archive._get_entry_by_id(entry_id)
            if entry.is_redirect or not _TILE_PATH_RE.fullmatch(entry.path):
                continue
            content = bytes(entry.get_item().content)
        except RuntimeError as e:
            logger.debug("unreadable map entry %d: %s", entry_id, e)
            continue
        if content in empty:
            continue
        features = features_of(content, _NAMED_LAYERS)
        if features:
            z, x, y = (int(part) for part in entry.path[6:-4].split("/"))
            yield _Tile(z, x, y), features
        elif len(content) <= _SMALL_TILE_BYTES and len(empty) < _MAX_EMPTY_TILES:
            empty.add(content)
    if progress is not None:
        progress(total, total)


def _deepest_tiles(archive: Any) -> Tuple[int, int]:
    """The ids of the tiles at the deepest zoom. Entries are in path order."""

    def first_from(path: str) -> int:
        low, high = 0, archive.entry_count
        while low < high:
            middle = (low + high) // 2
            if archive._get_entry_by_id(middle).path < path:
                low = middle + 1
            else:
                high = middle
        return low

    for zoom in range(_MAX_ZOOM, -1, -1):
        # "0" is the character after "/".
        first, last = first_from(f"tiles/{zoom}/"), first_from(f"tiles/{zoom}0")
        if first < last:
            return first, last
    return 0, 0


def _is_worth_finding(feature: _Feature) -> bool:
    """Whether to keep something that has no name."""
    return (
        feature.layer == "poi" and feature.tags.get("subclass") not in _STREET_FURNITURE
    )


def _grown(piece: _Piece, feature: _Feature) -> _Piece:
    try:
        return piece.with_line(feature)
    except TILE_ERRORS as e:
        logger.debug("unreadable map feature: %s", e)
        return piece


def _row(tile: _Tile, feature: _Feature, label: str) -> Optional[_Row]:
    """A feature as the index keeps it, or ``None`` when it is not on the tile."""
    extent = feature.extent
    try:
        spot = _nearest_spot(feature, extent / 2, extent / 2)
        if spot is None or not (0 <= spot[0] <= extent and 0 <= spot[1] <= extent):
            return None
        lat, lon = tile.position(spot[0] / extent, spot[1] / extent)
        rank = _rank(feature.tags)
    except TILE_ERRORS as e:
        logger.debug("unreadable map feature: %s", e)
        return None
    values = [v for k, v in feature.tags.items() if k.startswith("name")]
    values.append(feature.tags.get("ref"))
    distinct = dict.fromkeys(v[:200] for v in values if isinstance(v, str))
    names = dict.fromkeys(_folded(value) for value in list(distinct)[:_MAX_NAMES])
    names.pop("", None)
    kind = _kind(feature)
    tags = {f"@{feature.layer}"} if label else set()
    narrowest = ""
    for tag in ("class", "subclass"):
        # A pitch for several sports lists them: "soccer;lacrosse".
        parts = [p for p in str(feature.tags.get(tag) or "")[:200].split(";") if p]
        tags.update(parts)
        narrowest = parts[0] if parts else narrowest
    return _Row(
        label,
        kind,
        feature.layer,
        lat,
        (lon + 180) % 360 - 180,
        None if rank == float("inf") else rank,
        tuple(names),
        tuple(tags),
        narrowest,
    )


def plain_kind(kind: str) -> str:
    """A kind without what only this one has: "peak, 253 m" is a peak."""
    return fold_name(kind.split(",")[0])


# The same few names are on a street's every tile.
_folded = lru_cache(maxsize=20_000)(fold_name)


class _Writer:
    """Add rows to the database in batches."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._rows: List[_Row] = []
        self._kinds: Set[Tuple[str, int]] = set()
        self._tags: Dict[str, int] = {}
        self.count = 0

    def add(self, row: _Row) -> None:
        self._rows.append(row)
        if len(self._rows) >= _BATCH:
            self._flush()

    def _flush(self) -> None:
        rows = list(enumerate(self._rows, start=self.count + 1))
        self._conn.executemany(
            "INSERT INTO features VALUES (?,?,?,?,?,?,?)",
            [(i, *row[:6]) for i, row in rows],
        )
        self._conn.executemany(
            "INSERT INTO new_names VALUES (?,?)",
            [(name, i) for i, row in rows for name in row.names],
        )
        self._conn.executemany(
            "INSERT INTO new_words VALUES (?,?)",
            [
                (word, i)
                for i, row in rows
                for word in {word for name in row.names for word in name.split()}
            ],
        )
        self._conn.executemany(
            "INSERT INTO new_tags VALUES (?,?,?,?)",
            [
                (
                    self._tags.setdefault(tag, len(self._tags)),
                    round(row.lat * TAG_UNITS),
                    round(row.lon * TAG_UNITS),
                    i,
                )
                for i, row in rows
                for tag in row.tags
            ],
        )
        self._kinds.update(
            (plain_kind(row.kind), self._tags[row.narrowest_tag])
            for _i, row in rows
            if row.narrowest_tag
        )
        self.count += len(rows)
        self._rows.clear()

    def finish(self, archive_uuid: str) -> None:
        self._flush()
        self._conn.executemany("INSERT INTO kinds VALUES (?,?)", sorted(self._kinds))
        self._conn.executemany(
            "INSERT INTO tag_names VALUES (?,?)", sorted(self._tags.items())
        )
        self._conn.executemany(
            "INSERT INTO meta VALUES (?,?)",
            [
                ("schema_version", str(SCHEMA_VERSION)),
                ("archive_uuid", archive_uuid),
                ("built_at", datetime.now(timezone.utc).isoformat()),
                ("builder_version", __version__),
                ("feature_count", str(self.count)),
            ],
        )
        self._conn.commit()
        sort_tables(self._conn)
        self._conn.commit()


class _Joiner:
    """Put the pieces of a street back together as its tiles go by."""

    def __init__(self, writer: _Writer) -> None:
        self._writer = writer
        self._open: Dict[Tuple[str, str], List[_Pieces]] = {}
        self._columns: OrderedDict[int, Set[Tuple[str, str]]] = OrderedDict()

    def at_column(self, x: int) -> None:
        """Note the column being read, and write what ended long before it."""
        if x in self._columns:
            return
        self._columns[x] = set()
        if len(self._columns) > _OPEN_COLUMNS:
            column, keys = self._columns.popitem(last=False)
            for key in keys:
                self._close(key, column)

    def add(self, tile: _Tile, piece: _Piece) -> None:
        key = (piece.row.layer, piece.row.label)
        known = self._open.setdefault(key, [])
        joined = _Pieces()
        apart = []
        for pieces in known:
            if pieces.continues(tile.x, tile.y, piece):
                joined.rows.update(pieces.rows)
            else:
                apart.append(pieces)
        joined.rows[tile.x, tile.y] = piece
        joined.last_column = tile.x
        self._open[key] = [*apart, joined]
        self._columns[tile.x].add(key)

    def _close(self, key: Tuple[str, str], column: int) -> None:
        still_open = []
        for pieces in self._open.pop(key, []):
            if pieces.last_column == column and not pieces.may_go_on():
                self._writer.add(pieces.middle())
            else:
                still_open.append(pieces)
        if still_open:
            self._open[key] = still_open

    def finish(self) -> None:
        for known in self._open.values():
            for pieces in known:
                self._writer.add(pieces.middle())
        self._open.clear()
