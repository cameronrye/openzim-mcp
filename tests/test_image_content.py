"""An image in an archive reaches the client as an image, not as base64 text.

Everything here goes through a real client session: what matters is the content
blocks a client is handed, which a direct call to the data layer never builds.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from libzim.writer import Creator, Hint, Item, StringProvider

from openzim_mcp.intent_parser import IntentParser
from tests.test_mcp_session import session_for

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLv"
    "AAAAAElFTkSuQmCC"
)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(40)
GIF = b"GIF89a" + bytes(40)
WEBP = b"RIFF\x2a\x00\x00\x00WEBPVP8 " + bytes(40)
AVIF = b"\x00\x00\x00\x20ftypavif" + bytes(40)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
PDF = b"%PDF-1.4\n" + bytes(40)

ENTRIES: List[Tuple[str, str, bytes]] = [
    ("I/Logo.png", "image/png", PNG),
    ("I/photo.jpg", "image/jpeg", JPEG),
    ("I/wave.gif", "image/gif", GIF),
    ("I/tile.webp", "image/webp", WEBP),
    # What re-encoding scrapers leave behind: the old name and type, new bytes.
    ("I/Old_Name.png", "image/png", WEBP),
    ("I/untyped", "application/octet-stream", PNG),
    ("I/broken.png", "image/png", b"not an image at all"),
    ("I/riff.webp", "image/webp", b"RIFF\x2a\x00\x00\x00WAVEfmt " + bytes(40)),
    ("I/empty.png", "image/png", b""),
    ("I/new.avif", "image/avif", AVIF),
    ("I/drawing.svg", "image/svg+xml", SVG),
    ("I/Big.png", "image/png", PNG + bytes(60_000)),
    ("I/Map_of_Malta_(1870),_café.png", "image/png", PNG),
    ("I/doc.pdf", "application/pdf", PDF),
    ("I/old.gif", "image/gif", GIF.replace(b"89a", b"87a")),
    ("assets/Crest-CDs8.png", "image/png", PNG),
    ("docs/Murphy's Law.pdf", "application/pdf", PDF),
]


class _Entry(Item):  # type: ignore[misc]
    def __init__(self, path: str, mime: str, body: bytes) -> None:
        super().__init__()
        self._path, self._mime, self._body = path, mime, body

    def get_path(self) -> str:
        return self._path

    def get_title(self) -> str:
        return self._path.rsplit("/", 1)[-1]

    def get_mimetype(self) -> str:
        return self._mime

    def get_contentprovider(self) -> StringProvider:
        return StringProvider(self._body)

    def get_hints(self) -> Dict[Hint, int]:
        return {Hint.FRONT_ARTICLE: self._mime == "text/html"}


@pytest.fixture(scope="module")
def images(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("images") / "pictures.zim"
    with Creator(str(path)) as creator:
        creator.add_item(_Entry("home", "text/html", b"<h1>Home</h1><p>Hello.</p>"))
        for entry in ENTRIES:
            creator.add_item(_Entry(*entry))
        creator.set_mainpath("home")
    return path


async def _get(images: Path, path: str, **more: Any) -> Any:
    arguments = {"zim_file_path": str(images), "entry_path": path, "binary": True}
    async with session_for(images.parent, "advanced") as session:
        return await session.call_tool("zim_get", {**arguments, **more})


async def _ask(images: Path, query: str, **more: Any) -> Any:
    async with session_for(images.parent, "simple") as session:
        return await session.call_tool("zim_query", {"query": query, **more})


def _kinds(result: Any) -> List[str]:
    return [block.type for block in result.content]


class TestZimGet:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "mime", "body"),
        [*ENTRIES[:4], ENTRIES[-3]],
        ids=["png", "jpeg", "gif", "webp", "older-gif"],
    )
    async def test_an_image_is_an_image(
        self, images: Path, path: str, mime: str, body: bytes
    ) -> None:
        result = await _get(images, path)
        assert not result.is_error
        assert _kinds(result) == ["text", "image"]
        assert result.content[1].mime_type == mime
        assert base64.b64decode(result.content[1].data) == body

    @pytest.mark.asyncio
    async def test_the_text_describes_it_without_its_bytes(self, images: Path) -> None:
        result = await _get(images, "I/Logo.png")
        text = result.content[0].text
        assert result.content[1].data not in text
        told = json.loads(text)
        assert told["path"] == "I/Logo.png"
        assert told["title"] == "Logo.png"
        assert told["mime_type"] == "image/png"
        assert told["size"] == len(PNG)
        assert told["truncated"] is False
        assert "data" not in told
        assert "encoding" not in told
        assert "attached" in told["message"]

    @pytest.mark.asyncio
    async def test_the_size_it_reports_is_the_size_of_the_text(
        self, images: Path
    ) -> None:
        """``_meta`` counted the base64 that is no longer in the text."""
        text = (await _get(images, "I/Big.png")).content[0].text
        meta = json.loads(text)["_meta"]
        assert meta["chars"] < len(text) < 1_000

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["I/Old_Name.png", "I/untyped"])
    async def test_the_type_comes_from_the_bytes(self, images: Path, path: str) -> None:
        """A model refuses an image whose type does not match what it holds."""
        result = await _get(images, path)
        expected = {"I/Old_Name.png": "image/webp", "I/untyped": "image/png"}[path]
        assert result.content[1].mime_type == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("I/doc.pdf", PDF),
            ("I/new.avif", AVIF),
            ("I/drawing.svg", SVG),
            ("I/broken.png", b"not an image at all"),
            ("I/riff.webp", dict((p, b) for p, _, b in ENTRIES)["I/riff.webp"]),
            ("I/empty.png", b""),
        ],
    )
    async def test_anything_else_stays_base64(
        self, images: Path, path: str, body: bytes
    ) -> None:
        result = await _get(images, path)
        assert _kinds(result) == ["text"]
        told = json.loads(result.content[0].text)
        assert told["encoding"] == "base64"
        assert base64.b64decode(told["data"]) == body

    @pytest.mark.asyncio
    async def test_one_over_the_cap_is_described_only(self, images: Path) -> None:
        result = await _get(images, "I/Big.png", max_content_length=1_000)
        assert _kinds(result) == ["text"]
        told = json.loads(result.content[0].text)
        assert told["truncated"] is True
        assert told["data"] is None
        assert "max_content_length" in told["message"]

    @pytest.mark.asyncio
    async def test_a_missing_one_is_an_error(self, images: Path) -> None:
        result = await _get(images, "I/Nowhere.png")
        assert result.is_error
        assert _kinds(result) == ["text"]


class TestZimQuery:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "get image I/Logo.png",
            'get binary content from "I/Logo.png"',
            "show me the image I/Logo.png",
            "show image I/Logo.png",
            "view picture I/Logo.png",
            'display the photo "I/Logo.png"',
            "open I/Logo.png",
            "show me I/Logo.png?",
        ],
    )
    async def test_an_image_is_an_image(self, images: Path, query: str) -> None:
        result = await _ask(images, query)
        assert _kinds(result) == ["text", "image"], result.content[0].text
        assert base64.b64decode(result.content[1].data) == PNG
        assert result.content[1].data not in result.content[0].text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("budget", ["tiny", "small", None])
    async def test_a_small_budget_does_not_cut_the_image(
        self, images: Path, budget: Any
    ) -> None:
        """The budget is for text; base64 cut half way was no use to anyone."""
        more = {"compact_budget": budget} if budget else {}
        result = await _ask(images, "get image I/Big.png", **more)
        assert base64.b64decode(result.content[1].data) == PNG + bytes(60_000)
        assert len(result.content[0].text) < 1_500

    @pytest.mark.asyncio
    async def test_a_name_with_punctuation(self, images: Path) -> None:
        for query in (
            "get image I/Map_of_Malta_(1870),_café.png",
            'get image "I/Map_of_Malta_(1870),_café.png"',
            "show image I/Map_of_Malta_(1870),_café.png, please",
        ):
            result = await _ask(images, query)
            assert _kinds(result) == ["text", "image"], query

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query",
        [
            "get image assets/Crest-CDs8.png",
            'get binary content from "assets/Crest-CDs8.png"',
            "show me assets/Crest-CDs8.png",
        ],
    )
    async def test_the_case_of_a_path_is_kept(self, images: Path, query: str) -> None:
        """Paths are case-sensitive, and the parser reads a lower-cased query."""
        result = await _ask(images, query)
        assert _kinds(result) == ["text", "image"], result.content[0].text

    @pytest.mark.asyncio
    async def test_another_file_is_fetched_by_its_quoted_name(
        self, images: Path
    ) -> None:
        result = await _ask(
            images, 'extract pdf "docs/Murphy\'s Law.pdf"', compact=False
        )
        assert _kinds(result) == ["text"]
        assert base64.b64encode(PDF).decode() in result.content[0].text

    @pytest.mark.asyncio
    async def test_a_miss_repeats_the_path_as_it_was_typed(self, images: Path) -> None:
        result = await _ask(images, "get image I/NoSuchPicture.png")
        assert _kinds(result) == ["text"]
        assert "I/NoSuchPicture.png" in result.content[0].text


class TestWhatCountsAsAskingForAnImage:
    @pytest.mark.parametrize(
        "query",
        [
            "show me images of Malta",
            "show me the picture of Dorian Gray",
            "show me Logo",
            "view the image of the city",
            "open source software",
            "show me what a .png file is",
            "show me I/Logo.png.html",
            "show me I/Logo.pngs",
        ],
    )
    def test_a_question_about_pictures_is_not(self, query: str) -> None:
        assert IntentParser.parse_intent(query)[0] != "binary"
