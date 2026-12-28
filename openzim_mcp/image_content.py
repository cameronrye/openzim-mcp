"""Hand an image to the client as an image.

Base64 inside a JSON string is text to a model: it cannot see the picture, and
a small logo already costs thousands of tokens. MCP has a content block for
images, which a client passes on as something the model can look at.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, Mapping, NamedTuple, Optional

from mcp_types import ImageContent

from .meta import attach_meta


class Picture(NamedTuple):
    """An image, and what there is to say about it in words.

    A tool returns the two as a list, which the SDK turns into a text block
    followed by an image block.
    """

    described: Dict[str, Any]
    image: ImageContent


def _image_type(head: bytes) -> Optional[str]:
    """The type of image ``head`` begins, for the types a model can look at.

    Read from the bytes because a model refuses an image that is not what its
    type says, and archives do mislabel them: a scraper that re-encodes
    pictures as WebP can leave the old name and type in place.
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def as_picture(entry: Mapping[str, Any]) -> Optional[Picture]:
    """Split a binary entry into its description and its image.

    ``None`` when it is not an image a model can look at, or came back without
    its bytes because it was over the size cap.
    """
    data = entry.get("data")
    if not data:
        return None
    mime_type = _image_type(base64.b64decode(data[:16]))
    if mime_type is None:
        return None
    described = {
        key: value
        for key, value in entry.items()
        if key not in ("data", "encoding", "_meta")
    }
    # For a client that shows the model text only: say there was an image.
    described["message"] = f"The image is attached to this result as {mime_type}."
    return Picture(
        attach_meta(described),
        ImageContent(type="image", data=data, mime_type=mime_type),
    )
