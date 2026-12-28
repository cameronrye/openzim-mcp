"""Arguments 4.0.0 dropped because they never did anything.

``zim_search`` refused every ``cursor``; ``zim_get`` and ``zim_get_section``
accepted ``compact_budget`` and ignored it. A caller still sending one has to
hear what to use instead: left alone, the typo helper answers ``compact_budget``
with "Did you mean 'compact'", which is a different setting.
"""

import json
from pathlib import Path
from typing import Any, Dict

import pytest
from mcp.client import Client

from openzim_mcp.config import OpenZimMcpConfig
from openzim_mcp.server import OpenZimMcpServer

_REMOVED = [
    ("zim_search", "cursor", "offset", {"query": "tea"}),
    ("zim_get", "compact_budget", "max_content_length", {"zim_file_path": "x.zim"}),
    (
        "zim_get_section",
        "compact_budget",
        "max_chars",
        {"zim_file_path": "x.zim", "entry_path": "Tea", "section_id": "History"},
    ),
]


def _client(tmp_path: Path) -> Client:
    config = OpenZimMcpConfig(allowed_directories=[str(tmp_path)], tool_mode="advanced")
    return Client(OpenZimMcpServer(config).mcp)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["tiny", None])
@pytest.mark.parametrize(("tool", "removed", "instead", "arguments"), _REMOVED)
async def test_a_removed_argument_names_its_replacement(
    tmp_path: Path,
    tool: str,
    removed: str,
    instead: str,
    arguments: Dict[str, Any],
    value: Any,
) -> None:
    async with _client(tmp_path) as client:
        result = await client.call_tool(tool, {**arguments, removed: value})

    payload = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert result.is_error
    assert payload["operation"] == "unknown_argument"
    assert "removed in 4.0.0" in payload["message"]
    assert f"use `{instead}`" in payload["message"]
    assert instead in payload["accepted_arguments"]
    assert "Did you mean" not in payload["message"]


@pytest.mark.asyncio
async def test_the_schemas_no_longer_offer_them(tmp_path: Path) -> None:
    async with _client(tmp_path) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    for name, removed, instead, _arguments in _REMOVED:
        assert removed not in tools[name].input_schema["properties"], name
        assert instead in tools[name].input_schema["properties"], name
        assert removed not in (tools[name].description or ""), name
    # Where they work, they stay.
    assert "compact_budget" in tools["zim_query"].input_schema["properties"]
    assert "cursor" in tools["zim_browse"].input_schema["properties"]
