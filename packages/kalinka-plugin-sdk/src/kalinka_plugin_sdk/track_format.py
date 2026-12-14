"""SDK 3.28: the format a track listing says its audio is kept in."""

from typing import Any, Dict, Optional

#: Codecs, in the names ``TrackSource.audio_codec`` uses, that keep no bit
#: depth: a decoder gives their samples one, the stored audio has none.
LOSSY_CODECS = frozenset({"mp3", "aac", "vorbis", "opus", "musepack"})
#: The fields of ``Track`` that state its format.
FIELDS = ("mime_type", "audio_codec", "sample_rate", "bits_per_sample")


def _figure(value: Any) -> Optional[int]:
    return value if type(value) is int and value > 0 else None


def track_format(
    *,
    mime_type: Optional[str] = None,
    audio_codec: Optional[str] = None,
    sample_rate: Any = None,
    bits_per_sample: Any = None,
) -> Dict[str, Any]:
    """What a source knows of a track's stored format, as ``Track`` takes it.

    @param mime_type Media type the audio is kept in.
    @param audio_codec Its codec, in the names ``TrackSource.audio_codec`` uses.
    @param sample_rate Its sample rate in Hz, as the source reports it.
    @param bits_per_sample Its bit depth, as the source or a decoder reports it.
    @return The four ``Track`` fields by name. A rate or depth that is not a
        positive whole number is None, and so is the depth of a lossy codec;
        the depth of DSD is 1.
    """
    codec = audio_codec or None
    if codec == "dsd":
        # A DSF file's own field is the order of its bits, not a depth.
        depth = 1
    elif codec in LOSSY_CODECS:
        depth = None
    else:
        depth = _figure(bits_per_sample)
    return {
        "mime_type": mime_type or None,
        "audio_codec": codec,
        "sample_rate": _figure(sample_rate),
        "bits_per_sample": depth,
    }
