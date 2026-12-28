"""Which index a map question gets, and who builds it (#524).

A small map is indexed in memory when it is first asked about. That takes from
one to twenty seconds, so it runs beside the question and is shared by all of
them.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, List

import pytest
from libzim.reader import Archive

from openzim_mcp.bundle import holding_stat_token
from openzim_mcp.mapindex import reader, registry
from openzim_mcp.mapindex.builder import build_map_index
from openzim_mcp.mapindex.reader import MapIndex
from openzim_mcp.mapindex.registry import MapIndexes
from tests._map_archive_helpers import point_tiles, write_zim


def _write_map(path: Path, name: str = "Valletta") -> Path:
    town = (35.89833, 14.5125, {"name": name, "class": "city"})
    rows: List[Any] = [("index.html", "Map", "text/html", "<p>map</p>")]
    for zoom in (0, 14):
        rows += point_tiles({"place": [town]}, zoom)
    return write_zim(path, rows)


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    return _write_map(tmp_path / "map.zim")


@pytest.fixture
def indexes() -> MapIndexes:
    return MapIndexes()


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Every in-memory build that was started."""
    started: List[Any] = []
    real = MapIndex.in_memory

    def counted(archive: Any) -> MapIndex:
        started.append(archive)
        return real(archive)

    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(counted))
    return started


def test_a_small_map_is_indexed_when_first_asked_about(
    archive: Path, indexes: MapIndexes, builds: List[Any]
) -> None:
    for _ in range(3):
        found = indexes.get(Archive(archive), archive)
        assert found.status == "ready"
        assert found.map_index is not None
        assert [f.label for f in found.map_index.named("valletta")] == ["Valletta"]
    assert len(builds) == 1


def test_questions_asked_together_share_one_build(
    archive: Path, indexes: MapIndexes, builds: List[Any]
) -> None:
    together = threading.Barrier(8)

    def ask(_n: int) -> Any:
        opened = Archive(archive)
        together.wait()
        return indexes.get(opened, archive).map_index

    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(ask, range(8)))
    assert len(builds) == 1
    assert found[0] is not None
    assert all(index is found[0] for index in found)


def test_a_built_file_is_used_and_nothing_is_built(
    archive: Path, indexes: MapIndexes, builds: List[Any]
) -> None:
    build_map_index(str(archive))
    found = indexes.get(Archive(archive), archive)
    assert found.status == "ready"
    assert found.map_index is not None
    assert builds == []


def test_a_file_built_while_the_server_runs_is_picked_up(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
    assert indexes.get(Archive(archive), archive).status == "too_large"
    build_map_index(str(archive))
    assert indexes.get(Archive(archive), archive).status == "ready"


def test_a_large_map_is_left_alone(
    archive: Path,
    indexes: MapIndexes,
    builds: List[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "AUTO_INDEX_MAX_BYTES", 10)
    assert indexes.get(Archive(archive), archive) == (None, "too_large")
    assert builds == []


def test_a_slow_build_does_not_hold_the_question_up(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch
) -> None:
    go = threading.Event()
    real = MapIndex.in_memory

    def slow(archive: Any) -> MapIndex:
        go.wait(10)
        return real(archive)

    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(slow))
    monkeypatch.setattr(registry, "MAX_WAIT_S", 0.01)
    assert indexes.get(Archive(archive), archive) == (None, "building")
    go.set()
    monkeypatch.setattr(registry, "MAX_WAIT_S", 10)
    monkeypatch.setattr(registry, "SAME_QUESTION_S", 0.0)
    assert indexes.get(Archive(archive), archive).status == "ready"


def test_a_caller_may_take_only_what_is_there(
    archive: Path, indexes: MapIndexes, builds: List[Any]
) -> None:
    assert indexes.get(Archive(archive), archive, start=False) == (None, "none")
    assert builds == []
    indexes.get(Archive(archive), archive)
    assert indexes.get(Archive(archive), archive, start=False).status == "ready"


def test_a_replaced_archive_gets_a_new_index(
    archive: Path, indexes: MapIndexes, tmp_path: Path
) -> None:
    indexes.get(Archive(archive), archive)
    other = _write_map(tmp_path / "other.zim", "Mdina")
    os.replace(other, archive)
    found = indexes.get(Archive(archive), archive).map_index
    assert found is not None
    assert [f.label for f in found.named("mdina")] == ["Mdina"]
    assert found.named("valletta") == []


def test_one_question_waits_once(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an answer it goes on as a search, which asks for the index again."""
    done = threading.Event()
    waits: List[float] = []

    def slow(_archive: Any) -> None:
        done.wait(10)

    def waiting(builds: Any, patience: float) -> None:
        waits.append(patience)

    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(slow))
    monkeypatch.setattr(registry, "wait", waiting)
    for _ in range(3):
        assert indexes.get(Archive(archive), archive) == (None, "building")
    assert waits == [registry.MAX_WAIT_S, 0, 0]
    monkeypatch.setattr(registry, "SAME_QUESTION_S", 0.0)
    indexes.get(Archive(archive), archive)
    assert waits[-1] == registry.MAX_WAIT_S
    done.set()


def test_the_next_question_waits_as_well(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever only took a look did not wait, and another map has its own wait."""
    go = threading.Event()
    real = MapIndex.in_memory

    def slow(archive: Any) -> MapIndex:
        go.wait(10)
        return real(archive)

    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(slow))
    monkeypatch.setattr(registry, "MAX_WAIT_S", 0.01)
    assert indexes.get(Archive(archive), archive).status == "building"
    other = _write_map(archive.parent / "other.zim")
    monkeypatch.setattr(registry, "SAME_QUESTION_S", 60.0)
    monkeypatch.setattr(registry, "MAX_WAIT_S", 10)
    threading.Timer(0.2, go.set).start()
    assert indexes.get(Archive(other), other).status == "ready"


def test_a_look_is_no_wait(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: List[float] = []
    go = threading.Event()
    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(lambda _a: go.wait(10)))
    monkeypatch.setattr(registry, "MAX_WAIT_S", 0)
    monkeypatch.setattr(registry, "SAME_QUESTION_S", 0.0)
    indexes.get(Archive(archive), archive)
    monkeypatch.setattr(registry, "SAME_QUESTION_S", 60.0)
    monkeypatch.setattr(registry, "MAX_WAIT_S", 7)
    indexes._gave_up.clear()
    monkeypatch.setattr(registry, "wait", lambda _builds, most: waits.append(most))
    indexes.get(Archive(archive), archive, start=False)
    indexes.get(Archive(archive), archive)
    assert waits == [0, 7]
    go.set()


def test_a_build_that_fails_is_not_tried_on_every_question(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: List[int] = []

    def fail(_archive: Any) -> MapIndex:
        tries.append(1)
        raise MemoryError

    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(fail))
    for _ in range(3):
        assert indexes.get(Archive(archive), archive) == (None, "failed")
    assert len(tries) == 1
    # A search of every archive does not wait for one, and has nothing to say.
    assert indexes.get(Archive(archive), archive, start=False) == (None, "none")
    # Later there may be room for it.
    monkeypatch.setattr(registry, "RETRY_AFTER_S", 0.0)
    assert indexes.get(Archive(archive), archive) == (None, "failed")
    assert len(tries) == 2


def test_only_the_last_few_maps_are_kept(
    indexes: MapIndexes, builds: List[Any], tmp_path: Path
) -> None:
    maps = [
        _write_map(tmp_path / f"map{n}.zim", f"Town {n}")
        for n in range(registry.MAX_KEPT + 1)
    ]
    held = indexes.get(Archive(maps[0]), maps[0]).map_index
    for path in maps[1:]:
        indexes.get(Archive(path), path)
    # A question still using the dropped one finishes with it.
    assert held is not None
    assert [f.label for f in held.named("town 0")] == ["Town 0"]
    indexes.get(Archive(maps[-1]), maps[-1])
    assert len(builds) == len(maps)
    indexes.get(Archive(maps[0]), maps[0])
    assert len(builds) == len(maps) + 1


def test_an_index_still_being_made_is_not_dropped(
    indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(registry, "MAX_KEPT", 1)
    monkeypatch.setattr(registry, "MAX_WAIT_S", 0)
    go_on = threading.Event()
    started: List[Any] = []
    real = MapIndex.in_memory

    def slow(archive: Any) -> MapIndex:
        started.append(archive)
        assert go_on.wait(30)
        return real(archive)

    monkeypatch.setattr(MapIndex, "in_memory", staticmethod(slow))
    first, second = (_write_map(tmp_path / f"map{n}.zim") for n in range(2))
    for path in (first, second):
        assert indexes.get(Archive(path), path).status == "building"
    go_on.set()
    monkeypatch.setattr(registry, "MAX_WAIT_S", 30)
    monkeypatch.setattr(registry, "SAME_QUESTION_S", 0.0)
    assert indexes.get(Archive(second), second).status == "ready"
    assert indexes.get(Archive(first), first).status == "ready"
    assert len(started) == 2


def test_an_index_is_filed_under_the_revision_that_was_read(tmp_path: Path) -> None:
    # The file is replaced after it was opened and before its index is made.
    zim = _write_map(tmp_path / "map.zim")
    archive = Archive(zim)
    with holding_stat_token(zim, "old"):
        old = MapIndexes()
        old.get(archive, zim)
        assert old.get(archive, zim, start=False).status == "ready"
    assert old.get(archive, zim, start=False).status == "none"


@pytest.mark.parametrize("limit", ["MAX_MEMORY_BYTES", "MAX_BUILD_S"])
def test_a_small_archive_with_an_endless_map_is_given_up_on(
    archive: Path, indexes: MapIndexes, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(reader, limit, 0)
    if limit == "MAX_BUILD_S":
        # Time also passes on tiles that name nothing.
        archive = write_zim(
            archive.parent / "sea.zim",
            [
                (f"tiles/{at}.pbf", at, "application/x-protobuf", b"")
                for at in ("0/0/0", "14/1/1")
            ],
        )
    assert indexes.get(Archive(archive), archive).status == "too_large"
    # Whoever runs the server may still build it.
    build_map_index(str(archive))
    assert indexes.get(Archive(archive), archive).status == "ready"
