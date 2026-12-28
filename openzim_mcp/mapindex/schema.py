"""SQLite schema for the map index.

``features`` has a row for each thing on the map. The other tables are ways to
reach it: ``names`` by a whole name, ``words`` by part of one, and ``tags`` by
what kind of thing it is, ordered by latitude so that a search around a point
reads a band of the map and not all of it. Positions in ``tags`` are in units of
1/100,000 degree, which is half the size and only has to be close.
"""

from __future__ import annotations

import sqlite3

# Bump when the layout or the meaning of a row changes. The reader refuses any
# other version, and the operator builds the file again.
SCHEMA_VERSION = 1
TAG_UNITS = 100_000

_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) STRICT;
CREATE TABLE features (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL,
    layer TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, rank REAL
) STRICT;
CREATE TABLE kinds (
    kind TEXT NOT NULL, tag INTEGER NOT NULL, PRIMARY KEY (kind, tag)
) STRICT, WITHOUT ROWID;
CREATE TABLE tag_names (tag TEXT PRIMARY KEY, id INTEGER NOT NULL) STRICT, WITHOUT ROWID;
"""

# Filled in the order they are found, then written sorted. Inserting straight
# into the sorted tables reads and writes all over a file larger than memory.
_STAGING = """
CREATE TEMP TABLE new_names (name TEXT, id INTEGER);
CREATE TEMP TABLE new_words (word TEXT, id INTEGER);
CREATE TEMP TABLE new_tags (tag INTEGER, lat INTEGER, lon INTEGER, id INTEGER);
"""

_SORTED = """
CREATE TABLE names (
    name TEXT NOT NULL, id INTEGER NOT NULL, PRIMARY KEY (name, id)
) STRICT, WITHOUT ROWID;
INSERT INTO names SELECT DISTINCT name, id FROM temp.new_names ORDER BY name, id;
CREATE TABLE words (
    word TEXT NOT NULL, id INTEGER NOT NULL, PRIMARY KEY (word, id)
) STRICT, WITHOUT ROWID;
INSERT INTO words SELECT DISTINCT word, id FROM temp.new_words ORDER BY word, id;
CREATE TABLE tags (
    tag INTEGER NOT NULL, lat INTEGER NOT NULL, lon INTEGER NOT NULL,
    id INTEGER NOT NULL, PRIMARY KEY (tag, lat, lon, id)
) STRICT, WITHOUT ROWID;
INSERT INTO tags
    SELECT DISTINCT tag, lat, lon, id FROM temp.new_tags ORDER BY tag, lat, lon, id;
DROP TABLE temp.new_names;
DROP TABLE temp.new_words;
DROP TABLE temp.new_tags;
"""


def create_schema(conn: sqlite3.Connection) -> None:
    """Create the tables a build writes to."""
    # Safe: a crash discards the file being built.
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.executescript(_DDL + _STAGING)


def sort_tables(conn: sqlite3.Connection) -> None:
    """Write the lookup tables once every feature has been added."""
    conn.executescript(_SORTED)
