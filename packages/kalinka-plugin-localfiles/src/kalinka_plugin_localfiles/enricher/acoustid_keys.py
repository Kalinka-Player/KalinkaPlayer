"""The keys AcoustID is sent, and what it makes of them.

Shared by the enricher, which meets a refusal in the librarian process, and
the settings page, which reports it from the server's.
"""

import string
from enum import Enum
from typing import Optional

#: Where the standing refusal is kept in ``enricher_state``; absent for none.
STATE_KEY = "acoustid_refusal"

#: AcoustID makes its keys of letters and digits. Nothing here is written
#: differently when a response or an exception quotes it, so a key is always
#: found, and kept out of a log, as it stands.
_KEY_CHARACTERS = frozenset(string.ascii_letters + string.digits + "-_")


class AcoustIdRefusal(str, Enum):
    """Why AcoustID answers no lookup made with the configured keys."""

    USER_KEY_REQUIRED = "user_key_required"
    USER_KEY_REJECTED = "user_key_rejected"
    APPLICATION_KEY_REJECTED = "application_key_rejected"


def clean_key(key: str | None) -> str:
    """A pasted key without what it picked up on the way: line breaks,
    spaces, the quotes it was shown in."""
    return "".join(ch for ch in key or "" if ch in _KEY_CHARACTERS)


def key_headers(application: str, user: str = "") -> dict[str, str]:
    """Keep both keys out of request URLs and body parameters."""
    headers = {"Acoustid-App-Key": application}
    if user:
        headers["Acoustid-User-Key"] = user
    return headers


def refusal_on_record(value: Optional[str]) -> Optional[AcoustIdRefusal]:
    """The refusal a stored value stands for, None for no value or for one
    this version does not know."""
    try:
        return AcoustIdRefusal(value) if value else None
    except ValueError:
        return None
