"""Per-renderer transcoding settings."""

from __future__ import annotations

from dataclasses import dataclass, fields
from enum import Enum
from typing import Any, Mapping, get_type_hints

from .media_formats import FLAC, OGG, WAV


class TranscodeMode(str, Enum):
    #: Only what the renderer cannot play, in the default format and rate.
    automatic = "automatic"
    #: Every track.
    enabled = "enabled"
    disabled = "disabled"


class TranscodeFormat(str, Enum):
    wav = "wav"
    flac = "flac"
    vorbis = "vorbis"

    @property
    def media_type(self) -> str:
        return {"flac": FLAC, "wav": WAV, "vorbis": OGG}[self.value]


class TranscodeRate(str, Enum):
    #: The track's own, up to the output's.
    output = "output"
    match_output = "match_output"
    source = "source"
    r44100 = "44100"
    r48000 = "48000"
    r88200 = "88200"
    r96000 = "96000"
    r176400 = "176400"
    r192000 = "192000"


class DsdPcmRate(str, Enum):
    auto = "auto"
    x1 = "1x"
    x2 = "2x"
    x4 = "4x"
    x8 = "8x"


class DsdFilter(str, Enum):
    auto = "auto"
    cut30k = "30k"
    cut50k = "50k"
    wide = "wide"


class DsdGain(str, Enum):
    safe = "safe"
    none = "0"
    full = "6"


#: The settings for converting DSD, by the names a renderer has its own under.
DSD_SETTINGS = ("dsd_pcm_rate", "dsd_filter", "dsd_gain_db")


@dataclass(frozen=True)
class TranscodingSettings:
    """DSD values match the renderer's ``output.dsd_*``."""

    mode: TranscodeMode = TranscodeMode.automatic
    format: TranscodeFormat = TranscodeFormat.wav
    sample_rate: TranscodeRate = TranscodeRate.output
    dsd_pcm_rate: DsdPcmRate = DsdPcmRate.auto
    dsd_filter: DsdFilter = DsdFilter.auto
    dsd_gain_db: DsdGain = DsdGain.safe

    @classmethod
    def choices(cls) -> dict[str, type[Enum]]:
        hints = get_type_hints(cls)
        return {field.name: hints[field.name] for field in fields(cls)}

    @classmethod
    def from_saved(cls, saved: Mapping[str, Any]) -> TranscodingSettings:
        """Unknown names and values are ignored."""
        known = {}
        for name, choices in cls.choices().items():
            try:
                known[name] = choices(saved[name])
            except (KeyError, ValueError):
                continue
        return cls(**known)

    def to_saved(self) -> dict[str, str]:
        """Only what differs from the defaults."""
        return {
            field.name: value.value
            for field in fields(self)
            if (value := getattr(self, field.name)) != field.default
        }

    @property
    def in_effect(self) -> TranscodingSettings:
        """Format and rate are the defaults, unless enabled."""
        if self.mode is TranscodeMode.enabled:
            return self
        return TranscodingSettings(mode=self.mode, **self.dsd)

    @property
    def dsd(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in DSD_SETTINGS}
