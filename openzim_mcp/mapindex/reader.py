"""Look things up in the index of a map.

Every lookup answers with an empty list when the file turns out to be damaged:
the caller still has the tiles. The SQL is put together from fixed text only, and
every value is bound.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from openzim_mcp.map_questions import _Wanted, fold_name, metres, singular
from openzim_mcp.sidecar import open_read_only

from .builder import fill, plain_kind
from .schema import SCHEMA_VERSION, TAG_UNITS

logger = logging.getLogger(__name__)

_MAX_FOUND = 200
_MAX_WORDS = 12
_MAX_WORD_CHARS = 100
# What an index made while answering may take. The largest map that gets one
# names some 100 MB of things, and is read in 20 seconds.
MAX_MEMORY_BYTES = 500_000_000
MAX_BUILD_S = 600.0
# How far to look, a step at a time; past the last, all of the map.
_REACHES_M = (10_000.0, 40_000.0, 160_000.0, 640_000.0)
_METRES_PER_DEGREE = 111_195.0
_TOWN_REACH_M = 50_000.0
# What to list when no kind is asked for.
_LANDMARK_LAYERS = ("place", "poi", "park", "mountain_peak", "aerodrome_label")
_COLUMNS = "f.label, f.kind, f.layer, f.lat, f.lon, f.rank"


class IndexedFeature(NamedTuple):
    """One thing on the map."""

    label: str
    kind: str
    layer: str
    lat: float
    lon: float
    rank: Optional[float]


def map_index_path_for(archive_path: str | Path) -> str:
    """The file built for an archive: ``<archive>.zim.mapindex.sqlite``."""
    return f"{archive_path}.mapindex.sqlite"


def read_index_meta(archive_path: str) -> Optional[Dict[str, str]]:
    """What the built file says of itself, usable or not; ``None`` without one."""
    opened = open_read_only(map_index_path_for(archive_path))
    if opened is None:
        return None
    conn, meta = opened
    conn.close()
    return meta


class MapIndex:
    """An index in memory or in a file. Threads may share one."""

    def __init__(self, conn: sqlite3.Connection, feature_count: int) -> None:
        """Use ``open_for`` or ``in_memory``."""
        self._conn = conn
        self._lock = threading.Lock()
        # Whoever uses it last closes it, which no one of them can know.
        weakref.finalize(self, conn.close)
        self.feature_count = feature_count

    @classmethod
    def open_for(
        cls, archive_path: str | Path, *, live_archive_uuid: str
    ) -> Optional["MapIndex"]:
        """The file built for this very archive, or ``None``."""
        opened = open_read_only(map_index_path_for(archive_path))
        if opened is None:
            return None
        conn, meta = opened
        count = meta.get("feature_count", "")
        if (
            meta.get("schema_version") != str(SCHEMA_VERSION)
            or meta.get("archive_uuid") != live_archive_uuid
            or not (count.isdecimal() and len(count) < 16)
        ):
            conn.close()
            return None
        return cls(conn, int(count))

    @classmethod
    def in_memory(cls, archive: Any) -> "MapIndex":
        """Read the whole map now. Takes seconds on a small country.

        Raises ``TooMuchToIndexError`` for one that would never end.
        """
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            count = fill(
                conn, archive, most_bytes=MAX_MEMORY_BYTES, within_s=MAX_BUILD_S
            )
            return cls(conn, count)
        except BaseException:
            conn.close()
            raise

    def close(self) -> None:
        """Close the database."""
        with self._lock:
            self._conn.close()

    def named(
        self,
        name: str,
        *,
        limit: int = _MAX_FOUND,
        near: Optional[Tuple[float, float]] = None,
        parts_too: bool = False,
        whole: bool = False,
    ) -> List[IndexedFeature]:
        """What is called ``name``, towns first, or the nearest to a point.

        Part of a name counts when nothing has the whole of it, or after what
        has with ``parts_too``, but never with ``whole``. The last word may be
        unfinished when nothing has it as it stands.
        """
        folded = fold_name(name[:1_000])
        words = list(dict.fromkeys(folded.split()))
        if (
            not words
            or len(words) > _MAX_WORDS
            or max(map(len, words)) > (_MAX_WORD_CHARS)
        ):
            return []
        order, at = "f.layer != 'place', f.rank IS NULL, f.rank", []
        if near is not None:
            # Close enough to tell which come first, and no map crosses a pole.
            narrow = math.cos(math.radians(near[0])) ** 2
            order = "(f.lat - ?) * (f.lat - ?) + (f.lon - ?) * (f.lon - ?) * ?"
            at = [near[0], near[0], near[1], near[1], narrow]
        kept: Dict[int, IndexedFeature] = {}
        for level, (ids, values) in enumerate(
            (
                ("SELECT id FROM names WHERE name = ?", [folded]),
                _with_words(words, unfinished=False),
                _with_words(words, unfinished=True),
            )
        ):
            if (kept and not (parts_too and level == 1)) or (whole and level):
                break
            found = self._features(
                f"SELECT f.id, {_COLUMNS} FROM features f "  # nosec B608
                f"WHERE f.id IN ({ids}) "
                f"ORDER BY {order}, length(f.label), f.id LIMIT ?",
                [*values, *at, limit],
            )
            for id_, feature in found:
                kept.setdefault(id_, feature)
        return list(kept.values())[:limit]

    def nearest(
        self, lat: float, lon: float, wanted: _Wanted, *, limit: int
    ) -> List[IndexedFeature]:
        """The nearest things of a kind, from anywhere on the map."""
        tags = self._tags_for(wanted)
        named: List[str] = []
        values: List[Any] = []
        if wanted.name:
            # "McDonalds" is one of a kind, and "Italian restaurants" are several.
            for name in dict.fromkeys((wanted.name, singular(wanted.name))):
                ids, more = _with_words(name.split()[:_MAX_WORDS], unfinished=False)
                named.append(f"SELECT id FROM ({ids})")  # nosec B608
                values += more

        def is_wanted(feature: IndexedFeature) -> bool:
            kind = plain_kind(feature.kind)
            if wanted.name:
                return wanted.is_listed_as(kind)
            return kind.replace(" ", "_") not in wanted.without

        return self._around(
            (lat, lon), tags, (" UNION ".join(named), values), is_wanted, limit
        )

    def town_near(self, lat: float, lon: float) -> str:
        """The name of the nearest town, to tell one High Street from another."""
        towns = self._around(
            (lat, lon),
            self._tag_ids(["city", "town", "village"]),
            ("", []),
            lambda feature: feature.layer == "place",
            1,
            reaches=(10_000.0, _TOWN_REACH_M),
        )
        return towns[0].label if towns else ""

    def _tags_for(self, wanted: _Wanted) -> List[int]:
        """The ids of the tags that a question asks for."""
        if wanted.name:
            # A kind may be asked for as it is listed: "jewelry shops".
            return [
                tag
                for kind, tag in self._rows("SELECT kind, tag FROM kinds", [])
                if isinstance(kind, str) and wanted.is_listed_as(kind)
            ]
        names = [*wanted.tags, *(f"@{layer}" for layer in wanted.layers)]
        return self._tag_ids(names or [f"@{layer}" for layer in _LANDMARK_LAYERS])

    def _tag_ids(self, names: Sequence[str]) -> List[int]:
        marks = ",".join("?" * len(names))
        rows = self._rows(
            f"SELECT id FROM tag_names WHERE tag IN ({marks})", names  # nosec B608
        )
        return [tag for (tag,) in rows]

    def _around(
        self,
        origin: Tuple[float, float],
        tags: Sequence[int],
        named: Tuple[str, List[Any]],
        is_wanted: Callable[[IndexedFeature], bool],
        limit: int,
        reaches: Sequence[float] = (*_REACHES_M, math.inf),
    ) -> List[IndexedFeature]:
        """The nearest of the ``named`` and of those with one of ``tags``.

        ``is_wanted`` settles what a tag alone does not.
        """
        found: List[Tuple[float, IndexedFeature]] = []
        for reach in reaches:
            features: Dict[int, IndexedFeature] = {}
            for tag in tags:
                box, values = _box("t", origin, reach, TAG_UNITS)
                for id_, feature in self._features(
                    f"SELECT f.id, {_COLUMNS} FROM tags t "  # nosec B608
                    f"JOIN features f ON f.id = t.id WHERE t.tag = ? AND {box}",
                    [tag, *values],
                ):
                    if is_wanted(feature):
                        features[id_] = feature
            if named[0]:
                box, values = _box("f", origin, reach)
                features.update(
                    self._features(
                        f"SELECT f.id, {_COLUMNS} FROM features f "  # nosec B608
                        f"WHERE f.id IN ({named[0]}) AND {box}",
                        [*named[1], *values],
                    )
                )
            found = [
                (distance, feature)
                for feature in features.values()
                if (distance := metres(origin, (feature.lat, feature.lon))) <= reach
            ]
            if len(found) >= limit:
                break
        found.sort(key=lambda pair: (pair[0], pair[1].label))
        return [feature for _distance, feature in found[:limit]]

    def _features(
        self, sql: str, values: Sequence[Any]
    ) -> List[Tuple[int, IndexedFeature]]:
        """Features by id, without any that a damaged file makes no sense of."""
        found = []
        for id_, *row in self._rows(sql, values):
            feature = IndexedFeature(*row)
            if _makes_sense(feature):
                found.append((id_, feature))
        return found

    def _rows(self, sql: str, values: Sequence[Any]) -> List[Tuple[Any, ...]]:
        try:
            with self._lock:
                return self._conn.execute(sql, values).fetchall()
        except sqlite3.Error as e:
            logger.warning("map index could not be read: %s", e)
            return []


def _makes_sense(feature: IndexedFeature) -> bool:
    label, kind, layer, lat, lon, rank = feature
    return (
        isinstance(label, str)
        and isinstance(kind, str)
        and isinstance(layer, str)
        and isinstance(lat, (int, float))
        and isinstance(lon, (int, float))
        and -90 <= lat <= 90
        and -180 <= lon <= 180
        and (rank is None or isinstance(rank, (int, float)))
    )


def _with_words(words: Sequence[str], *, unfinished: bool) -> Tuple[str, List[Any]]:
    """SQL for the ids that have every word, and the values it takes."""
    parts = ["SELECT id FROM words WHERE word = ?"] * len(words)
    values: List[Any] = list(words)
    if unfinished:
        parts[-1] = "SELECT id FROM words WHERE word >= ? AND word < ?"
        values.append(words[-1] + chr(0x10FFFF))
    return " INTERSECT ".join(parts), values


def _box(
    table: str, origin: Tuple[float, float], reach: float, units: float = 1.0
) -> Tuple[str, List[Any]]:
    """SQL for the part of the map within ``reach`` metres of a point."""
    lat, lon = origin
    if math.isinf(reach):
        return "1", []
    high = reach / _METRES_PER_DEGREE
    sql, values = f"{table}.lat BETWEEN ? AND ?", [
        (lat - high) * units,
        (lat + high) * units,
    ]
    widest = math.cos(math.radians(min(89.0, abs(lat) + high)))
    wide = high / widest
    if wide >= 180:
        return sql, values
    west, east = lon - wide, lon + wide
    spans = [(west, east)]
    if west < -180:
        spans = [(west + 360, 180.0), (-180.0, east)]
    elif east > 180:
        spans = [(west, 180.0), (-180.0, east - 360)]
    either = " OR ".join([f"{table}.lon BETWEEN ? AND ?"] * len(spans))
    return f"{sql} AND ({either})", [
        *values,
        *(v * units for span in spans for v in span),
    ]
