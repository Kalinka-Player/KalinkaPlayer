"""Reading a Musepack file as the SV7 or SV8 audio the renderer plays, and
its APEv2 tags under the Vorbis comment names the library reads."""

from typing import BinaryIO, Dict, List, Optional

from mutagen.apev2 import TEXT, APEv2
from mutagen.musepack import Musepack

from .unplayable import UnplayableFile

#: APEv2 items whose Vorbis comment is named otherwise; the rest share the
#: name, in lower case.
_COMMENT_NAMES = {
    "track": "tracknumber",
    "disc": "discnumber",
    "year": "date",
    "album artist": "albumartist",
}


def open_musepack(audio: BinaryIO) -> Musepack:
    """Parse an open Musepack file the renderer plays.

    @raise UnplayableFile If its stream version is older than 7.
    """
    parsed = Musepack(audio)
    if parsed.info.version < 7:
        raise UnplayableFile(
            f"its audio is Musepack SV{parsed.info.version}, and the renderer "
            "plays only SV7 and SV8"
        )
    return parsed


def ape_comments(tags: Optional[APEv2]) -> Dict[str, List[str]]:
    """The text items of an APEv2 tag under Vorbis comment names, each a
    list of its values."""
    comments: Dict[str, List[str]] = {}
    for key, value in (tags or {}).items():
        if value.kind != TEXT:
            continue
        name = key.lower()
        texts = [text for text in value if text]
        if texts:
            comments.setdefault(_COMMENT_NAMES.get(name, name), []).extend(texts)
    return comments
