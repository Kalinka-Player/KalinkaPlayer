"""Container identities shared by indexing and PCM-only analysis stages."""

from pathlib import PurePosixPath
from typing import Optional

from kalinka_plugin_sdk.media.formats import MEDIA_TYPES, is_dsd


#: What libsndfile, through which analysis reads PCM, cannot decode.
_UNDECODABLE_FOR_ANALYSIS = {
    "audio/mp4": "MP4",
    "audio/aac": "AAC",
    "audio/x-musepack": "Musepack",
}


_DSD_REFUSAL = "DSD audio analysis requires PCM conversion"
_CONTAINER_REFUSAL = "libsndfile cannot decode {} audio for analysis"

#: Every answer of :func:`analysis_refusal`. Failed jobs are stored with them.
ANALYSIS_REFUSALS = (
    _DSD_REFUSAL,
    *(_CONTAINER_REFUSAL.format(name) for name in _UNDECODABLE_FOR_ANALYSIS.values()),
)


def analysis_refusal(path: str) -> Optional[str]:
    """Why this package cannot analyse a file's audio as PCM without the
    server's transcoder, or None when it can."""
    if is_dsd(path):
        return _DSD_REFUSAL
    media_type = MEDIA_TYPES.get(PurePosixPath(path).suffix.lower())
    container = _UNDECODABLE_FOR_ANALYSIS.get(media_type)
    if container is not None:
        return _CONTAINER_REFUSAL.format(container)
    return None
