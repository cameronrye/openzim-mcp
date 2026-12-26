"""The string ``"null"`` for an optional text argument means "not given".

Some clients, small models above all, fill in every parameter and write the
unused ones as the string ``"null"``. Until mcp 2.4 the SDK decoded that to
``None`` on the way in. 2.4 passes it through, and as a ``zim_search`` filter
it matched nothing: zero results, no error, for a query with thousands.
"""

import json
import shutil
from pathlib import Path
from typing import Any, Dict

import pytest
from mcp.client import Client

from openzim_mcp.config import CacheConfig, OpenZimMcpConfig
from openzim_mcp.server import OpenZimMcpServer

_NOT_GIVEN = [
    ("zim_query", "zim_file_path"),
    ("zim_query", "cursor"),
    ("zim_search", "zim_file_path"),
    ("zim_search", "namespace"),
    ("zim_search", "content_type"),
    ("zim_search", "cursor"),
    ("zim_browse", "cursor"),
    ("zim_links", "cursor"),
    ("zim_health", "zim_file_path"),
]

# An entry can really be called ``null``, and 2.4 is what lets it be fetched.
_LITERAL = {("zim_get", "entry_path")}


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    """Write one small searchable archive, alone in its directory."""
    from libzim.writer import Creator, Hint, Item, StringProvider

    class Page(Item):  # type: ignore[misc]
        def __init__(self, path: str) -> None:
            super().__init__()
            self._path = path

        def get_path(self) -> str:
            return self._path

        def get_title(self) -> str:
            return self._path.title()

        def get_mimetype(self) -> str:
            return "text/html"

        def get_contentprovider(self) -> Any:
            links = "".join(f'<a href="{n}">{n}</a>' for n in ("null", "tea"))
            return StringProvider(
                f"<html><body><h1>{self._path}</h1><p>All about coffee.</p>"
                f"{links}</body></html>"
            )

        def get_hints(self) -> Dict[Any, int]:
            return {Hint.FRONT_ARTICLE: 1}

    path = tmp_path / "drinks.zim"
    with Creator(str(path)).config_indexing(True, "eng") as creator:
        creator.set_mainpath("coffee")
        for name in ("coffee", "tea", "null"):
            creator.add_item(Page(name))
        creator.add_metadata("Title", "Drinks")
        creator.add_metadata("Language", "eng")
    return path


def _client(archive: Path) -> Client:
    """Connect to a server on the archive's directory."""
    server = OpenZimMcpServer(
        OpenZimMcpConfig(
            allowed_directories=[str(archive.parent)],
            tool_mode="advanced",
            cache=CacheConfig(enabled=False),
        )
    )
    return Client(server.mcp)


async def _call(client: Client, tool: str, arguments: Dict[str, Any]) -> Any:
    result = await client.call_tool(tool, arguments)
    text = "".join(getattr(block, "text", "") for block in result.content)
    assert not result.is_error, text
    try:
        body = json.loads(text)
    except ValueError:
        return text
    body.pop("_meta", None)
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "argument"), _NOT_GIVEN)
async def test_null_answers_like_leaving_the_argument_out(
    archive: Path, tool: str, argument: str
) -> None:
    """Same answer either way, and an answer rather than an error."""
    arguments: Dict[str, Any] = {
        "zim_query": {"query": "coffee"},
        "zim_search": {"query": "coffee"},
        "zim_browse": {"zim_file_path": str(archive), "namespace": "C"},
        "zim_links": {"zim_file_path": str(archive), "entry_path": "coffee"},
        "zim_health": {},
    }[tool]
    if (tool, argument) == ("zim_query", "zim_file_path"):
        # With one archive any unusable path falls back to it.
        shutil.copy(archive, archive.with_name("more-drinks.zim"))

    async with _client(archive) as client:
        omitted = await _call(client, tool, arguments)
        spelled_out = await _call(client, tool, {**arguments, argument: "null"})

    if tool == "zim_health":
        # The rest is timings and counters; this is what a path would replace.
        omitted, spelled_out = (x["loaded_archives"] for x in (omitted, spelled_out))
    assert spelled_out == omitted
    if tool == "zim_search":
        assert omitted["results"], "nothing matched, so a dead filter would pass"


@pytest.mark.asyncio
async def test_an_entry_called_null_can_be_fetched(archive: Path) -> None:
    """The one argument where ``"null"`` is a value like any other."""
    async with _client(archive) as client:
        body = await _call(
            client, "zim_get", {"zim_file_path": str(archive), "entry_path": "null"}
        )

    assert "All about coffee" in json.dumps(body)


@pytest.mark.asyncio
async def test_no_optional_text_argument_is_overlooked(archive: Path) -> None:
    """A new optional text argument has to choose, here, what ``"null"`` means."""
    async with _client(archive) as client:
        tools = (await client.list_tools()).tools
    advertised = {
        (tool.name, name)
        for tool in tools
        for name, schema in tool.input_schema["properties"].items()
        if {option.get("type") for option in schema.get("anyOf", [])}
        == {"string", "null"}
    }

    assert advertised == {*_NOT_GIVEN, *_LITERAL}
