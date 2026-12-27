"""How the local copy of MusicBrainz stands.

Shared by the enricher, which gets the copy in the librarian process, and the
settings page, which says whether it is used.
"""

import json
import math
from enum import Enum
from typing import NamedTuple, Optional

#: Where the state is kept in ``enricher_state``; absent without a use for a copy.
STATE_KEY = "musicbrainz_copy"


class CopyState(str, Enum):
    IN_USE = "in_use"
    DOWNLOADING = "downloading"
    NO_ROOM = "no_room"
    UNAVAILABLE = "unavailable"
    #: The configured file is a folder, or is something else than a copy.
    WRONG_PATH = "wrong_path"


class CopyStatus(NamedTuple):
    state: CopyState
    #: The date of the copy in use.
    version: str = ""
    #: What the download takes, or needs to have free when there is no room.
    size: int = 0
    #: Of a download: how much of ``size`` is here.
    received: int = 0
    #: How long the rest may take, 0 while that is not known.
    left_s: int = 0

    @property
    def progress(self) -> str:
        """How far a download is, for people."""
        share = 100 * self.received // self.size if self.size else 0
        text = f"{self.received / 1e9:.1f} of {self.size / 1e9:.1f} GB ({share}%)"
        minutes = math.ceil(self.left_s / 60)
        if not minutes:
            return text
        left, unit = (
            (minutes, "minute") if minutes < 90 else (round(minutes / 60), "hour")
        )
        return f"{text}, about {left} {unit}{'' if left == 1 else 's'} left"

    def to_record(self) -> str:
        return json.dumps(self._asdict())


def status_on_record(value: Optional[str]) -> Optional[CopyStatus]:
    """The status a stored value stands for, None for no value or for one
    this version does not know."""
    try:
        fields = json.loads(value or "")
        return CopyStatus(
            CopyState(fields["state"]),
            str(fields["version"]),
            int(fields["size"]),
            int(fields["received"]),
            int(fields["left_s"]),
        )
    except (ValueError, KeyError, TypeError):
        return None
