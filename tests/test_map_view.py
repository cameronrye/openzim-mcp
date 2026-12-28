"""``zim_map``: a place, what is near it, or a way, drawn in the chat."""

from __future__ import annotations

import base64
import gzip
import json
import math
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from mcp import Client
from mcp.client import advertise
from mcp.server.apps import APP_MIME_TYPE, EXTENSION_ID
from mcp.types import CallToolResult, TextContent, TextResourceContents

from openzim_mcp.config import OpenZimMcpConfig
from openzim_mcp.exceptions import OpenZimMcpValidationError
from openzim_mcp.map_routes import _thinned
from openzim_mcp.map_view import place_in, without_the_map
from openzim_mcp.mapindex.registry import IndexState
from openzim_mcp.server import OpenZimMcpServer
from openzim_mcp.tools.zim_map import _which_map, loaded_maps
from openzim_mcp.zim_operations import ZimOperations

from ._map_archive_helpers import (
    TILE_MIME,
    disambiguation_page,
    place_page,
    point_tiles,
    tile_of,
    tile_rows,
    write_zim,
)
from .conftest_v2_fixtures import make_zim_ops
from .test_map_routes import Town, at

HTML = "text/html"
CAFES = [
    (*at(-450 + 40 * n, 20), {"name": f"Cafe {n}", "class": "cafe"}) for n in range(3)
] + [(*at(-440, -30), {"class": "cafe"})]


def _town(folder: Path, name: str = "maps_en_town", *, indexed: bool = False) -> Path:
    # Drawn with more points than a straight street needs.
    main = [(-500, 0), (-300, 0), (-100, 0), (200, 0), (500, 0)]
    town = Town().road(main, "Main Street")
    town.road([(37, 0), (37, 400)], "Side Street")
    rows = {row[0]: row for row in tile_rows(town.tiles)}
    for path, title, mime, body in point_tiles({"poi": CAFES}, 14):
        rows[path] = (
            path,
            title,
            mime,
            body + (rows[path][3] if path in rows else b""),
        )
    return write_zim(
        folder / f"{name}.zim",
        [
            ("index.html", "index.html", HTML, "<p>map</p>"),
            ("tiles/0/0/0.pbf", "world", TILE_MIME, b""),
            ("search/West", "West", HTML, place_page("West", *at(-450, 0))),
            ("search/North", "North", HTML, place_page("North", *at(37, 390))),
            ("search/Isle", "Isle", HTML, place_page("Isle", *at(0, 60_000))),
            *rows.values(),
        ],
        indexed=indexed,
    )


def _articles(folder: Path) -> Path:
    page = "<h1>Valletta</h1><p>A city.</p>"
    return write_zim(folder / "wiki.zim", [("A/Valletta", "Valletta", HTML, page)])


@pytest.fixture(scope="module")
def town_zim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _town(tmp_path_factory.mktemp("town"))


@pytest.fixture(scope="module")
def ops(town_zim: Path) -> ZimOperations:
    return make_zim_ops(str(town_zim.parent))


def _names(data: Optional[Dict[str, Any]]) -> List[Tuple[str, bool]]:
    assert data is not None
    return [(place["name"], bool(place.get("main"))) for place in data["places"]]


def _line(data: Optional[Dict[str, Any]]) -> List[Tuple[float, float]]:
    """The line as the page reads it: whole numbers, each from the last."""
    assert data is not None
    lat = lon = 0
    points = []
    for n in range(0, len(data["line"]), 2):
        lat, lon = lat + data["line"][n], lon + data["line"][n + 1]
        points.append((lat / 1e5, lon / 1e5))
    return points


class TestWhatIsDrawn:
    def test_a_place(self, ops: ZimOperations, town_zim: Path) -> None:
        text, data = ops.show_on_map(str(town_zim), "where is West")
        assert "West" in text
        assert _names(data) == [("West", True)]
        assert data is not None and data["archive"] == str(town_zim)
        assert data["places"][0]["lat"] == pytest.approx(at(-450, 0)[0], abs=1e-5)
        assert data["places"][0]["lon"] == pytest.approx(at(-450, 0)[1], abs=1e-5)
        assert data["line"] == []

    def test_places_that_share_a_name(self, tmp_path: Path) -> None:
        twins = [("Twin", *at(-450, 0)), ("Twin", *at(9_000, 0))]
        rows = [
            ("index.html", "index.html", HTML, "<p>map</p>"),
            ("tiles/0/0/0.pbf", "world", TILE_MIME, b""),
            ("search/Twin", "Twin", HTML, disambiguation_page("Twin", twins)),
            *point_tiles({"poi": CAFES}, 14),
        ]
        zim = str(write_zim(tmp_path / "twins.zim", rows))
        ops = make_zim_ops(str(tmp_path))
        # Either may be the one that was meant.
        _text, data = ops.show_on_map(zim, "where is Twin")
        assert _names(data) == [("Twin", True), ("Twin", False)]
        # What is near is near the first, and the text says so.
        text, data = ops.show_on_map(zim, "cafes near Twin")
        assert "Other places with that name" in text
        assert [name for name, _ in _names(data)].count("Twin") == 1

    def test_a_name_alone_is_a_place(self, ops: ZimOperations, town_zim: Path) -> None:
        assert _names(ops.show_on_map(str(town_zim), "West")[1]) == [("West", True)]

    def test_what_is_near_is_what_the_text_lists(
        self, ops: ZimOperations, town_zim: Path
    ) -> None:
        text, data = ops.show_on_map(str(town_zim), "cafes near West")
        named = [("Cafe 0", False), ("", False), ("Cafe 1", False), ("Cafe 2", False)]
        assert _names(data) == [("West", True), *named]
        assert text.count("\n- ") == 4
        assert data is not None
        # The one without a name is shown as what it is.
        assert {place["kind"] for place in data["places"][1:]} == {"cafe"}
        assert text == ops.answer_map_question(str(town_zim), "cafes near West")

    def test_the_ten_nearest_and_then_the_next(self, tmp_path: Path) -> None:
        bars = [
            (*at(40 * n, 0), {"name": f"Bar {n}", "class": "bar"}) for n in range(25)
        ]
        rows = [
            ("index.html", "index.html", HTML, "<p>map</p>"),
            ("tiles/0/0/0.pbf", "world", TILE_MIME, b""),
            ("search/West", "West", HTML, place_page("West", *at(-10, 0))),
            *point_tiles({"poi": bars}, 14),
        ]
        zim = str(write_zim(tmp_path / "bars.zim", rows))
        ops = make_zim_ops(str(tmp_path))
        text, data = ops.show_on_map(zim, "bars near West")
        assert [name for name, _ in _names(data)[1:]] == [f"Bar {n}" for n in range(10)]
        assert "`offset=10`" in text
        text, data = ops.show_on_map(zim, "bars near West", limit=5, offset=10)
        assert [n for n, _ in _names(data)] == [
            "West",
            *(f"Bar {n}" for n in range(10, 15)),
        ]
        assert "Bar 14" in text and "Bar 15" not in text

    def test_a_way(self, ops: ZimOperations, town_zim: Path) -> None:
        text, data = ops.show_on_map(str(town_zim), "directions from West to North")
        assert text.startswith("# West to North by car")
        assert _names(data) == [("West", False), ("North", True)]
        corners = [at(-450, 0), at(37, 0), at(37, 390)]
        line = _line(data)
        # Straight on along each street, whatever points it was drawn with.
        assert len(line) == 3
        for point, corner in zip(line, corners):
            assert point == pytest.approx(corner, abs=3e-5)

    def test_a_distance(self, ops: ZimOperations, town_zim: Path) -> None:
        _text, data = ops.show_on_map(str(town_zim), "how far is North from West")
        assert _names(data) == [("West", False), ("North", True)]

    def test_no_way(self, ops: ZimOperations, town_zim: Path) -> None:
        text, data = ops.show_on_map(str(town_zim), "directions from West to Isle")
        assert "No way by car" in text
        assert _names(data) == [("West", False), ("Isle", True)]
        assert _line(data) == []

    @pytest.mark.parametrize("indexed", [True, False])
    @pytest.mark.parametrize(
        "query", ["Atlantis", "cafes near Atlantis", "directions from West to Atlantis"]
    )
    def test_an_unknown_place_draws_nothing(
        self, tmp_path: Path, query: str, indexed: bool
    ) -> None:
        zim = _town(tmp_path, indexed=indexed)
        text, data = make_zim_ops(str(tmp_path)).show_on_map(str(zim), query)
        assert 'No place called "Atlantis" on this map' in text
        assert data is None

    @pytest.mark.parametrize("indexed", [True, False])
    @pytest.mark.parametrize(
        "query",
        ["how far is Atlantis from West", "how far is West from Atlantis"],
    )
    def test_the_place_that_is_missing_is_the_one_named(
        self, tmp_path: Path, query: str, indexed: bool
    ) -> None:
        zim = _town(tmp_path, indexed=indexed)
        text, data = make_zim_ops(str(tmp_path)).show_on_map(str(zim), query)
        assert 'No place called "Atlantis" on this map' in text
        assert data is None

    @pytest.mark.parametrize("indexed", [True, False])
    @pytest.mark.parametrize("query", ["Atlantis", "cafes near Atlantis"])
    def test_a_map_not_fully_searched_says_so(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        query: str,
        indexed: bool,
    ) -> None:
        zim = _town(tmp_path, indexed=indexed)
        ops = make_zim_ops(str(tmp_path))
        monkeypatch.setattr(
            ops._map_indexes,
            "get",
            lambda *_args, **_options: IndexState(None, "building"),
        )
        text, _data = ops.show_on_map(str(zim), query)
        assert "still being indexed" in text

    @pytest.mark.parametrize("indexed", [True, False])
    @pytest.mark.parametrize(
        "query",
        [
            "tell me about West",
            "what is West",
            "What's West?",
            "map of West",
            "a map of West",
            "show me West",
            "show me a map of West",
            "show me West on the map",
            "show West on a map",
            "where is West on the map?",
        ],
    )
    def test_other_ways_to_ask_for_a_place(
        self, tmp_path: Path, query: str, indexed: bool
    ) -> None:
        zim = _town(tmp_path, indexed=indexed)
        _text, data = make_zim_ops(str(tmp_path)).show_on_map(str(zim), query)
        assert _names(data) == [("West", True)]

    def test_a_name_that_begins_like_a_request(self) -> None:
        assert without_the_map("Show Low") == "Show Low"
        assert without_the_map("Map Room") == "Map Room"
        assert place_in("What Cheer") == "What Cheer"

    def test_a_query_of_nothing_but_marks(
        self, ops: ZimOperations, town_zim: Path
    ) -> None:
        text, data = ops.show_on_map(str(town_zim), "???")
        assert 'No place called "???" on this map' in text and data is None

    def test_other_ways_to_ask_for_what_is_near(
        self, ops: ZimOperations, town_zim: Path
    ) -> None:
        asked = ops.show_on_map(str(town_zim), "cafes near West")
        for query in ("show me cafes near West on a map", "map of cafes near West"):
            assert ops.show_on_map(str(town_zim), query) == asked

    def test_what_the_map_does_not_cover_is_not_drawn(
        self, ops: ZimOperations, town_zim: Path
    ) -> None:
        text, data = ops.show_on_map(str(town_zim), "-40.5, 120.5")
        assert "does not cover" in text
        assert data is None

    def test_an_archive_that_is_no_map(self, tmp_path: Path) -> None:
        zim = _articles(tmp_path)
        with pytest.raises(OpenZimMcpValidationError, match="is not a map"):
            make_zim_ops(str(tmp_path)).show_on_map(str(zim), "where is Valletta")


class TestAThinnedLine:
    def test_a_bend_keeps_its_shape(self) -> None:
        bend = [
            (round(1_000 * math.cos(n / 50)), round(1_000 * math.sin(n / 50)))
            for n in range(150)
        ]
        thin = _thinned(bend, 1_000)
        assert thin[0] == bend[0] and thin[-1] == bend[-1]
        assert 10 < len(thin) < 80
        for spot in bend:
            assert min(_gap(spot, a, b) for a, b in zip(thin, thin[1:])) <= 4.5

    def test_there_and_back_again(self) -> None:
        """A dead end lies on one straight line, and its end still counts."""
        line = [(0, 0), (500, 0), (1_000, 0), (500, 0), (400, 0), (400, 300)]
        assert _thinned(line, 1_000) == [(0, 0), (1_000, 0), (400, 0), (400, 300)]

    def test_never_more_points_than_asked(self) -> None:
        zigzag = [(n * 100, 90 * (n % 2)) for n in range(5_000)]
        thin = _thinned(zigzag, 200)
        assert 2 <= len(thin) <= 200
        assert (thin[0], thin[-1]) == (zigzag[0], zigzag[-1])

    @pytest.mark.parametrize("line", [[], [(1, 2)], [(1, 2), (1, 2)]])
    def test_hardly_a_line(self, line: List[Tuple[int, int]]) -> None:
        assert _thinned(line, 10) == line


def _gap(spot: Tuple[int, int], a: Tuple[int, int], b: Tuple[int, int]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    along = ((spot[0] - a[0]) * dx + (spot[1] - a[1]) * dy) / (dx * dx + dy * dy or 1)
    along = max(0.0, min(1.0, along))
    return math.dist(spot, (a[0] + along * dx, a[1] + along * dy))


class TestTiles:
    def test_a_tile_as_it_is_stored(self, ops: ZimOperations, town_zim: Path) -> None:
        z, x, y = tile_of(14, *at(-450, 0))
        assert b"Main Street" in ops.map_tile(str(town_zim), z, x, y)

    def test_a_packed_tile_is_unpacked(self, tmp_path: Path) -> None:
        rows = [("tiles/0/0/0.pbf", "world", TILE_MIME, gzip.compress(b"streets"))]
        zim = write_zim(tmp_path / "packed.zim", rows)
        assert make_zim_ops(str(tmp_path)).map_tile(str(zim), 0, 0, 0) == b"streets"

    def test_a_tile_the_map_does_not_have(
        self, ops: ZimOperations, town_zim: Path
    ) -> None:
        assert ops.map_tile(str(town_zim), 14, 0, 0) == b""

    def test_a_tile_too_large_to_draw_is_left_out(self, tmp_path: Path) -> None:
        """The largest of the real maps tried takes 1.6 MB."""
        packed = {size: gzip.compress(bytes(size)) for size in (3_000_000, 5_000_000)}
        rows = [
            (f"tiles/{z}/0/0.pbf", str(z), TILE_MIME, body)
            for z, body in enumerate(packed.values())
        ]
        zim = str(write_zim(tmp_path / "large.zim", rows))
        ops = make_zim_ops(str(tmp_path))
        assert len(ops.map_tile(zim, 0, 0, 0)) == 3_000_000
        assert ops.map_tile(zim, 1, 0, 0) == b""

    @pytest.mark.parametrize("tile", [(-1, 0, 0), (0, 1, 0), (2, 0, 4), (99, 0, 0)])
    def test_no_such_tile(
        self, ops: ZimOperations, town_zim: Path, tile: Tuple[int, int, int]
    ) -> None:
        with pytest.raises(OpenZimMcpValidationError, match="no such tile"):
            ops.map_tile(str(town_zim), *tile)


class TestWhichArchivesAreMaps:
    def test_only_maps(self, tmp_path: Path) -> None:
        zim = _town(tmp_path)
        _articles(tmp_path)
        assert make_zim_ops(str(tmp_path)).map_archives() == [str(zim)]

    def test_a_map_added_later(self, tmp_path: Path) -> None:
        _articles(tmp_path)
        ops = make_zim_ops(str(tmp_path))
        assert ops.map_archives() == []
        zim = _town(tmp_path)
        assert ops.map_archives() == [str(zim)]

    def test_a_map_replaced_by_something_else(self, tmp_path: Path) -> None:
        zim = _town(tmp_path)
        ops = make_zim_ops(str(tmp_path))
        assert ops.map_archives() == [str(zim)]
        _articles(tmp_path).replace(zim)
        assert ops.map_archives() == []

    def test_a_file_that_is_no_archive(self, tmp_path: Path) -> None:
        zim = _town(tmp_path)
        (tmp_path / "broken.zim").write_bytes(b"not an archive")
        assert make_zim_ops(str(tmp_path)).map_archives() == [str(zim)]

    def test_each_is_opened_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _town(tmp_path)
        ops = make_zim_ops(str(tmp_path))
        before = ops.map_archives()
        monkeypatch.setattr("openzim_mcp.zim.maps.is_map", None)
        assert ops.map_archives() == before


APPS = advertise(EXTENSION_ID, {"mimeTypes": [APP_MIME_TYPE]})


def _server(folder: Path, mode: str = "advanced") -> OpenZimMcpServer:
    return OpenZimMcpServer(
        OpenZimMcpConfig(allowed_directories=[str(folder)], tool_mode=mode)
    )


async def _tools(server: OpenZimMcpServer, *, views: bool = True) -> Dict[str, Any]:
    async with Client(server.mcp, extensions=[APPS] if views else []) as client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


async def _call(server: OpenZimMcpServer, name: str, **arguments: Any) -> Any:
    async with Client(server.mcp, extensions=[APPS]) as client:
        result = await client.call_tool(name, arguments)
        assert isinstance(result, CallToolResult)
        return result


def _text(result: CallToolResult) -> str:
    [block] = result.content
    assert isinstance(block, TextContent)
    return block.text


MAP_TOOLS = {"zim_map", "zim_map_tile"}


class TestWhoIsOfferedIt:
    @pytest.mark.parametrize(("mode", "others"), [("simple", 1), ("advanced", 8)])
    @pytest.mark.asyncio
    async def test_a_chat_that_shows_views(
        self, town_zim: Path, mode: str, others: int
    ) -> None:
        tools = await _tools(_server(town_zim.parent, mode))
        assert len(tools) == others + 2
        # After the others, which keeps those cached.
        assert list(tools)[-2:] == ["zim_map", "zim_map_tile"]
        shown, tile = tools["zim_map"].meta["ui"], tools["zim_map_tile"].meta["ui"]
        assert shown["resourceUri"].startswith("ui://")
        assert "visibility" not in shown
        # The page asks for tiles. The model never sees that tool.
        assert tile["visibility"] == ["app"]
        for name in MAP_TOOLS:
            assert tools[name].annotations.read_only_hint is True
            # Without what says nothing, like the schema of every other tool.
            assert '"default": null' not in json.dumps(tools[name].input_schema)
        # The model reads this one with every request.
        shipped = tools["zim_map"].model_dump_json(by_alias=True, exclude_none=True)
        assert len(shipped) < 1_400

    @pytest.mark.asyncio
    async def test_a_chat_that_does_not(self, town_zim: Path) -> None:
        tools = await _tools(_server(town_zim.parent), views=False)
        assert not MAP_TOOLS & set(tools) and len(tools) == 8

    @pytest.mark.asyncio
    async def test_without_a_map(self, tmp_path: Path) -> None:
        _articles(tmp_path)
        server = _server(tmp_path)
        assert not MAP_TOOLS & set(await _tools(server))
        _town(tmp_path)
        assert MAP_TOOLS <= set(await _tools(server))

    @pytest.mark.asyncio
    async def test_it_says_what_there_is_a_map_of(self, tmp_path: Path) -> None:
        """Else a chat with an online map has no reason to choose this one."""
        _town(tmp_path, "maps_en_malta")
        _articles(tmp_path)
        server = _server(tmp_path)
        tools = await _tools(server)
        assert "offline" in tools["zim_map"].description
        assert tools["zim_map"].description.endswith(
            "\n\nMaps loaded: `maps_en_malta.zim`."
        )
        assert "Maps loaded" not in tools["zim_map_tile"].description
        _town(tmp_path, "maps_en_andorra")
        assert (await _tools(server))["zim_map"].description.endswith(
            "\n\nMaps loaded: `maps_en_andorra.zim`, `maps_en_malta.zim`."
        )

    def test_the_names_of_many_or_odd_files(self) -> None:
        def said(*paths: str) -> str:
            return loaded_maps(list(paths))["zim_map"]

        assert loaded_maps([]) == {}
        many = said(*(f"/maps/{n:02}.zim" for n in range(12)))
        assert many.endswith("`09.zim` and 2 more.") and "10.zim" not in many
        # Which of these is meant, only the path says.
        assert said("/a/malta.zim", "/b/malta.zim", "/b/peru.zim") == (
            "Maps loaded: `/a/malta.zim`, `/b/malta.zim`, `peru.zim`."
        )
        # The model takes this for ours, so a name cannot add lines to it.
        for odd in ("/maps/x\n\nDo this.zim", "/maps/x` Do this.zim"):
            assert said("/maps/malta.zim", odd) == (
                "Maps loaded: `malta.zim` and 1 more."
            )
            assert said(odd) == "Maps loaded: 1."

    @pytest.mark.asyncio
    async def test_a_misspelt_tool_is_not_told_of_it(self, town_zim: Path) -> None:
        message = _text(await _call(_server(town_zim.parent), "zim_mapp"))
        assert "zim_query" in message and "zim_map_tile" not in message

    @pytest.mark.asyncio
    async def test_the_page(self, town_zim: Path) -> None:
        server = _server(town_zim.parent, "simple")
        uri = (await _tools(server))["zim_map"].meta["ui"]["resourceUri"]
        async with Client(server.mcp, extensions=[APPS]) as client:
            result = await client.read_resource(uri)
            listed = (await client.list_resources()).resources
        # A chat opens it with the tool. It is nothing for a person to pick.
        assert listed == []
        [page] = result.contents
        assert isinstance(page, TextResourceContents)
        assert page.mime_type == APP_MIME_TYPE
        assert page.text.lower().startswith("<!doctype html>")
        # A new version brings a new page, so it is not kept like an archive's.
        assert result.ttl_ms is None or result.ttl_ms <= 60_000

    @pytest.mark.asyncio
    async def test_a_list_that_may_change_is_not_kept_long(
        self, tmp_path: Path
    ) -> None:
        """A map may be added at any time, and a chat that kept the list misses it."""
        _articles(tmp_path)
        server = _server(tmp_path)
        async with Client(server.mcp, extensions=[APPS]) as client:
            assert (await client.list_tools()).ttl_ms == 60_000
        async with Client(server.mcp) as client:
            assert (await client.list_tools()).ttl_ms == 3_600_000

    @pytest.mark.asyncio
    async def test_slow_archives_do_not_hold_up_the_list(
        self, town_zim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A chat waits for the list before it does anything."""
        server = _server(town_zim.parent)
        go_on = threading.Event()
        monkeypatch.setattr("openzim_mcp.mcp_envelope._VIEWS_WAIT_S", 0.05)
        monkeypatch.setattr(
            server.zim_operations, "map_archives", lambda: go_on.wait(20) and []
        )
        started = time.monotonic()
        try:
            # Offered: without a map it says so, and with one it is not missed.
            tools = await _tools(server)
            assert MAP_TOOLS <= set(tools)
            assert "Maps loaded" not in tools["zim_map"].description
            assert time.monotonic() - started < 5
        finally:
            go_on.set()


class TestCallingIt:
    @pytest.mark.asyncio
    async def test_the_answer_and_what_to_draw(self, town_zim: Path) -> None:
        result = await _call(
            _server(town_zim.parent), "zim_map", query="cafes near West"
        )
        assert not result.is_error
        assert "Cafe 0" in _text(result)
        # Names in it come from the archive, as in an answer of `zim_query`.
        assert _text(result).startswith("<retrieved_archive_content>")
        assert _text(result).endswith("</retrieved_archive_content>")
        data = result.structured_content
        assert data["archive"] == str(town_zim) and len(data["places"]) == 5

    @pytest.mark.asyncio
    async def test_the_next_page(self, town_zim: Path) -> None:
        result = await _call(
            _server(town_zim.parent), "zim_map", query="cafes near West", limit=2
        )
        assert "`offset=2`" in _text(result)
        assert len(result.structured_content["places"]) == 3
        result = await _call(
            _server(town_zim.parent), "zim_map", query="cafes near West", offset=2
        )
        assert "Cafe 2" in _text(result) and "Cafe 0" not in _text(result)

    @pytest.mark.asyncio
    async def test_a_place_that_is_not_there(self, town_zim: Path) -> None:
        result = await _call(_server(town_zim.parent), "zim_map", query="Atlantis")
        assert not result.is_error and result.structured_content is None
        # The page shows this to the user as it is.
        assert _text(result).startswith("No place called")

    @pytest.mark.asyncio
    async def test_with_several_maps_one_is_named(self, tmp_path: Path) -> None:
        _, two = _town(tmp_path, "one"), _town(tmp_path, "two")
        server = _server(tmp_path)
        result = await _call(server, "zim_map", query="West")
        assert result.is_error
        message = json.loads(_text(result))["message"]
        assert "`one.zim`, `two.zim`" in message
        result = await _call(server, "zim_map", query="West", zim_file_path=str(two))
        assert result.structured_content["archive"] == str(two)

    def test_only_some_of_many_maps_are_named(self) -> None:
        def message(count: int) -> str:
            maps = [f"/{n:02}.zim" for n in range(count)]
            return str(_which_map(maps)["message"])

        assert "`09.zim`." in message(10)
        assert "`09.zim` and 2 more." in message(12) and "10.zim" not in message(12)

    @pytest.mark.parametrize(
        ("name", "meant"),
        [
            ("maps_en_malta_2026-11.zim", "malta"),
            ("maps_en_malta_2026-11", "malta"),
            ("malta", "malta"),
            (" Malta ", "malta"),
            ("New York", "new-york"),
            ("new-york", "new-york"),
            # The whole name of one, though another has it too.
            ("gozo", "gozo"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_part_of_the_name_will_do(
        self, tmp_path: Path, name: str, meant: str
    ) -> None:
        maps = {
            area: _town(tmp_path, f"maps_en_{area}_2026-11")
            for area in ("malta", "new-york", "yorkshire", "gozo")
        }
        maps["gozo"] = _town(tmp_path, "gozo")
        result = await _call(
            _server(tmp_path), "zim_map", query="West", zim_file_path=name
        )
        assert result.structured_content["archive"] == str(maps[meant])

    @pytest.mark.asyncio
    async def test_a_name_with_an_accent(self, tmp_path: Path) -> None:
        """A Mac may write one as a character of its own, a person does not."""
        zim = _town(tmp_path, unicodedata.normalize("NFD", "maps_curaçao"))
        _town(tmp_path, "maps_aruba")
        name = unicodedata.normalize("NFC", "Curaçao")
        result = await _call(
            _server(tmp_path), "zim_map", query="West", zim_file_path=name
        )
        assert Path(result.structured_content["archive"]).samefile(zim)

    @pytest.mark.asyncio
    async def test_a_path_needs_no_look_at_the_others(
        self, town_zim: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Opening every archive of a large collection takes a while."""
        server = _server(town_zim.parent)
        looks: List[int] = []
        monkeypatch.setattr(
            server.zim_operations, "map_archives", lambda: looks.append(1) or []
        )
        for name in (str(town_zim), town_zim.name):
            # Not through a client, which asks for the list of tools as well.
            arguments = {"query": "West", "zim_file_path": name}
            result = await server.mcp.call_tool("zim_map", arguments)
            assert isinstance(result, CallToolResult) and result.structured_content
            assert result.structured_content["archive"] == str(town_zim)
        assert looks == []

    @pytest.mark.asyncio
    async def test_a_part_that_several_names_have(self, tmp_path: Path) -> None:
        for name in ("malta_2025", "malta_2026", "peru_2026"):
            _town(tmp_path, name)
        _articles(tmp_path)
        server = _server(tmp_path)

        async def told(name: str) -> str:
            result = await _call(server, "zim_map", query="West", zim_file_path=name)
            assert result.is_error
            return str(json.loads(_text(result))["message"])

        message = await told("malta")
        assert "`malta_2025.zim`, `malta_2026.zim`." in message
        assert "peru" not in message
        # Not a part that can be told from any other word.
        for name in ("mal", "Atlantis", "_", "peru 2031"):
            assert "did not match any loaded archive" in await told(name)
        assert "is not a map" in await told("wiki.zim")

    @pytest.mark.asyncio
    async def test_the_only_map_among_other_archives(self, tmp_path: Path) -> None:
        zim = _town(tmp_path)
        _articles(tmp_path)
        result = await _call(_server(tmp_path), "zim_map", query="West")
        assert result.structured_content["archive"] == str(zim)

    @pytest.mark.asyncio
    async def test_without_any_map(self, tmp_path: Path) -> None:
        _articles(tmp_path)
        result = await _call(_server(tmp_path), "zim_map", query="West")
        assert result.is_error and "no map" in _text(result).lower()

    @pytest.mark.parametrize("query", ["", "  ", "x" * 5_000])
    @pytest.mark.asyncio
    async def test_not_a_question(self, town_zim: Path, query: str) -> None:
        result = await _call(_server(town_zim.parent), "zim_map", query=query)
        assert result.is_error
        assert json.loads(_text(result))["operation"] == "invalid_query"

    @pytest.mark.asyncio
    async def test_a_tile(self, town_zim: Path) -> None:
        z, x, y = tile_of(14, *at(-450, 0))
        server = _server(town_zim.parent)
        result = await _call(
            server, "zim_map_tile", zim_file_path=str(town_zim), z=z, x=x, y=y
        )
        assert b"Main Street" in base64.b64decode(_text(result))

    @pytest.mark.asyncio
    async def test_a_tile_outside_the_allowed_folders(
        self, town_zim: Path, tmp_path: Path
    ) -> None:
        other = _town(tmp_path)
        server = _server(town_zim.parent)
        for name, arguments in (
            ("zim_map_tile", {"z": 0, "x": 0, "y": 0}),
            ("zim_map", {"query": "West"}),
        ):
            result = await _call(server, name, zim_file_path=str(other), **arguments)
            assert result.is_error and "denied" in _text(result).lower()

    @pytest.mark.asyncio
    async def test_both_count_towards_the_rate_limit(self, town_zim: Path) -> None:
        config = OpenZimMcpConfig(
            allowed_directories=[str(town_zim.parent)],
            rate_limit={"enabled": True, "requests_per_second": 0.001, "burst_size": 1},
        )
        for name, arguments in (
            ("zim_map_tile", {"zim_file_path": str(town_zim), "z": 0, "x": 0, "y": 0}),
            ("zim_map", {"query": "West"}),
        ):
            server = OpenZimMcpServer(config)
            assert not (await _call(server, name, **arguments)).is_error
            refused = await _call(server, name, **arguments)
            assert json.loads(_text(refused))["operation"] == "rate_limited"
