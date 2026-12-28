"""Answer "what is near X" from the tiles of an OpenStreetMap archive.

No page of a map archive lists what is around a place and no index holds it, so
the question is answered by reading the tiles around the place and measuring.
``map_entries`` decodes a tile; this module reads the question, decides which
features it asks for, and orders them by distance. It takes a function that
reads a tile, so it knows nothing about archives.
"""

from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from collections import Counter
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from openzim_mcp.map_entries import (
    _LINE,
    _MAX_ZOOM,
    _POINT,
    TILE_ERRORS,
    _decode_tile,
    _Feature,
    _kind,
    _label,
    _path_vertices,
    _rank,
    _Tile,
    _tiles_above,
)
from openzim_mcp.map_view import Drawing

logger = logging.getLogger(__name__)

# Bytes of the tile at a path, or ``None`` when the archive has no such tile.
ReadTile = Callable[[str], Optional[bytes]]
Point = Tuple[float, float]

_MAX_QUESTION_CHARS = 200
_EARTH_RADIUS_M = 6_371_008.8

# --- Reading the question --------------------------------------------------

# "35.898, 14.512". With only a space between them, numbers this exact are a
# position, and "20 12" is not.
_COORDINATES_RE = re.compile(
    r"\(?(-?\d{1,2}(?:\.\d{1,20})?)\s?[,;]\s?(-?\d{1,3}(?:\.\d{1,20})?)\)?"
    r"|(-?\d{1,2}\.\d{3,20}) (-?\d{1,3}\.\d{3,20})"
)
# "35.898 N, 14.512 E" and "35°53'52.8\"N 14°30'43.2\"E", without the spaces.
_ANGLE = (
    r"([NSEW])?(\d{1,3}(?:\.\d{1,20})?)°?(?:(\d{1,2}(?:\.\d{1,20})?)')?"
    r"(?:(\d{1,2}(?:\.\d{1,20})?)(?:\"|''))?([NSEW])?"
)
_COMPASS_RE = re.compile(rf"\(?{_ANGLE}[,;]?{_ANGLE}\)?")
_SAME_MARKS = str.maketrans(
    {0x2212: "-", 0x2032: "'", 0x2019: "'", 0x2033: '"', 0x201D: '"', 0xBA: chr(0xB0)}
)
_LEADS = (
    ("where", "can", "i", "find"),
    ("where", "is"),
    ("where", "are"),
    ("where's",),
    ("what", "is"),
    ("what", "are"),
    ("what's",),
    ("are", "there"),
    ("is", "there"),
    ("search", "for"),
    ("show", "me"),
    ("give", "me"),
    ("find", "me"),
    ("show",),
    ("list",),
    ("find",),
    ("which",),
    ("what",),
)
_FILLERS = frozenset({"a", "all", "an", "any", "some", "the", "there"})
_TRAILERS = frozenset({"are", "is", "located", "that", "there"})
_NEAREST = frozenset({"closest", "nearest"})
# What can stand between "the nearest hospital" and what it is the nearest to.
_NEAREST_TO = frozenset("around at by from in near of on to".split())
_MOST_WORDS_IN_A_KIND = 4
# Where somebody is, which nothing here knows.
HERE = frozenset(
    "current location|here|me|my current location|my home|my hotel|my house"
    "|my location|my place|my position|us|where i am".split("|")
)
_NEAR = (
    ("close", "to"),
    ("closest", "to"),
    ("near", "to"),
    ("nearest", "to"),
    ("next", "to"),
    ("around",),
    ("near",),
)


# What can come before "from" or "to" in a question about the way there, and how
# the words that make it one say to travel.
_ROUTE_WORDS = frozenset(
    "a an best can distance do does far fastest find for give how i is it long me most "
    "one quickest shortest should show take the there time to we what what's would "
    "you".split()
)
_ROUTE_HEADS = {
    **dict.fromkeys(("directions", "get", "go", "journey", "route", "travel"), ""),
    **dict.fromkeys(("trip", "way"), ""),
    **dict.fromkeys(("drive", "driving"), "car"),
    **dict.fromkeys(("hike", "hiking", "walk", "walking"), "foot"),
    **dict.fromkeys(("bike", "biking", "cycle", "cycling"), "bike"),
}
_ROUTE_TAILS = {
    ("by", "bicycle"): "bike",
    ("by", "bike"): "bike",
    ("by", "car"): "car",
    ("by", "foot"): "foot",
    ("cycling",): "bike",
    ("driving",): "car",
    ("on", "foot"): "foot",
    ("walking",): "foot",
}


class MapQuestion(NamedTuple):
    """What a query asks of a map.

    ``ask`` is "near", "in", "where", "far" or "route". ``place`` is where to
    start. ``what`` is the kind of place wanted there; for "far" and "route" it
    is the place to start from, ``place`` is the other end, and ``mode`` is how
    to travel a route: "car", "foot" or "bike".

    ``unsure`` says that either name may go on past the "and" between them:
    "between Elephant and Castle and Kings Cross".
    """

    ask: str
    what: str
    place: str
    mode: str = ""
    unsure: bool = False

    @property
    def readings(self) -> List["MapQuestion"]:
        """The question, and what else its words can mean."""
        if not self.unsure:
            return [self]
        parts = f"{self.what} and {self.place}".split(" and ")
        return [
            self._replace(what=" and ".join(parts[:at]), place=" and ".join(parts[at:]))
            for at in range(1, len(parts))
        ]


def parse_map_question(query: str) -> Optional[MapQuestion]:
    """Read a question about a map, or ``None`` when the query is not one.

    Matching is word by word, so its cost grows with the length of the query
    and nothing else.
    """
    words = query.replace(chr(0x2019), "'").split()
    text = " ".join(words).rstrip(" ?.!")
    if not text or len(text) > _MAX_QUESTION_CHARS:
        return None
    if parse_coordinates(text):
        return MapQuestion("near", "", text)
    words = text.split()
    low = [word.lower() for word in words]
    route = _route_question(words, low)
    if route:
        return route
    if "distance" in low[:4] or low[:2] == ["how", "far"]:
        return _far_question(words, low)
    lead = next((lead for lead in _LEADS if tuple(low[: len(lead)]) == lead), ())
    start = len(lead)
    while start < len(low) and low[start] in _FILLERS:
        start += 1
    if start == len(low):
        return None

    if low[start] in _NEAREST:
        nearest = _nearest_question(words[start + 1 :])
        if nearest:
            return nearest
    for at in range(start, len(low)):
        size = next((len(n) for n in _NEAR if tuple(low[at : at + len(n)]) == n), 0)
        if size:
            place = words[at + size :]
            if at == start and not lead and " ".join(place).lower() in HERE:
                # "Close to me" is a song. "What is close to me" is a question.
                return None
            return _question("near", words[start:at], place)
        if low[at] == "at" and parse_coordinates(" ".join(words[at + 1 :])):
            return _question("near", words[start:at], words[at + 1 :])
        if low[at] == "in":
            what = " ".join(words[start:at])
            asks_what = not what and lead[:1] in (("what",), ("what's",))
            # "Italian restaurants in X" asks for a kind; "history in X" does not.
            if asks_what or is_kind(what) or is_kind(what.rpartition(" ")[2]):
                return _question("in", words[start:at], words[at + 1 :])
    if lead[:1] in (("where",), ("where's",)):
        return _question("where", [], words[len(lead) :])
    return None


def _nearest_question(words: List[str]) -> Optional[MapQuestion]:
    """What follows "nearest": "hospital from Mosta", "hospital Mosta", "hospital".

    With nothing to start from, that is where somebody is.
    """
    low = [word.lower().strip(",") for word in words]
    for size in range(min(len(low), _MOST_WORDS_IN_A_KIND), 0, -1):
        if is_kind(" ".join(low[:size])) or is_kind(low[size - 1]):
            place = words[size:]
            if place and low[size] in _NEAREST_TO:
                place = place[1:]
            return _question("near", [_name(words[:size])], place or ["here"])
    if "to" in low[1:]:
        at = low.index("to", 1)
        return _question("near", words[:at], words[at + 1 :])
    return None


def _route_question(words: List[str], low: List[str]) -> Optional[MapQuestion]:
    """ "directions from A to B", "how do I get to B from A", "walk from A to B"."""
    words, low, said = _without_the_mode(words, low)
    tail = next((t for t in _ROUTE_TAILS if tuple(low[-len(t) :]) == t), ())
    end = len(low) - len(tail)
    mode, asked = _ROUTE_TAILS.get(tail, said), False
    for at in range(end):
        word = low[at]
        # "How to get to B by bike" says "to" before what it asks for.
        if word in ("between", "from") and (asked or tail) or word == "to" and asked:
            return _route_ends(word, words[at + 1 : end], mode or "car")
        if word in _ROUTE_HEADS:
            mode, asked = mode or _ROUTE_HEADS[word], True
        elif word not in _ROUTE_WORDS:
            # "Directions Valletta to Mdina" leaves the "from" out.
            if at and low[at - 1] in ("directions", "route") and "to" in low[at:end]:
                return _route_ends("from", words[at:end], mode or "car")
            return None
    return None


def _without_the_mode(
    words: List[str], low: List[str]
) -> Tuple[List[str], List[str], str]:
    """The words without "by bike", where that comes before the two places."""
    until = min(
        (low.index(w) for w in ("between", "from", "to") if w in low), default=0
    )
    for at in range(until - 1):
        mode = _ROUTE_TAILS.get((low[at], low[at + 1]))
        if mode:
            return words[:at] + words[at + 2 :], low[:at] + low[at + 2 :], mode
    return words, low, ""


def _name(words: Sequence[str]) -> str:
    return " ".join(words).strip(" ,")


def _route_ends(first: str, words: List[str], mode: str) -> Optional[MapQuestion]:
    """The two places after "from", "to" or "between"."""
    low = [word.lower() for word in words]
    split = {"between": "and", "from": "to", "to": "from"}[first]
    if split in low[1:-1]:
        at = low.index(split, 1)
        ends = _name(words[:at]), _name(words[at + 1 :])
        unsure = split == "and" and split in low[at + 1 :]
        if first == "to":
            ends = ends[::-1]
        return MapQuestion("route", *ends, mode, unsure)
    if first == "to" and words:
        return MapQuestion("route", "", _name(words), mode)
    return None


def _far_question(words: List[str], low: List[str]) -> Optional[MapQuestion]:
    """ "how far is A from B", "distance from A to B", "distance between A and B"."""
    start = low.index("distance") + 1 if "distance" in low[:4] else 2
    while start < len(low) and low[start] in ("away", "is", "it", "to"):
        start += 1
    if start == len(low):
        return None
    if low[start] in ("from", "between"):
        start += 1
    # "How far is Elephant and Castle from Bank": the "and" is in a name there.
    for split in ("from", "to", "and"):
        if split in low[start + 1 : -1]:
            at = low.index(split, start + 1)
            one, other = _name(words[start:at]), _name(words[at + 1 :])
            if split == "from":
                one, other = other, one
            unsure = split == "and" and split in low[at + 1 :]
            return MapQuestion("far", one, other, "", unsure)
    return None


def _question(
    ask: str, what: Sequence[str], place: Sequence[str]
) -> Optional[MapQuestion]:
    if not place:
        return None
    kept = list(what)
    while kept and kept[-1].lower() in _TRAILERS:
        kept.pop()
    while kept and kept[0].lower() in _NEAREST:
        kept.pop(0)
    return MapQuestion(ask, " ".join(kept), " ".join(place))


def parse_coordinates(text: str) -> Optional[Point]:
    """``(latitude, longitude)`` written as two numbers, or ``None``."""
    text = text.translate(_SAME_MARKS).strip(" ,")
    match = _COORDINATES_RE.fullmatch(text)
    if match:
        lat, lon = (float(number) for number in match.groups() if number)
    else:
        angles = _by_compass("".join(text.split()))
        if angles is None:
            return None
        lat, lon = angles
    return (lat, lon) if abs(lat) <= 85 and abs(lon) <= 180 else None


def _by_compass(text: str) -> Optional[Point]:
    """A position that says which way it counts, in either order."""
    match = _COMPASS_RE.fullmatch(text.upper())
    if not match:
        return None
    found: Dict[bool, float] = {}
    for before, degrees, minutes, seconds, after in (
        match.groups()[:5],
        match.groups()[5:],
    ):
        letter = before or after
        if not letter or (before and after):
            return None
        angle = float(degrees) + float(minutes or 0) / 60 + float(seconds or 0) / 3_600
        found[letter in "NS"] = -angle if letter in "SW" else angle
    return (found[True], found[False]) if len(found) == 2 else None


# Letters that NFKD leaves whole although a keyboard without them drops the mark.
_PLAIN_LETTERS = str.maketrans(
    {
        0x127: "h",  # h with stroke
        0x131: "i",  # dotless i
        0x142: "l",  # l with stroke
        0x111: "d",  # d with stroke
        0xF8: "o",  # o with stroke
        0xE6: "ae",
        0x153: "oe",
        0xF0: "d",  # eth
        0xFE: "th",  # thorn
    }
)
_ABBREVIATIONS = {"st": "saint", "mt": "mount"}
# What closes the name of a street: "Church St", "Old Mill Rd".
_AT_THE_END = {
    "ave": "avenue",
    "blvd": "boulevard",
    "ln": "lane",
    "rd": "road",
    "sq": "square",
    "st": "street",
}
# Part of a word: an apostrophe, or the letter that stands for one in Hawaiian.
_WITHIN_WORDS = dict.fromkeys(map(ord, "'`\u00b4\u2018\u2019\u02bb\u02bc\u02be\u02bf"))


def _is_an_accent(ch: str) -> bool:
    """Whether a mark can be left out of a word without making another one.

    In Hindi or Japanese it is a sound of its own, and has a class from 7 to 9
    or above 100.
    """
    kind = unicodedata.combining(ch)
    return kind == 1 or 10 <= kind <= 36 or kind >= 200


def fold_name(name: str) -> str:
    """``name`` as it compares: no case, accents or punctuation, "St" in full."""
    text = unicodedata.normalize("NFKD", name.casefold()).translate(_PLAIN_LETTERS)
    text = "".join(ch for ch in text if not _is_an_accent(ch))
    words = "".join(
        ch if ch.isalnum() or unicodedata.category(ch)[0] == "M" else " "
        for ch in text.translate(_WITHIN_WORDS)
    ).split()
    if len(words) > 1:
        words[-1] = _AT_THE_END.get(words[-1], words[-1])
    return " ".join(_ABBREVIATIONS.get(word, word) for word in words)


# --- Kinds of place --------------------------------------------------------

# Everyday words for what OpenStreetMap calls something else. A value starting
# with "@" is a tile layer and one starting with "!" is ruled out; any other
# matches a feature's class or subclass.
_SIGHTS = "attraction castle gallery monument museum ruins theatre viewpoint zoo"
SIGHTS = frozenset(_SIGHTS.split())
_PEAKS = "@mountain_peak !arete !cliff !ridge !saddle"
_KINDS: Dict[str, str] = {
    "accommodation": "lodging hotel hostel guest_house motel",
    "airport": "@aerodrome_label aerodrome",
    "basketball court": "basketball",
    "bathroom": "toilets",
    "bicycle shop": "bicycle",
    "bike parking": "bicycle_parking",
    "bike rental": "bicycle_rental",
    "bike shop": "bicycle",
    "bookshop": "books",
    "bookstore": "books",
    "bus station": "bus_station",
    "bus stop": "bus_stop",
    "camp ground": "campsite camp_site caravan_site",
    "campground": "campsite camp_site caravan_site",
    "campsite": "campsite camp_site caravan_site",
    "car dealer": "car",
    "car park": "parking",
    "car repair": "car_repair",
    "cash machine": "atm",
    "castle": "castle fort",
    "cemetery": "cemetery grave_yard",
    "chemist": "pharmacy chemist",
    "church": "christian church church_cathedral",
    "city": "city",
    "city hall": "town_hall townhall",
    "clothes shop": "clothes clothing_store",
    "coffee": "cafe coffee coffee_shop",
    "coffee shop": "cafe coffee coffee_shop",
    "consulate": "diplomatic embassy",
    "convenience store": "convenience convenience_store",
    "dentist": "dentist",
    "diy store": "hardware doityourself",
    "doctor": "doctors doctor clinic",
    "drugstore": "pharmacy chemist",
    "electronics store": "electronics computer",
    "embassy": "diplomatic embassy",
    "estate agent": "estate_agent",
    "ferry": "ferry_terminal",
    "filling station": "fuel gas_station !charging_station",
    "food": "restaurant cafe fast_food food_court",
    "football field": "soccer american_football",
    "football pitch": "soccer",
    "gallery": "gallery art_gallery",
    "garage": "car_repair",
    "gas station": "fuel gas_station !charging_station",
    "gift shop": "gift",
    "graveyard": "cemetery grave_yard",
    "grocery": "grocery supermarket convenience greengrocer",
    "grocery store": "grocery supermarket convenience greengrocer",
    "gym": "fitness_centre sports_centre gym",
    "hardware store": "hardware doityourself",
    "hill": _PEAKS,
    # Tiles count clinics among them, down to a place for vaccinations.
    "hospital": "hospital !clinic !doctors !nursing_home",
    "hotel": "hotel",
    "jeweller": "jewelry",
    "jewellery shop": "jewelry",
    "lake": "lake",
    "liquor store": "alcohol alcohol_shop wine",
    "mechanic": "car_repair",
    "metro station": "subway subway_entrance",
    "mosque": "muslim mosque",
    "mountain": _PEAKS,
    "mountain hut": "alpine_hut wilderness_hut",
    "movie theater": "cinema",
    "neighborhood": "suburb quarter neighbourhood",
    "neighbourhood": "suburb quarter neighbourhood",
    "off licence": "alcohol alcohol_shop wine",
    "park": "@park park",
    "peak": _PEAKS,
    "pet shop": "pet",
    "petrol station": "fuel gas_station !charging_station",
    "pharmacy": "pharmacy chemist",
    "picnic area": "picnic_site picnic_table",
    "place of worship": "place_of_worship",
    "place to eat": "restaurant cafe fast_food food_court",
    "place to stay": "lodging hotel hostel guest_house motel",
    "police station": "police",
    "pool": "swimming_pool swimming",
    "pub": "pub beer",
    "railway station": "station halt",
    "restroom": "toilets",
    "river": "river",
    "road": "@transportation_name",
    "shoe shop": "shoes",
    "shop": "shop grocery clothing_store alcohol_shop butcher bakery supermarket",
    "sight": _SIGHTS,
    "soccer field": "soccer",
    "soccer pitch": "soccer",
    "station": "station halt bus_station",
    "store": "shop grocery clothing_store alcohol_shop butcher bakery supermarket",
    "street": "@transportation_name",
    "subway station": "subway subway_entrance",
    "synagogue": "jewish synagogue",
    "temple": "hindu buddhist temple",
    "tennis court": "tennis",
    "theater": "theatre",
    "thing to do": _SIGHTS,
    "thing to see": _SIGHTS,
    "toilet": "toilets",
    "tourist attraction": _SIGHTS,
    "town": "town city",
    "town hall": "town_hall townhall",
    "train station": "station halt",
    "tram stop": "tram_stop",
    "vet": "veterinary",
    "village": "village hamlet",
    "water fountain": "drinking_water",
    "wc": "toilets",
    "wine shop": "wine alcohol",
}
# Words that are already the tag.
_PLAIN_KINDS = frozenset(
    "arts_centre artwork atm attraction bakery bank bar bay beach bench "
    "bicycle_parking bicycle_rental butcher cafe canal charging_station "
    "cinema cliff clinic college community_centre courthouse department_store "
    "dog_park drinking_water fast_food ferry_terminal fire_station florist "
    "fuel furniture garden garden_centre golf_course government guest_house "
    "hairdresser hamlet harbor hostel ice_cream island kindergarten "
    "kiosk laundry lawyer library mall marina marketplace memorial monument "
    "motel museum newsagent nightclub optician parcel_locker parking pier "
    "pitch playground police post_box post_office quarter recycling "
    "restaurant ruins school shelter sports_centre stadium suburb supermarket "
    "swimming_pool taxi telephone theatre toilets tram_stop travel_agency "
    "university veterinary viewpoint water waterfall zoo".split()
)
# What a coarser tile lists in full too, so a wide area can be read in a few
# tiles. Most villages and peaks are left out there.
_FAR_LAYERS = frozenset({"aerodrome_label"})
_FAR_TAGS = frozenset({"aerodrome", "city", "town"})
TOWN_CLASSES = frozenset(
    "city hamlet island neighbourhood quarter suburb town village".split()
)
_FAR_ZOOM = 10
_STREET_LAYER = "transportation_name"
# What these name is a line or an area, cut at the edge of each tile.
CUT_LAYERS = frozenset({_STREET_LAYER, "park", "water_name", "waterway"})
_NAMED_LAYERS = frozenset(
    {
        "aerodrome_label",
        "mountain_peak",
        "park",
        "place",
        "poi",
        _STREET_LAYER,
        "water_name",
        "waterway",
    }
)


class _Wanted(NamedTuple):
    """Which features a question asks for. Nothing set means all of them."""

    tags: FrozenSet[str] = frozenset()
    layers: FrozenSet[str] = frozenset()
    without: FrozenSet[str] = frozenset()
    name: str = ""

    def zoom(self) -> int:
        far = self.layers <= _FAR_LAYERS and self.tags <= _FAR_TAGS
        return _FAR_ZOOM if far and (self.layers or self.tags) else _MAX_ZOOM

    def is_listed_as(self, kind: str) -> bool:
        """Whether a kind was asked for in the words it is listed by.

        "Jewelry shops" is no kind of its own here, but it reads as one there.
        """
        return bool(self.name) and singular(self.name) in kind

    def is_part_of(self, label: str) -> bool:
        """Whether a name has what was asked for in it."""
        return bool(self.name) and self.name in fold_name(label)

    def matches(self, feature: _Feature, label: str) -> bool:
        if self.name:
            return self.is_part_of(label) or self.is_listed_as(
                fold_name(_kind(feature))
            )
        if feature.layer in self.layers:
            return bool(label) and feature.tags.get("class") not in self.without
        if not self.tags:
            return bool(label) and not self.layers
        if feature.tags.get("subclass") in self.without:
            return False
        for key in ("class", "subclass"):
            # A pitch for several sports lists them: "soccer;lacrosse".
            if not self.tags.isdisjoint(str(feature.tags.get(key)).split(";")):
                return True
        return False


def _kind_tags(what: str) -> Optional[str]:
    phrase = _fold_kind(what)
    for candidate in (phrase, singular(phrase)):
        if candidate in _KINDS:
            return _KINDS[candidate]
        tag = candidate.replace(" ", "_")
        if tag in _PLAIN_KINDS:
            return tag
    return None


def _fold_kind(what: str) -> str:
    phrase = fold_name(what)
    return phrase.replace("places ", "place ").replace("things ", "thing ")


def is_kind(what: str) -> bool:
    """Whether ``what`` names a kind of place, such as "cafes"."""
    return _kind_tags(what) is not None


def singular(phrase: str) -> str:
    if phrase.endswith("ies"):
        return phrase[:-3] + "y"
    if phrase.endswith(("ches", "shes", "sses", "xes")):
        return phrase[:-2]
    if phrase.endswith("s") and not phrase.endswith("ss"):
        return phrase[:-1]
    return phrase


def _wanted(what: str) -> _Wanted:
    if not what:
        return _Wanted()
    tags = _kind_tags(what)
    if tags is None:
        return _Wanted(name=_fold_kind(what))
    parts = tags.split()
    return _Wanted(
        tags=frozenset(part for part in parts if part[0] not in "@!"),
        layers=frozenset(part[1:] for part in parts if part[0] == "@"),
        without=frozenset(part[1:] for part in parts if part[0] == "!"),
    )


# --- Measuring -------------------------------------------------------------

# Rings of tiles read around the one that holds the point. Three rings of
# zoom-14 tiles reach about 6 km at mid latitudes and take under a second.
_MAX_RINGS = 3
# Further out than this a tile is wider than any "near", and every map has the
# tiles of the whole world at the first few levels.
_MIN_ZOOM = 8


class Nearby(NamedTuple):
    """One feature, where it is nearest to the point asked about."""

    label: str
    kind: str
    metres: float
    lat: float
    lon: float
    decimals: int
    layer: str


class Found(NamedTuple):
    """Every match within ``radius_m``, nearest first, and what else is there.

    With no ``radius_m`` they come from the index of the whole map, and are
    ``complete`` when there are no others on it.
    """

    features: List[Nearby]
    radius_m: Optional[float]
    kinds: Counter[str]
    complete: bool = True


class OnMap(Protocol):
    """One thing in the index of a map."""

    @property
    def label(self) -> str: ...  # noqa: D102
    @property
    def kind(self) -> str: ...  # noqa: D102
    @property
    def layer(self) -> str: ...  # noqa: D102
    @property
    def lat(self) -> float: ...  # noqa: D102
    @property
    def lon(self) -> float: ...  # noqa: D102


# The nearest of a kind from the index, or ``None`` when the map has no index.
LookFurther = Callable[[Point, "_Wanted", int], Optional[Sequence[OnMap]]]
# A street in the index is one point somewhere along it.
_SAME_STREET_M = 10_000


def nearest_features(
    lat: float,
    lon: float,
    what: str,
    read: ReadTile,
    *,
    enough: int = 20,
    too_few: Optional[int] = None,
    look_further: Optional[LookFurther] = None,
) -> Optional[Found]:
    """What is around a point, or ``None`` when no tile shows it.

    Tiles are read a ring at a time until ``enough`` matches are certain to be
    the nearest ones. Only matches inside the reported radius are returned:
    past it, a nearer one could sit on a tile that was not read. With fewer than
    ``too_few`` of them, or than ``enough``, ``look_further`` finds the rest.
    """
    wanted = _wanted(what)
    for home in _tiles_above(lat, lon, wanted.zoom()):
        if home.z < _MIN_ZOOM:
            break
        found = _search_around(home, (lat, lon), wanted, read, enough)
        if found is None:
            continue
        # Streets are a line of their own under a list of everything.
        listed = sum(1 for f in found.features if what or f.layer != _STREET_LAYER)
        if look_further is None or listed >= (too_few or enough):
            return found
        ask_for = enough + len(found.features)
        more = look_further((lat, lon), wanted, ask_for)
        if more is None:
            return found
        return _with_the_rest(found, (lat, lon), more, len(more) < ask_for)
    return None


def _with_the_rest(
    found: Found, origin: Point, more: Sequence[OnMap], complete: bool
) -> Found:
    """``found`` on the tiles, then what the index has beyond them."""
    features = list(found.features)
    cut = [item for item in features if item.layer in CUT_LAYERS]
    for item in more:
        at = item.lat, item.lon
        distance = metres(origin, at)
        if distance <= (found.radius_m or 0) or any(
            (item.layer, item.label) == (known.layer, known.label)
            and metres(at, (known.lat, known.lon)) < _SAME_STREET_M
            for known in cut
        ):
            continue
        features.append(
            Nearby(item.label or "Unnamed", item.kind, distance, *at, 5, item.layer)
        )
    return Found(features, None, found.kinds, complete)


def _search_around(
    home: _Tile, origin: Point, wanted: _Wanted, read: ReadTile, enough: int
) -> Optional[Found]:
    """Matches on the tiles around ``home``; ``None`` when none of them exist."""
    here = _pixels(home.z, *origin)
    n = 2**home.z
    tile_m = 2 * math.pi * _EARTH_RADIUS_M / n * math.cos(math.radians(origin[0]))
    everything = wanted == _Wanted()
    best: Dict[Tuple[str, ...], Nearby] = {}
    kinds: Counter[str] = Counter()
    inside: List[Nearby] = []
    radius = 0.0
    seen = False
    for ring in range(_MAX_RINGS + 1):
        for tile in _ring(home, ring):
            content = read(tile.path)
            if content is None:
                continue
            seen = True
            for item in _measure(tile, content, here, origin, wanted, kinds):
                key: Tuple[str, ...] = (item.layer, item.label)
                if item.layer not in CUT_LAYERS:
                    key += (item.kind, f"{item.lat:.5f}", f"{item.lon:.5f}")
                if key not in best or item.metres < best[key].metres:
                    best[key] = item
        # How far it is to the nearest edge of the square of tiles read so far.
        edges = [here[0] - (home.x - ring), home.x + ring + 1 - here[0]]
        if home.y - ring > 0:
            edges.append(here[1] - (home.y - ring))
        if home.y + ring + 1 < n:
            edges.append(home.y + ring + 1 - here[1])
        radius = min(edges) * tile_m
        inside = [item for item in best.values() if item.metres <= radius]
        # Streets are a line of their own under a list of everything.
        listed = [i for i in inside if not everything or i.layer != _STREET_LAYER]
        if len(listed) >= enough:
            break
    if not seen:
        return None
    inside.sort(key=lambda item: (item.metres, item.label))
    return Found(inside, radius, kinds)


def _ring(home: _Tile, ring: int) -> Iterator[_Tile]:
    """Tiles ``ring`` steps from ``home``. A column may run past the date line."""
    n = 2**home.z
    for dy in range(-ring, ring + 1):
        for dx in range(-ring, ring + 1):
            if max(abs(dx), abs(dy)) == ring and 0 <= home.y + dy < n:
                yield _Tile(home.z, home.x + dx, home.y + dy)


def _measure(
    tile: _Tile,
    content: bytes,
    here: Point,
    origin: Point,
    wanted: _Wanted,
    kinds: Counter[str],
) -> Iterator[Nearby]:
    """The wanted features of one tile. Counts the kinds of all of them."""
    for feature in features_of(content, _NAMED_LAYERS):
        label = _label(feature.tags)
        is_wanted = wanted.matches(feature, label)
        is_counted = bool(label) and feature.layer == "poi"
        if not (is_wanted or is_counted):
            continue
        spot = _spot_on(tile, feature, here[0] - tile.x, here[1] - tile.y)
        if spot is None:
            continue
        if is_counted:
            kinds[_kind(feature)] += 1
        if not is_wanted:
            continue
        lat, lon = spot
        yield Nearby(
            label or "Unnamed",
            _kind(feature),
            metres(origin, (lat, lon)),
            lat,
            (lon + 180) % 360 - 180,
            tile.decimals,
            feature.layer,
        )


def features_of(content: bytes, layers: FrozenSet[str]) -> List[_Feature]:
    """The features of a tile, or none when it cannot be read."""
    try:
        return _decode_tile(content, layers)
    except TILE_ERRORS as e:
        logger.debug("unreadable map tile: %s", e)
        return []


def _spot_on(tile: _Tile, feature: _Feature, x: float, y: float) -> Optional[Point]:
    """Where a feature is nearest to a point given in fractions of the tile."""
    extent = feature.extent
    try:
        spot = _nearest_spot(feature, x * extent, y * extent)
        return tile.position(spot[0] / extent, spot[1] / extent) if spot else None
    except TILE_ERRORS as e:
        logger.debug("unreadable map feature: %s", e)
        return None


def _nearest_spot(feature: _Feature, px: float, py: float) -> Optional[Point]:
    """The point of a feature closest to ``px, py``, in tile units.

    A point in the buffer around the tile belongs to the neighbour, which lists
    it, so it is ``None`` here. An area that holds the point is where it is.
    """
    extent = feature.extent
    best: Optional[Point] = None
    best_distance = math.inf
    last: Optional[Tuple[int, int]] = None
    ring_start: Optional[Tuple[int, int]] = None
    holds = False
    segments: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []
    for starts, x, y in _path_vertices(feature.geometry):
        if feature.kind == _POINT:
            if not (0 <= x < extent and 0 <= y < extent):
                continue
            segments.append(((x, y), (x, y)))
        elif starts:
            if ring_start and last and feature.kind != _LINE:
                segments.append((last, ring_start))
            ring_start = (x, y)
        elif last:
            segments.append((last, (x, y)))
        last = (x, y)
    if ring_start and last and feature.kind != _LINE and feature.kind != _POINT:
        segments.append((last, ring_start))
    for (ax, ay), (bx, by) in segments:
        dx, dy = bx - ax, by - ay
        length = dx * dx + dy * dy
        along = ((px - ax) * dx + (py - ay) * dy) / length if length else 0.0
        along = min(1.0, max(0.0, along))
        x_, y_ = ax + along * dx, ay + along * dy
        distance = (x_ - px) ** 2 + (y_ - py) ** 2
        if distance < best_distance:
            best, best_distance = (x_, y_), distance
        if (ay > py) != (by > py) and px < dx * (py - ay) / dy + ax:
            holds = not holds
    if holds and feature.kind not in (_POINT, _LINE):
        return px, py
    return best


def _pixels(z: int, lat: float, lon: float) -> Point:
    """A position in tiles from the map's top left corner."""
    n = 2**z
    mercator = math.asinh(math.tan(math.radians(lat)))
    return (lon + 180) / 360 * n % n, (1 - mercator / math.pi) / 2 * n


def metres(a: Point, b: Point) -> float:
    """How far apart two positions are, over the ground in a straight line."""
    lat_a, lat_b = math.radians(a[0]), math.radians(b[0])
    half = (
        math.sin((lat_b - lat_a) / 2) ** 2
        + math.cos(lat_a)
        * math.cos(lat_b)
        * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(half)))


def metres_between(a: "NamedPlace", b: "NamedPlace") -> float:
    return metres(a.point, b.point)


def _direction(a: Point, b: Point) -> str:
    lat_a, lat_b = math.radians(a[0]), math.radians(b[0])
    dlon = math.radians(b[1] - a[1])
    bearing = math.degrees(
        math.atan2(
            math.sin(dlon) * math.cos(lat_b),
            math.cos(lat_a) * math.sin(lat_b)
            - math.sin(lat_a) * math.cos(lat_b) * math.cos(dlon),
        )
    )
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(bearing / 45) % 8]


def how_far(a: Point, b: Point) -> str:
    """How far ``b`` is from ``a`` and which way: "1.2 km NE"."""
    return f"{_distance(metres(a, b))} {_direction(a, b)}"


def _distance(metres: float) -> str:
    if metres < 100:
        return f"{metres:.0f} m"
    if metres < 995:
        return f"{round(metres, -1):.0f} m"
    return f"{metres / 1000:.1f} km"


# --- Finding a place on the tiles ------------------------------------------


class NamedPlace(NamedTuple):
    """A place a question starts from. ``near`` is the town it is in or by."""

    label: str
    kind: str
    lat: float
    lon: float
    near: str = ""

    @property
    def described(self) -> str:
        kind = f" ({self.kind})" if self.kind else ""
        near = f", near {self.near}" if self.near else ""
        return f"{self.label}{kind}{near}"

    @property
    def point(self) -> Point:
        return self.lat, self.lon


_MOST_SECONDS_FOR_LABELS = 5.0


def places_named(
    name: str,
    tiles: Sequence[Tuple[_Tile, bytes]],
    classes: Optional[FrozenSet[str]] = None,
) -> List[NamedPlace]:
    """Places called ``name`` in any language, the most important first.

    Not every town has a page of its own: on Kiwix's map of Lebanon, 14 cities
    have none. With ``classes``, only place labels of those classes count.

    Real tiles take two seconds at most. Ones that never end are left at some
    point, with what was found until then.
    """
    until = time.monotonic() + _MOST_SECONDS_FOR_LABELS
    wanted = fold_name(name)
    layers = _NAMED_LAYERS - {"poi", _STREET_LAYER}
    if classes is not None:
        layers = frozenset({"place"})
    # Most languages write a name the same way, on every tile that shows it.
    is_wanted: Dict[Any, bool] = {}

    def matches(value: Any) -> bool:
        if value not in is_wanted:
            is_wanted[value] = fold_name(str(value)) == wanted
        return is_wanted[value]

    found: List[Tuple[int, float, NamedPlace]] = []
    for tile, content in tiles:
        if time.monotonic() > until:
            logger.warning("the labels of a map take too long to read")
            break
        for feature in features_of(content, layers):
            tags = feature.tags
            if classes is not None and tags.get("class") not in classes:
                continue
            if not any(
                matches(value) for key, value in tags.items() if key.startswith("name")
            ):
                continue
            spot = _spot_on(tile, feature, 0.5, 0.5)
            if spot is None:
                continue
            place = NamedPlace(_label(tags), _kind(feature), *spot)
            order = 0 if feature.layer == "place" else 1
            found.append((order, _rank(tags), place))
    found.sort(key=lambda item: item[:2])
    # The same place shows on neighbouring tiles.
    return distinct_places([place for _order, _rank_, place in found])


def distinct_places(places: Sequence[NamedPlace]) -> List[NamedPlace]:
    """``places`` in order, without a second one for the same spot."""
    kept: List[NamedPlace] = []
    for place in places:
        if all(metres_between(place, other) > 1_000 for other in kept):
            kept.append(place)
    return kept


# --- Writing the answer ----------------------------------------------------


def render_nearby(
    question: MapQuestion,
    place: NamedPlace,
    read: ReadTile,
    *,
    limit: int,
    offset: int,
    max_chars: Optional[int] = None,
    look_further: Optional[LookFurther] = None,
    drawing: Optional[Drawing] = None,
) -> Optional[str]:
    """The answer to a "near" or "in" question, or ``None`` with no tile there.

    ``max_chars`` shortens the list, never below one row, so that the offset it
    gives for the next page names the first place it left out. A ``drawing``
    gets the whole list, and is for an answer that has no such limit.
    """
    found = nearest_features(
        place.lat,
        place.lon,
        question.what,
        read,
        enough=offset + limit + 1,
        # What is 40 km away is not in the town, unless that is the nearest.
        too_few=1 if question.ask == "in" else None,
        look_further=look_further,
    )
    if found is None:
        return None
    text = _render_page(question, place, found, limit, offset, drawing)
    while max_chars is not None and len(text) > max_chars and limit > 1:
        limit -= 1
        text = _render_page(question, place, found, limit, offset)
    return text


def _render_page(
    question: MapQuestion,
    place: NamedPlace,
    found: Found,
    limit: int,
    offset: int,
    drawing: Optional[Drawing] = None,
) -> str:
    what = question.what or "Named places"
    near = f"{place.lat:.5f}, {place.lon:.5f}"
    if place.label:
        near = f"{place.label} ({near})"
    within = "on this map"
    if found.radius_m is not None:
        within = f"within {found.radius_m / 1000:.1f} km"
    # A place is not near itself.
    features = [
        f for f in found.features if not (f.layer == "place" and f.label == place.label)
    ]
    streets: List[str] = []
    if not question.what:
        streets = [f.label for f in features if f.layer == _STREET_LAYER]
        features = [f for f in features if f.layer != _STREET_LAYER]
    page = features[offset : offset + limit]
    kinds = ", ".join(
        f"{kind} ({count:,})" for kind, count in found.kinds.most_common(12) if kind
    )
    if not page:
        none = _none_found(question, bool(features))
        lines = [f"{none}."]
        if found.radius_m is not None:
            lines = [f"{none} {within} of {near}."]
        if kinds:
            lines += ["", f"Kinds of place there: {kinds}."]
        return "\n".join(lines)
    shown = f"{offset + 1}-{offset + len(page)}"
    if found.complete:
        shown += f" of {len(features):,} {within}"
    if offset + len(page) < len(features):
        shown += f"; pass `offset={offset + len(page)}` for more"
    lines = [
        f"# {what[0].upper()}{what[1:]} near {near}",
        "",
        f"Nearest first, in a straight line. {shown}.",
        "",
    ]
    if drawing is not None:
        drawing.mark_listed(page)
    for item in page:
        kind = f" ({item.kind})" if item.kind else ""
        lines.append(
            f"- {item.label}{kind}, {_distance(item.metres)} "
            f"{_direction(place.point, (item.lat, item.lon))}: "
            f"{item.lat:.{item.decimals}f}, {item.lon:.{item.decimals}f}"
        )
    if streets:
        lines += ["", f"Streets: {', '.join(streets[:10])}"]
    if not question.what and kinds:
        lines += ["", f"Kinds of place to ask for: {kinds}."]
    return "\n".join(lines)


def _none_found(question: MapQuestion, on_earlier_pages: bool) -> str:
    what = question.what or "Named places"
    if on_earlier_pages:
        return f"No more {what}"
    if question.what and not is_kind(question.what):
        # OpenStreetMap may have them without saying so: a restaurant is not
        # marked Italian on a tile.
        return f'Nothing on the map is named or marked "{what}"'
    return f"No {what} on this map"


def render_far(question: MapQuestion, start: NamedPlace, end: NamedPlace) -> str:
    """How far apart two places are, and which way."""

    def described(place: NamedPlace) -> str:
        position = f"{place.lat:.5f}, {place.lon:.5f}"
        kind = f" ({place.kind})" if place.kind else ""
        return f"{place.label}{kind} ({position})" if place.label else position

    return (
        f"{described(end)} is {_distance(metres_between(start, end))} "
        f"{_direction(start.point, end.point)} of {described(start)}, in a straight "
        "line. The journey by road is longer: ask for `directions from "
        f"{question.what} to {question.place}`."
    )
