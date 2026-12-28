"""``openzim-mcp build map-index`` and what ``zim_health`` says of its file (#524)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict

import pytest

from openzim_mcp.cli.build import build_main
from openzim_mcp.mapindex.reader import map_index_path_for
from tests._map_archive_helpers import point_tiles, write_zim
from tests.conftest_v2_fixtures import make_zim_ops

INDEX_PAGE = ("index.html", "Map", "text/html", "<p>map</p>")


def _write_map(path: Path) -> Path:
    town = (35.89833, 14.5125, {"name": "Valletta", "class": "city"})
    return write_zim(
        path,
        [
            INDEX_PAGE,
            *point_tiles({"place": [town]}, 0),
            *point_tiles({"place": [town]}, 14),
        ],
    )


class TestBuildCommand:
    def test_it_writes_the_index_beside_the_archive(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        archive = _write_map(tmp_path / "map.zim")
        assert build_main(["map-index", str(archive)]) == 0
        captured = capsys.readouterr()
        out = map_index_path_for(archive.resolve())
        size = Path(out).stat().st_size
        assert f"built {out}: 1 features, {size} bytes" in captured.out
        assert "1/1" in captured.err

    def test_quiet_reports_no_progress(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        archive = _write_map(tmp_path / "map.zim")
        assert build_main(["map-index", str(archive), "--quiet"]) == 0
        assert "1/1" not in capsys.readouterr().err

    def test_it_writes_where_it_is_told(self, tmp_path: Path) -> None:
        archive = _write_map(tmp_path / "map.zim")
        out = tmp_path / "elsewhere.sqlite"
        assert build_main(["map-index", str(archive), "--output", str(out)]) == 0
        assert out.is_file()
        assert not Path(map_index_path_for(archive)).exists()

    def test_a_second_build_needs_force(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        archive = _write_map(tmp_path / "map.zim")
        assert build_main(["map-index", str(archive)]) == 0
        assert build_main(["map-index", str(archive)]) == 1
        assert "pass --force" in capsys.readouterr().err
        assert build_main(["map-index", str(archive), "--force"]) == 0

    def test_another_kind_of_archive_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        archive = write_zim(tmp_path / "book.zim", [INDEX_PAGE])
        assert build_main(["map-index", str(archive)]) == 1
        err = capsys.readouterr().err
        assert "not a map" in err
        assert "Traceback" not in err

    @pytest.mark.parametrize(
        ("name", "message"),
        [("missing.zim", "archive not found"), ("bogus.zim", "not a valid ZIM")],
    )
    def test_a_file_that_cannot_be_read_is_named(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        name: str,
        message: str,
    ) -> None:
        (tmp_path / "bogus.zim").write_bytes(b"not a zim file")
        assert build_main(["map-index", str(tmp_path / name)]) == 1
        assert message in capsys.readouterr().err


class TestHealthReport:
    def _report(self, archive: Path) -> Dict[str, Any]:
        ops = make_zim_ops(str(archive.parent))
        return dict(ops.get_archive_validation_data(str(archive)))

    def test_a_map_says_whether_it_has_an_index(self, tmp_path: Path) -> None:
        archive = _write_map(tmp_path / "map.zim")
        ops = make_zim_ops(str(tmp_path))
        before = dict(ops.get_archive_validation_data(str(archive)))
        assert before["has_map_index"] is False
        assert "map_index" not in before
        build_main(["map-index", str(archive), "--quiet"])
        # The same server, whose verdict on the archive is cached.
        after = dict(ops.get_archive_validation_data(str(archive)))
        assert after["has_map_index"] is True
        assert after["map_index"]["feature_count"] == 1
        assert after["map_index"]["is_stale"] is False

    def test_an_index_of_another_version_is_stale(self, tmp_path: Path) -> None:
        archive = _write_map(tmp_path / "map.zim")
        build_main(["map-index", str(archive), "--quiet"])
        conn = sqlite3.connect(map_index_path_for(archive))
        with conn:
            conn.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
        conn.close()
        assert self._report(archive)["map_index"]["is_stale"] is True

    def test_another_archive_says_nothing_of_maps(self, tmp_path: Path) -> None:
        archive = write_zim(tmp_path / "book.zim", [INDEX_PAGE])
        report = self._report(archive)
        assert not [key for key in report if "map" in key]
