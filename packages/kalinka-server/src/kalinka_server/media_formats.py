"""Which container a source is in, and which of them a renderer decodes.

A plugin names a source's format loosely: "flac" from one, "audio/x-flac"
from another. A renderer lists what it decodes by one name per container, so
the names are brought to those before the two are compared.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

MUSIC_PCM = "application/vnd.kalinka.music-pcm"
FLAC = "audio/flac"
MPEG = "audio/mpeg"
WAV = "audio/wav"
OGG = "audio/ogg"
MP4 = "audio/mp4"
ADTS = "audio/aac"
DSD = "audio/dsd"
MUSEPACK = "audio/x-musepack"
DASH = "application/dash+xml"

# The names the native renderer takes for each container (AudioFormat.cpp).
_ALIASES = {
    DASH: DASH,
    MP4: MP4,
    "audio/m4a": MP4,
    "audio/x-m4a": MP4,
    "mp4": MP4,
    "m4a": MP4,
    ADTS: ADTS,
    "audio/x-aac": ADTS,
    "audio/aacp": ADTS,
    "aac": ADTS,
    DSD: DSD,
    "audio/x-dsd": DSD,
    "audio/dsf": DSD,
    "audio/x-dsf": DSD,
    "audio/dff": DSD,
    "audio/x-dff": DSD,
    MPEG: MPEG,
    "audio/mp3": MPEG,
    "audio/x-mp3": MPEG,
    "audio/x-mpeg": MPEG,
    "audio/mpeg3": MPEG,
    "audio/x-mpeg-3": MPEG,
    "mpeg": MPEG,
    "mp3": MPEG,
    FLAC: FLAC,
    "audio/x-flac": FLAC,
    "application/x-flac": FLAC,
    "flac": FLAC,
    WAV: WAV,
    "audio/x-wav": WAV,
    "audio/wave": WAV,
    "audio/vnd.wave": WAV,
    "wav": WAV,
    OGG: OGG,
    "audio/x-ogg": OGG,
    "application/ogg": OGG,
    "application/x-ogg": OGG,
    "audio/vorbis": OGG,
    "audio/x-vorbis": OGG,
    "audio/x-vorbis+ogg": OGG,
    "ogg": OGG,
    "vorbis": OGG,
    MUSEPACK: MUSEPACK,
    "audio/musepack": MUSEPACK,
    "audio/x-mpc": MUSEPACK,
    "musepack": MUSEPACK,
    "mpc": MUSEPACK,
}

_CONTAINER_LABELS = {
    FLAC: "FLAC",
    MPEG: "MP3",
    WAV: "WAV",
    OGG: "Ogg",
    MP4: "MP4",
    ADTS: "AAC",
    DSD: "DSD",
    MUSEPACK: "Musepack",
    DASH: "MPEG-DASH",
}

# A source's codec is a label for display, so it comes in more than one
# spelling: the protocol's own, and the one a manifest gives.
_CODEC_ALIASES = {
    "aac": "aac",
    "mp4a": "aac",
    "mp4a.40.2": "aac",
    "mp4a.40.5": "aac",
    "mp4a.40.29": "aac",
    "he-aac": "aac",
    "alac": "alac",
    "flac": "flac",
    "opus": "opus",
    "vorbis": "vorbis",
}

_CODEC_LABELS = {
    "aac": "AAC",
    "alac": "Apple Lossless",
    "flac": "FLAC",
    "opus": "Opus",
    "vorbis": "Vorbis",
}


def canonical_media_type(declared: Optional[str]) -> Optional[str]:
    """The one name of the container ``declared`` means.

    @return None for no name at all and for one not known here. Neither is a
        container a renderer's list can be checked for: the renderer is sent
        such a source, and says for itself what it makes of it.
    """
    return _ALIASES.get((declared or "").split(";", 1)[0].strip().lower())


def canonical_codec(declared: Optional[str]) -> Optional[str]:
    """The one name of the codec a source says it holds.

    @return None for no name and for one not known here, a plugin's own
        wording for instance: the renderer then finds out for itself.
    """
    return _CODEC_ALIASES.get((declared or "").strip().lower())


def label(media_type: str, codec: Optional[str] = None) -> str:
    """What a listener calls audio in the container ``media_type``, one of
    the names above; with a codec, that codec as it lies in the container."""
    container = _CONTAINER_LABELS[media_type]
    if codec not in _CODEC_LABELS:
        return container
    return f"{_CODEC_LABELS[codec]} in {container}"


@dataclass(frozen=True)
class MediaFormat:
    """One container a renderer plays, as its Capabilities list it."""

    media_type: str
    #: The codecs it decodes inside; empty where the container names the codec.
    codecs: tuple[str, ...] = ()
    frame_ranges: bool = False


@dataclass(frozen=True)
class PlayableFormats:
    """The containers one renderer decodes.

    Empty from a renderer too old to list them, and then nothing is known:
    :attr:`listed` is False and :meth:`plays` must not be asked.
    """

    formats: tuple[MediaFormat, ...] = ()

    @property
    def listed(self) -> bool:
        return bool(self.formats)

    def lists(self, media_type: str) -> bool:
        """Whether it reads the container at all, whatever is inside."""
        return any(entry.media_type == media_type for entry in self.formats)

    def plays(
        self, media_type: str, codec: Optional[str] = None, *, frame_ranges: bool = False
    ) -> bool:
        """Whether it decodes ``codec`` in the container ``media_type``, both
        by their one name. A codec nobody named is taken to be one it decodes:
        the renderer finds out, as it did before it listed anything."""
        return any(
            entry.media_type == media_type
            and (not frame_ranges or entry.frame_ranges)
            and (not entry.codecs or codec is None or codec in entry.codecs)
            for entry in self.formats
        )
