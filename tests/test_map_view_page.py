"""The page ``zim_map`` opens, run in Node with a stand-in for the chat.

The tests themselves are ``tests/js/map_view.test.mjs``. This hands them tiles
from the same encoder as every other map test, and checks what can be read off
the page without running it.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from ._map_archive_helpers import (
    LINE,
    POINT,
    POLYGON,
    layer,
    pixel,
    point_tiles,
    tile_of,
    tile_rows,
)
from .test_map_routes import Town, at

PAGE = resources.files("openzim_mcp") / "data" / "map_view.html"
JS = Path(__file__).parent / "js"


def _tiles() -> Dict[str, str]:
    town = Town().road([(-1_500, 0), (1_500, 0)], "Main Street", zooms=(12, 13, 14))
    rows = {path: body for path, _title, _mime, body in tile_rows(town.tiles)}
    village = {"name": "West", "class": "village"}
    for path, _t, _m, body in point_tiles({"place": [(*at(-450, 0), village)]}, 14):
        rows[path] = rows.get(path, b"") + body
    rows["tiles/rich.pbf"] = _rich_tile()
    return {
        path.removeprefix("tiles/")
        .removesuffix(".pbf"): base64.b64encode(body)
        .decode()
        for path, body in rows.items()
    }


def _rich_tile() -> bytes:
    """A bit of everything around West, in quarters of a pixel on the page."""
    west = at(-450, 0)
    x, y = pixel(*tile_of(14, *west), *west)

    def line(*points: Tuple[int, int]) -> List[Tuple[int, int]]:
        return [(x + 4 * across, y + 4 * down) for across, down in points]

    triangle = [(-100, -100), (-50, -100), (-50, -50)]
    other = [(50, 50), (100, 50), (100, 100)]
    street = {"class": "minor", "name": "High Street"}
    city = {"name": "Grossstadt", "name:de": "Gro\u00dfstadt", "name:en": "Bigtown"}
    layers: Dict[str, List[Any]] = {
        "water": [(POLYGON, line(*triangle), {}), (LINE, line(*other), {})],
        "landcover": [
            (POLYGON, line(*other), {"class": "wood"}),
            (POLYGON, line(*triangle), {"class": "sand"}),
        ],
        "transportation": [
            (LINE, line((-150, 0), (150, 0)), {"class": "primary"}),
            (LINE, line((-150, 20), (150, 20)), {"class": "minor"}),
            (LINE, line((-150, 40), (150, 40)), {"class": "pier"}),
            (POINT, line((10, 10)), {"class": "minor"}),
        ],
        "boundary": [
            (LINE, line((-190, 25), (-190, 100)), {"admin_level": 2}),
            (LINE, line((-170, 25), (-170, 100)), {"admin_level": 8}),
        ],
        "transportation_name": [
            (LINE, line((150, 75), (0, 75), (-150, 75)), street),
            (LINE, line((150, 150), (0, 150), (-150, 150)), street),
            (LINE, line((200, -100), (210, -100)), {"name": "Short"}),
            (LINE, line((300, 150), (300, 0), (300, -150)), {"name": "Up Street"}),
        ],
        "place": [
            (POINT, line((-205, -145)), {"class": "suburb", "name": "Suburb"}),
            (POINT, line((-200, -150)), {"class": "city", **city}),
            (POINT, line((-300, 5)), {"class": "village", "name": "Second", "rank": 9}),
            (POINT, line((-300, 0)), {"class": "village", "name": "First", "rank": 2}),
            (POINT, line((0, -150)), {"name": "x", "name:latin": "Latin"}),
            (POINT, line((100, -150)), {"class": "hamlet", "name": "Hamlet"}),
            (POINT, line((370, -190)), {"class": "town", "name": "Off the edge"}),
            (POINT, line((-250, 208)), {"class": "town", "name": "Below"}),
        ],
    }
    return b"".join(layer(name, features) for name, features in layers.items())


def _spots() -> Dict[str, Any]:
    def spot(east: float, north: float) -> Dict[str, float]:
        lat, lon = at(east, north)
        return {"lat": round(lat, 5), "lon": round(lon, 5)}

    z, x, y = tile_of(14, *at(-450, 0))
    return {
        "west": spot(-450, 0),
        "cafe": spot(-300, 60),
        "nameless": spot(-440, -30),
        "tile": f"{z}/{x}/{y}",
        # Metres to a degree of latitude and of longitude.
        "up": 111_195,
        "across": 76_542,
    }


def test_the_page_in_a_chat(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        assert "CI" not in os.environ, "Node is part of every CI image"
        pytest.skip("needs Node")
    (tmp_path / "tiles.json").write_text(json.dumps(_tiles()))
    (tmp_path / "page.html").write_text(PAGE.read_text("utf-8"), "utf-8")
    env = {
        **os.environ,
        "MAP_VIEW_PAGE": str(tmp_path / "page.html"),
        "MAP_VIEW_TILES": str(tmp_path / "tiles.json"),
        "MAP_VIEW_SPOTS": json.dumps(_spots()),
    }
    # Without `--test`, which runs the file in a process of its own: a page that
    # never finishes would outlive the timeout there.
    run = subprocess.run(  # nosec B603
        [node, "--test-reporter=tap", str(JS / "map_view.test.mjs")],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert run.returncode == 0, run.stdout[-6_000:] + run.stderr[-2_000:]
    # They ran, and none was skipped.
    counts = dict(re.findall(r"^# (\w+) (\d+)$", run.stdout, re.M))
    written = (JS / "map_view.test.mjs").read_text("utf-8").count("\ntest(")
    assert int(counts["pass"]) > written and int(counts["skipped"]) == 0


def test_the_page_loads_nothing() -> None:
    """The sandbox forbids it, and a map archive is for being offline."""
    page = PAGE.read_text("utf-8")
    assert not re.search(r"https?://|\bimport\b|\bsrc=|@import|url\(", page)
    # Names come from an archive, so they are never read as markup.
    assert not re.search(
        r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", page
    )
    assert not re.search(r"\beval\(|new Function", page)


def test_the_page_is_small() -> None:
    """A chat fetches it for every map it opens."""
    assert len(PAGE.read_text("utf-8")) < 32_000
