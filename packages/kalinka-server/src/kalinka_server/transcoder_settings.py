"""How the transcoder's settings name their choices on the settings page."""

from __future__ import annotations

from .config_model import (
    DsdFilter,
    DsdGain,
    DsdPcmRate,
    TranscodeFormat,
    TranscodeRate,
)
from .options_registry import OptionsRegistry
from .presentation_schema import OptionSpec

_LABELS: dict[str, dict[str, tuple[str, str | None]]] = {
    "sample_rate": {
        TranscodeRate.source: ("Same as the track", None),
        TranscodeRate.r44100: ("44.1 kHz", None),
        TranscodeRate.r48000: ("48 kHz", None),
        TranscodeRate.r88200: ("88.2 kHz", None),
        TranscodeRate.r96000: ("96 kHz", None),
        TranscodeRate.r176400: ("176.4 kHz", None),
        TranscodeRate.r192000: ("192 kHz", None),
    },
    "format": {
        TranscodeFormat.flac: ("FLAC", "Lossless, at about half the network traffic of WAV."),
        TranscodeFormat.wav: ("WAV", "Uncompressed. Less work for this server."),
    },
    "dsd_pcm_rate": {
        DsdPcmRate.auto: ("Automatic", "176.4 or 192 kHz, or the rate chosen in Resample to."),
        DsdPcmRate.x1: ("44.1 or 48 kHz", None),
        DsdPcmRate.x2: ("88.2 or 96 kHz", None),
        DsdPcmRate.x4: ("176.4 or 192 kHz", None),
        DsdPcmRate.x8: ("352.8 or 384 kHz", None),
    },
    "dsd_filter": {
        DsdFilter.auto: ("Automatic", "30 kHz for DSD64, 50 kHz for DSD128 and higher."),
        DsdFilter.cut30k: ("30 kHz", "Flat to 20 kHz. Removes the most ultrasonic noise."),
        DsdFilter.cut50k: ("50 kHz", "Flat to 40 kHz."),
        DsdFilter.wide: ("Wide", "Keeps as much as the PCM rate allows, noise included."),
    },
    "dsd_gain_db": {
        DsdGain.safe: ("Safe, +2.8 dB", "DSD’s highest specified peak lands just under full scale."),
        DsdGain.none: ("0 dB", "The level as converted."),
        DsdGain.full: ("+6 dB", "DSD’s 0 dB lands at full scale. Loud recordings clip."),
    },
}


def register_transcoder_options(registry: OptionsRegistry) -> None:
    """Name the choices for a listener: the settings themselves hold the
    values the transcoder takes."""
    for name, labels in _LABELS.items():
        options = [
            OptionSpec(value=choice.value, label=label, description=description)
            for choice, (label, description) in labels.items()
        ]
        registry.register(f"base_config.transcoder.{name}", lambda options=options: options)
