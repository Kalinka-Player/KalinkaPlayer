"""What a renderer is sent for a source, going by what it says it decodes."""

from __future__ import annotations

from typing import Optional

from kalinka_plugin_sdk.inputmodule import DiscImage, SmbUrl, TrackSource
from kalinka_plugin_sdk.live_audio import LiveAudioRef

from .media_formats import (
    DASH,
    FLAC,
    MP4,
    OGG,
    WAV,
    canonical_codec,
    canonical_media_type,
    label,
)
from .renderer_registry import RendererRecord


def playable_image(source: TrackSource, renderer: RendererRecord) -> Optional[DiscImage]:
    """Only offer a disc to a decoder that enforces both track boundaries."""
    image = source.disc_image
    if image is None or renderer.capabilities is None:
        return None
    media_type = canonical_media_type(image.format) or image.format
    if not renderer.capabilities.formats.plays(
        media_type, canonical_codec(image.audio_codec), frame_ranges=True
    ):
        return None
    if media_type != image.format:
        return image.model_copy(update={"format": media_type})
    return image


def unplayable_reason(source: TrackSource, renderer: RendererRecord) -> Optional[str]:
    """Why ``renderer`` cannot play ``source``, fit for the user.

    @return None when it can, and when there is no telling: a renderer too
        old to list what it decodes, or a source in no container known by
        name. It is then sent the source, and reports what it makes of it.
    """
    if isinstance(source.source, LiveAudioRef) or playable_image(source, renderer):
        return None
    name = renderer.friendly_name or "This renderer"
    if isinstance(source.source, SmbUrl):
        return f"{name} cannot read a network share without the transcoder"
    if renderer.capabilities is None:
        return None
    formats = renderer.capabilities.formats
    media_type = canonical_media_type(source.format)
    codec = canonical_codec(source.audio_codec)
    if not formats.listed or media_type is None or formats.plays(media_type, codec):
        return None
    # A container it reads fell short on the codec; one it does not read at
    # all is what to name, whatever is inside.
    inside = codec if formats.lists(media_type) else None
    return f"{name} cannot play {label(media_type, inside)}"


def repackaged_format(source: TrackSource, renderer: RendererRecord) -> Optional[str]:
    """The container ``source`` has to be repackaged into for ``renderer``.

    That is MP4, for a DASH presentation going to a renderer that plays MP4
    and not DASH: the audio inside is the same either way.

    @return None for a source that is sent as it is, and for one that cannot
        be sent at all.
    """
    if isinstance(source.source, LiveAudioRef) or renderer.capabilities is None:
        return None
    formats = renderer.capabilities.formats
    codec = canonical_codec(source.audio_codec)
    if (
        not formats.listed
        or source.sequential
        or canonical_media_type(source.format) != DASH
        or formats.plays(DASH, codec)
        or not formats.plays(MP4, codec)
    ):
        return None
    return MP4


# As the renderer's kPlayedContainers has them: the two share their decoders.
_TRANSCODER_CODECS = {
    OGG: {"vorbis"},
    MP4: {"aac", "flac", "alac"},
    DASH: {"aac", "flac"},
}


def _transcoder_decodes(source: TrackSource) -> bool:
    codec = canonical_codec(source.audio_codec)
    held = _TRANSCODER_CODECS.get(canonical_media_type(source.format))
    return codec is None or held is None or codec in held


def transcoded_format(
    source: TrackSource, renderer: RendererRecord, preferred: str
) -> Optional[str]:
    """What the transcoder has to turn ``source`` into for ``renderer``: the
    ``preferred`` of FLAC and WAV, or the other when it plays only that.

    Everything the renderer can take is left to it, untouched and seekable.

    @return None for a source that needs no transcoder, and for one that it
        would not help either.
    """
    if (
        isinstance(source.source, LiveAudioRef)
        or source.sequential
        or not _transcoder_decodes(source)
        or unplayable_reason(source, renderer) is None
        or repackaged_format(source, renderer) is not None
    ):
        return None
    capabilities = renderer.capabilities
    if capabilities is None or not capabilities.formats.listed:
        return preferred
    return next(
        (f for f in (preferred, FLAC, WAV) if capabilities.formats.plays(f)), None
    )
