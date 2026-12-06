"""MusicBrainz identifiers a file's own tags carry.

Taggers such as Picard write them under a name per format: ID3 TXXX frames
("TXXX:MusicBrainz Album Id") and a UFID frame owned by musicbrainz.org for
the recording; Vorbis comments ("MUSICBRAINZ_ALBUMID"); MP4 freeform atoms,
which the readers name in lower case ("musicbrainz album id"). They are read
here from the tags as the evidence keeps them, so a library indexed before
they were read needs no file opened again.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
_RECORDING_UFID = "ufid:http://musicbrainz.org"
_FIELDS = {
    "musicbrainztrackid": "recording",
    "musicbrainzreleasetrackid": "release_track",
    "musicbrainzalbumid": "release",
    "musicbrainzreleasegroupid": "release_group",
    "musicbrainzartistid": "artists",
    "musicbrainzalbumartistid": "album_artists",
}
_MANY = ("artists", "album_artists")
#: Bumped when the tag names read change, so a library's stored tags are read again.
TAG_IDS_VERSION = 1


@dataclass(frozen=True)
class TagIds:
    """The MusicBrainz identifiers of one file's tags, lower-case.

    A single-valued one the tags give two different values for is None: a
    file that cannot agree with itself identifies nothing. The artists keep
    the order the tags list them in.
    """

    recording: Optional[str] = None
    release: Optional[str] = None
    release_group: Optional[str] = None
    release_track: Optional[str] = None
    artists: Tuple[str, ...] = ()
    album_artists: Tuple[str, ...] = ()


def tag_ids_from_raw(raw_tags: Optional[Mapping[str, Any]]) -> TagIds:
    """The identifiers in a file's tags, as the evidence keeps the tags:
    names mapped to a string (ID3) or a list of strings (Vorbis, MP4)."""
    found: Dict[str, List[str]] = {}
    for name, value in (raw_tags or {}).items():
        key = _normalized(name)
        field = "recording" if key == _RECORDING_UFID else _FIELDS.get(key)
        if field is not None:
            found.setdefault(field, []).extend(_uuids(value))
    single = {
        field: _only(values) for field, values in found.items() if field not in _MANY
    }
    many = {
        field: tuple(dict.fromkeys(found.get(field, ()))) for field in _MANY
    }
    return TagIds(**single, **many)


def disc_tags(raw_tags: Mapping[str, Any]) -> dict:
    """Retain album identifiers without attributing a whole image's recording to every track."""
    track_fields = {"musicbrainztrackid", "musicbrainzreleasetrackid", "musicbrainzartistid", _RECORDING_UFID}
    return {key: value for key, value in raw_tags.items() if _normalized(key) not in track_fields}


# A library's files repeat a few dozen tag names between them.
@functools.lru_cache(maxsize=1024)
def _normalized(name: str) -> str:
    key = name.lower()
    if key.startswith("txxx:"):
        key = key[len("txxx:"):]
    return key if key == _RECORDING_UFID else key.replace(" ", "").replace("_", "")


def _uuids(value: Any) -> List[str]:
    values = value if isinstance(value, list) else [value]
    return [
        match.lower()
        for text in values
        if isinstance(text, str)
        for match in _UUID.findall(text)
    ]


def _only(values: List[str]) -> Optional[str]:
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else None
