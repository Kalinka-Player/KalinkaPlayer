"""What a renderer is sent for a source, going by what it says it decodes."""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from kalinka_plugin_sdk.inputmodule import DiscImage, SmbUrl, TrackSource
from kalinka_plugin_sdk.live_audio import LiveAudioRef
from kalinka_plugin_sdk.transcoder import DsdToPcm, TranscodeOutput

from .media_formats import (
    ADTS,
    DASH,
    DSD,
    FLAC,
    MP4,
    OGG,
    WAV,
    canonical_codec,
    canonical_media_type,
    label,
)
from .renderer_registry import RendererRecord
from .transcoding_settings import (
    TranscodeMode,
    TranscodeRate,
    TranscodingSettings,
)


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


def unplayable_reason(
    source: TrackSource, renderer: RendererRecord, *, smb_available: bool = False
) -> Optional[str]:
    """Why ``renderer`` cannot play ``source``, fit for the user.

    @return None when it can, and when there is no telling: a renderer too
        old to list what it decodes, or a source in no container known by
        name. It is then sent the source, and reports what it makes of it.
    """
    if isinstance(source.source, LiveAudioRef) or playable_image(source, renderer):
        return None
    name = renderer.friendly_name or "This renderer"
    if isinstance(source.source, SmbUrl) and not smb_available:
        return f"{name} needs the transcoder to play from a network share, and it is off or not running"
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


_LOSSLESS_CODECS = {"flac", "alac"}
_VORBIS_MAX_RATE = 48000


def _pcm_rate(source: TrackSource) -> Optional[int]:
    """The rate it decodes to; None when unknown."""
    media_type = canonical_media_type(source.format)
    codec = canonical_codec(source.audio_codec)
    if media_type == DSD:
        return None
    # AAC may state half the rate it decodes to.
    if media_type == ADTS or codec == "aac" or (
        codec is None and media_type in (MP4, DASH)
    ):
        return None
    rate = source.disc_image.sample_rate_hz if source.disc_image else source.sample_rate
    # Renderers are asked only about multiples of these.
    return rate if rate and (rate % 4000 == 0 or rate % 11025 == 0) else None


def _suits_output(source: TrackSource, renderer: RendererRecord) -> bool:
    """Whether the output takes the source's rate and plays all of it, DSD as
    DSD.

    Lossy audio is not held to the second: it would only grow.
    """
    rate, capabilities = _pcm_rate(source), renderer.capabilities
    if capabilities is None:
        return True
    if canonical_media_type(source.format) == DSD:
        played = capabilities.dsd_rates
        if played is None:
            return True
        return source.sample_rate in played if source.sample_rate else bool(played)
    if rate is None:
        return True
    if capabilities.accepted_rates and rate not in capabilities.accepted_rates:
        return False
    lossless = (
        canonical_media_type(source.format) in (FLAC, WAV)
        or canonical_codec(source.audio_codec) in _LOSSLESS_CODECS
    )
    return not lossless or rate <= max(capabilities.output_rates, default=rate)


def transcode_output(
    source: TrackSource,
    renderer: RendererRecord,
    settings: TranscodingSettings,
    *,
    continuing_pcm: bool = False,
) -> Optional[TranscodeOutput]:
    """The conversion ``source`` needs, or None to send it as it is."""
    if (
        settings.mode is TranscodeMode.disabled
        or isinstance(source.source, LiveAudioRef)
        or source.sequential
        or not _transcoder_decodes(source)
    ):
        return None
    readable = (
        unplayable_reason(source, renderer, smb_available=True) is None
        or repackaged_format(source, renderer) is not None
    )
    if renderer.capabilities is not None and renderer.capabilities.direct:
        return None if readable else _unaltered(source, renderer)
    if (
        settings.mode is TranscodeMode.automatic
        and readable
        and _suits_output(source, renderer)
        and not (continuing_pcm and canonical_media_type(source.format) in (FLAC, WAV))
    ):
        return None
    chosen = settings.in_effect
    preferred = chosen.format.media_type
    if preferred == WAV and not _reads_open_ended_wav(renderer):
        preferred = FLAC
    media_type = _format_it_plays(renderer, preferred)
    if media_type is None:
        return None
    rate, limit, rates = _output_rates(renderer, chosen, media_type)
    if (
        readable
        and not continuing_pcm
        and chosen.format.media_type == media_type
        and _matches_format(source, renderer, media_type)
        and _keeps_rate(_pcm_rate(source), rate, limit, rates)
    ):
        return None
    return TranscodeOutput(
        media_type=media_type,
        sample_rate_hz=rate,
        max_sample_rate_hz=limit,
        sample_rates_hz=rates,
        dsd=DsdToPcm(
            pcm_rate=chosen.dsd_pcm_rate.value,
            filter=chosen.dsd_filter.value,
            gain=chosen.dsd_gain_db.value,
        ),
    )


def _matches_format(source: TrackSource, renderer: RendererRecord, media_type: str) -> bool:
    """Compare the file the renderer would read, including a playable CUE image."""
    direct = playable_image(source, renderer) or source
    if canonical_media_type(direct.format) != media_type:
        return False
    return media_type != OGG or canonical_codec(direct.audio_codec) == "vorbis"


def _keeps_rate(
    own: Optional[int], requested: Optional[int], limit: Optional[int], accepted: tuple[int, ...]
) -> bool:
    if accepted and own not in accepted:
        return False
    if requested is not None:
        return requested == own
    return limit is None or (own is not None and own <= limit)


def _unaltered(
    source: TrackSource, renderer: RendererRecord
) -> Optional[TranscodeOutput]:
    """The source in a container the renderer reads, every sample as it was;
    None for DSD, which has no such container."""
    if canonical_media_type(source.format) == DSD:
        return None
    preferred = WAV if _reads_open_ended_wav(renderer) else FLAC
    media_type = _format_it_plays(renderer, preferred)
    return TranscodeOutput(media_type=media_type) if media_type else None


def converts_alike(
    source: TrackSource,
    one: Optional[TranscodeOutput],
    other: Optional[TranscodeOutput],
) -> bool:
    """Whether both make the same of ``source``, however they differ otherwise."""
    if one is None or other is None:
        return one is other
    return _applied(source, one) == _applied(source, other)


def _applied(source: TrackSource, output: TranscodeOutput) -> TranscodeOutput:
    """``output`` without what makes no difference to ``source``."""
    if canonical_media_type(source.format) not in (DSD, None):
        output = replace(output, dsd=DsdToPcm())
    if _keeps_rate(
        _pcm_rate(source), output.sample_rate_hz, output.max_sample_rate_hz, output.sample_rates_hz
    ):
        return replace(output, sample_rate_hz=None, max_sample_rate_hz=None)
    return output


def _reads_open_ended_wav(renderer: RendererRecord) -> bool:
    """Whether it plays a WAV that does not state its length, as the transcoder
    sends when the length is unknown or the audio exceeds 4 GB."""
    capabilities = renderer.capabilities
    # Renderers learnt both in the same release.
    return capabilities is not None and bool(
        capabilities.music_pcm or capabilities.output_rates or capabilities.accepted_rates
    )


def _format_it_plays(renderer: RendererRecord, preferred: str) -> Optional[str]:
    capabilities = renderer.capabilities
    if capabilities is None:
        return preferred
    rates = capabilities.accepted_rates
    if preferred == OGG and rates and min(rates) > _VORBIS_MAX_RATE:
        preferred = FLAC
    if not capabilities.formats.listed:
        return preferred
    return next(
        (
            media_type
            for media_type in (preferred, FLAC, WAV)
            if capabilities.formats.plays(
                media_type, "vorbis" if media_type == OGG else None
            )
        ),
        None,
    )


def _output_rates(
    renderer: RendererRecord, chosen: TranscodingSettings, media_type: str
) -> tuple[Optional[int], Optional[int], tuple[int, ...]]:
    """The rate asked for, the limit when none is, and the rates to choose from."""
    capabilities = renderer.capabilities
    accepted = capabilities.accepted_rates if capabilities else ()
    played = capabilities.output_rates if capabilities else ()
    rate = limit = None
    if chosen.sample_rate is TranscodeRate.output:
        limit = max(played, default=None)
    elif chosen.sample_rate is TranscodeRate.match_output:
        if len(played) == 1:
            rate = played[0]
        elif played:
            accepted = tuple(r for r in played if not accepted or r in accepted) or accepted
    elif chosen.sample_rate is not TranscodeRate.source:
        rate = int(chosen.sample_rate.value)
    if media_type == OGG:
        accepted = tuple(r for r in accepted if r <= _VORBIS_MAX_RATE)
        if rate is None:
            limit = min(limit or _VORBIS_MAX_RATE, _VORBIS_MAX_RATE)
        else:
            rate = min(rate, _VORBIS_MAX_RATE)
    return rate, limit, accepted
