"""What an answer about a map shows, for the page that draws it in the chat.

The answer is written as it is for any client. A ``Drawing`` handed along takes
down the places and the way it names, so that the map shows what the text says.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Protocol, Sequence, Tuple

Point = Tuple[float, float]

# What people say around a question when they want to see the answer.
_ON_A_MAP = re.compile(r" on (?:a|the) map$", re.IGNORECASE)
_MAP_OF = re.compile(r"^(?:show me )?(?:(?:a|the) )?map of |^show me ", re.IGNORECASE)
_SHOW = re.compile(r"^show (?:me )?", re.IGNORECASE)
_ABOUT = re.compile(r"^(?:tell me about|what is|what['’]s) ", re.IGNORECASE)


def without_the_map(query: str) -> str:
    """The question in "show me cafes near West on a map"."""
    asked = " ".join(query.split()).rstrip("? ") or query
    plain = _ON_A_MAP.sub("", asked)
    if plain != asked:
        # Without that ending it may begin a name: Show Low is a town.
        plain = _SHOW.sub("", plain)
    return _MAP_OF.sub("", plain)


def place_in(query: str) -> str:
    """The place in a query that asks nothing a map answers: "what is West"."""
    return _ABOUT.sub("", query)


class Listed(Protocol):
    """A place in a list, as the answers write one."""

    @property
    def label(self) -> str:
        """Its name."""

    @property
    def kind(self) -> str:
        """What it is."""

    @property
    def lat(self) -> float:
        """Its latitude."""

    @property
    def lon(self) -> float:
        """Its longitude."""


class Drawing:
    """The places and the line an answer is about."""

    def __init__(self) -> None:
        """Start with nothing on it."""
        self.places: List[Dict[str, Any]] = []
        self.line: Sequence[Point] = ()

    def mark(self, name: str, kind: str, at: Point, *, main: bool = False) -> None:
        """Add a place. ``main`` is the one that was asked about."""
        place: Dict[str, Any] = {
            "name": name,
            "kind": kind,
            "lat": round(at[0], 5),
            "lon": round(at[1], 5),
        }
        if main:
            place["main"] = True
        self.places.append(place)

    def mark_listed(self, items: Iterable[Listed]) -> None:
        """Add the places of a list. One without a name says so in the text."""
        for item in items:
            name = "" if item.label == "Unnamed" else item.label
            self.mark(name, item.kind, (item.lat, item.lon))

    def data(self, archive: str) -> Dict[str, Any]:
        """The drawing as the page takes it.

        The line is whole numbers of 0.00001 degrees, latitude and longitude in
        turn, each the difference from the one before. Some chats show the model
        this too, and written out in full a long way would be most of an answer.
        """
        line: List[int] = []
        before = (0, 0)
        for lat, lon in self.line:
            spot = (round(lat * 1e5), round(lon * 1e5))
            line += [spot[0] - before[0], spot[1] - before[1]]
            before = spot
        return {"archive": archive, "places": self.places, "line": line}
