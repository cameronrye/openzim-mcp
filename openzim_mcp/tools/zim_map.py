"""``zim_map`` — a map archive, drawn in the chat.

An MCP Apps view (the ``io.modelcontextprotocol/ui`` extension): the chat opens
``data/map_view.html`` in a sandbox and hands it the result of the call. The
page asks for the tiles it needs with ``zim_map_tile``, which the model is never
offered. Nothing is loaded from the internet.

A view belongs to a tool, and the chat opens it on every call of that tool. That
is why this is not part of ``zim_query``, most of whose answers are no map.

Both tools are left out of the list for a chat that cannot show views, and while
no archive is a map: see ``EnvelopeAwareMCPServer``.
"""

from __future__ import annotations

import asyncio
import base64
from importlib import resources
from typing import TYPE_CHECKING, Any, Optional

from mcp.server.apps import Apps
from mcp.types import CallToolResult, TextContent

from ..compact_format import _CompactFormatMixin
from ..constants import MAX_QUERY_LENGTH
from ..responses import tool_error
from ._common import (
    READ_ONLY_ANNOTATIONS,
    OptionalText,
    enforce_rate_limit,
    load_description,
    tool_error_response,
)

if TYPE_CHECKING:
    from ..server import OpenZimMcpServer

MAP_VIEW_URI = "ui://openzim-mcp/map.html"
_DESCRIPTION = load_description("zim_map")
_MOST_LISTED = 10


def map_view(server: "OpenZimMcpServer") -> Apps:
    """The two tools and the page, for the MCP server to be made with."""
    apps = Apps()

    @apps.tool(
        resource_uri=MAP_VIEW_URI,
        description=_DESCRIPTION,
        annotations=READ_ONLY_ANNOTATIONS,
    )
    async def zim_map(
        query: str,
        zim_file_path: OptionalText = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> Any:
        try:
            rl = enforce_rate_limit(server, "zim_map")
            if rl is not None:
                return rl
            if not query.strip() or len(query) > MAX_QUERY_LENGTH:
                return tool_error(
                    operation="invalid_query",
                    message=(
                        "`query` must name a place, such as `cafes near Valletta`, "
                        f"in at most {MAX_QUERY_LENGTH} characters."
                    ),
                )
            operations = server.zim_operations
            maps = [zim_file_path] if zim_file_path is not None else None
            if maps is None:
                maps = await asyncio.to_thread(operations.map_archives)
            if len(maps) != 1:
                return _which_map(maps)
            text, drawn = await asyncio.to_thread(
                operations.show_on_map, maps[0], query, limit=limit, offset=offset
            )
            # The names in an answer come from the archive. Without anything to
            # draw there are none, and the page shows the text to the user.
            if drawn is not None:
                text = _CompactFormatMixin._wrap_retrieved_content(text)
            return CallToolResult(
                content=[TextContent(type="text", text=text)], structured_content=drawn
            )
        except Exception as e:
            return tool_error_response(server, operation="zim_map", error=e)

    @apps.tool(
        resource_uri=MAP_VIEW_URI,
        visibility=["app"],
        description="One tile of a map, in base64, for the page `zim_map` opens.",
        annotations=READ_ONLY_ANNOTATIONS,
    )
    async def zim_map_tile(zim_file_path: str, z: int, x: int, y: int) -> Any:
        try:
            rl = enforce_rate_limit(server, "zim_map_tile")
            if rl is not None:
                return rl
            tile = await asyncio.to_thread(
                server.zim_operations.map_tile, zim_file_path, z, x, y
            )
            return base64.b64encode(tile).decode("ascii")
        except Exception as e:
            return tool_error_response(server, operation="zim_map_tile", error=e)

    page = resources.files("openzim_mcp") / "data" / "map_view.html"
    apps.add_html_resource(
        MAP_VIEW_URI,
        page.read_text(encoding="utf-8"),
        name="map",
        title="Map",
        description="The page that draws what `zim_map` found.",
    )
    return apps


def _which_map(maps: list[str]) -> Any:
    if not maps:
        return tool_error(
            operation="no_map",
            message=(
                "There is no map among the loaded archives. Kiwix publishes "
                "OpenStreetMap archives by country, named `maps_...`."
            ),
        )
    listed = ", ".join(f"`{path}`" for path in maps[:_MOST_LISTED])
    more = len(maps) - _MOST_LISTED
    if more > 0:
        listed += f" and {more} more"
    return tool_error(
        operation="several_maps",
        message=f"There are {len(maps)} maps. Pass one as `zim_file_path`: {listed}.",
    )
