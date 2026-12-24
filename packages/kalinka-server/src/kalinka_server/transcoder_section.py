"""The Transcoder section of a renderer's settings page."""

from __future__ import annotations

from dataclasses import replace
from enum import Enum
from typing import Any, Callable, Mapping, NamedTuple

from .renderer_core_fields import enum_field, outcome
from .renderer_prefs import RendererPreferences
from .transcoding_settings import (
    DsdFilter,
    DsdGain,
    DsdPcmRate,
    TranscodeFormat,
    TranscodeMode,
    TranscodeRate,
    TranscodingSettings,
)

SECTION_PATH = "core.transcoder"
MODE_PATH = f"{SECTION_PATH}.mode"

_NEXT_TRACK = "A change applies from the next track."
_NOT_RUNNING = (
    "The transcoder is not running on the server, so nothing is converted now."
)


class _Setting(NamedTuple):
    title: str
    description: str
    details: str
    options: dict[Enum, tuple[str, str]]


_SETTINGS = {
    "mode": _Setting(
        "Transcoder",
        "Converts tracks on the server before they are sent to this output.",
        "The transcoder runs beside the server. It reads a track, converts it "
        "and sends the result to this output.\n\n"
        "**Automatic**\n"
        "- Tracks this output can play reach it unchanged.\n"
        "- Tracks it cannot play, such as DSD in a browser, are converted to "
        "FLAC.\n"
        "- Lossless tracks above the rate the output plays at are lowered to "
        "it, because the output would do that anyway.\n"
        "- The settings below are chosen for you.\n\n"
        "**Enabled**\n"
        "- Every track is converted with the settings below, even one this "
        "output could play itself.\n"
        "- Use it to save network traffic, or to give a DAC one fixed rate.\n"
        "- Bluetooth and AirPlay are never converted.\n\n"
        "**Disabled**\n"
        "- Nothing is converted.\n"
        "- Tracks this output cannot play are skipped, with the reason.",
        {
            TranscodeMode.automatic: (
                "Automatic",
                "Converts only what this output cannot play in full.",
            ),
            TranscodeMode.enabled: (
                "Enabled",
                "Converts every track, with the settings below.",
            ),
            TranscodeMode.disabled: ("Disabled", "Never converts."),
        },
    ),
    "format": _Setting(
        "Format",
        "What converted tracks are sent as.",
        "**FLAC**\n"
        "- Lossless, and the best choice for most outputs.\n"
        "- About half the traffic of PCM.\n\n"
        "**PCM (WAV)**\n"
        "- Lossless and uncompressed.\n"
        "- The least work for the server and the output, and the most "
        "traffic.\n\n"
        "**Ogg Vorbis**\n"
        "- Lossy, at about 256 kbit/s and no more than 48 kHz.\n"
        "- The least traffic, for a slow or metered connection.\n\n"
        "If this output cannot play the chosen format, FLAC or PCM is used "
        "instead. " + _NEXT_TRACK,
        {
            TranscodeFormat.flac: (
                "FLAC",
                "Lossless, at about half the traffic of PCM.",
            ),
            TranscodeFormat.wav: ("PCM (WAV)", "Lossless and uncompressed."),
            TranscodeFormat.vorbis: (
                "Ogg Vorbis",
                "Lossy, about 256 kbit/s, for slow connections.",
            ),
        },
    ),
    "sample_rate": _Setting(
        "Resample to",
        "The sample rate converted tracks are sent at.",
        "**Up to the output’s rate**\n"
        "- Keeps the track’s own rate, unless the output plays at a lower one.\n"
        "- A browser, and a computer playing through its system mixer, play "
        "everything at one rate, often 48 kHz. Sending more than that only "
        "adds traffic.\n"
        "- When the output’s rate is not known, the track’s own is kept.\n\n"
        "**Same as the track**\n"
        "- Keeps the track’s own rate, even above the one the output plays "
        "at, unless the output refuses it.\n\n"
        "**A fixed rate**\n"
        "- Every track is resampled to it, up or down. Going up adds traffic, "
        "not detail.\n\n" + _NEXT_TRACK,
        {
            TranscodeRate.output: (
                "Up to the output’s rate",
                "Lowers only what the output would lower anyway.",
            ),
            TranscodeRate.source: (
                "Same as the track",
                "Resamples only a rate the output refuses.",
            ),
            TranscodeRate.r44100: ("44.1 kHz", ""),
            TranscodeRate.r48000: ("48 kHz", ""),
            TranscodeRate.r88200: ("88.2 kHz", ""),
            TranscodeRate.r96000: ("96 kHz", ""),
            TranscodeRate.r176400: ("176.4 kHz", ""),
            TranscodeRate.r192000: ("192 kHz", ""),
        },
    ),
    "dsd_pcm_rate": _Setting(
        "DSD to PCM rate",
        "The PCM sample rate DSD is converted to.",
        "Each choice names two rates. Almost all DSD converts to the first. The "
        "second is for DSD at 3.072 MHz and its multiples, which is rare.\n\n"
        "**Automatic**\n"
        "- Converts straight to the rate in **Resample to** when DSD can "
        "convert to it.\n"
        "- Otherwise converts to 176.4 or 192 kHz, and resamples from there if "
        "needed.\n\n"
        "This applies only when the server converts DSD. An output that "
        "converts it has a setting of its own. " + _NEXT_TRACK,
        {
            DsdPcmRate.auto: ("Automatic", "Goes by Resample to."),
            DsdPcmRate.x1: ("44.1 or 48 kHz", ""),
            DsdPcmRate.x2: ("88.2 or 96 kHz", ""),
            DsdPcmRate.x4: ("176.4 or 192 kHz", ""),
            DsdPcmRate.x8: ("352.8 or 384 kHz", ""),
        },
    ),
    "dsd_filter": _Setting(
        "DSD to PCM filter",
        "The low-pass filter DSD is converted with.",
        "DSD carries strong ultrasonic noise that rises above the audio band. "
        "The filter decides how much of it, and of any music above 20 kHz, "
        "reaches the DAC.\n\n"
        "**Automatic**\n"
        "- 30 kHz for DSD64, and 50 kHz for DSD128 and higher, whose noise "
        "starts higher up.\n\n"
        "**30 kHz**\n"
        "- Flat to 20 kHz. Removes the most noise.\n\n"
        "**50 kHz**\n"
        "- Flat to 40 kHz.\n\n"
        "**Wide**\n"
        "- Keeps as much as the PCM rate allows, noise included.\n"
        "- Use it only when the DAC or amplifier filters ultrasonics "
        "itself.\n\n" + _NEXT_TRACK,
        {
            DsdFilter.auto: (
                "Automatic",
                "30 kHz for DSD64, 50 kHz for DSD128 and higher.",
            ),
            DsdFilter.cut30k: ("30 kHz", "Flat to 20 kHz. Removes the most noise."),
            DsdFilter.cut50k: ("50 kHz", "Flat to 40 kHz."),
            DsdFilter.wide: (
                "Wide",
                "Keeps as much as the PCM rate allows, noise included.",
            ),
        },
    ),
    "dsd_gain_db": _Setting(
        "DSD to PCM level",
        "Raises converted DSD, which is recorded below PCM’s full scale.",
        "Converted as it is, DSD plays about 6 dB quieter than PCM.\n\n"
        "**Safe, +2.8 dB**\n"
        "- DSD’s highest specified peak stays just under full scale.\n\n"
        "**0 dB**\n"
        "- The level as converted.\n\n"
        "**+6 dB**\n"
        "- DSD’s 0 dB lands at full scale, as in many DACs.\n"
        "- Peaks above it clip.\n\n" + _NEXT_TRACK,
        {
            DsdGain.safe: (
                "Safe, +2.8 dB",
                "The highest specified peak stays under full scale.",
            ),
            DsdGain.none: ("0 dB", "The level as converted."),
            DsdGain.full: ("+6 dB", "Loud recordings clip."),
        },
    ),
}


class TranscoderSection:
    """An output's Transcoder page, kept in the renderer preferences.

    @param available Whether a transcoder is running.
    @param on_changed Runs once a changed setting is saved.
    """

    def __init__(
        self,
        prefs: RendererPreferences,
        available: Callable[[], bool],
        on_changed: Callable[[], None],
    ):
        self._prefs = prefs
        self._available = available
        self._on_changed = on_changed

    def owns(self, path: str) -> bool:
        prefix, _, name = path.rpartition(".")
        return prefix == SECTION_PATH and name in _SETTINGS

    def section(self, renderer_id: str) -> dict:
        current = self._prefs.transcoding(renderer_id)
        fields = []
        for name, setting in _SETTINGS.items():
            field = enum_field(
                f"{SECTION_PATH}.{name}",
                setting.title,
                setting.description,
                getattr(current, name).value,
                getattr(TranscodingSettings(), name).value,
                [
                    {"value": choice.value, "label": label, "description": detail}
                    for choice, (label, detail) in setting.options.items()
                ],
                help_details=setting.details,
            )
            if name != "mode":
                field["active_when"] = {
                    "path": MODE_PATH,
                    "values": [TranscodeMode.enabled.value],
                }
            elif not self._available():
                field["description"] += " " + _NOT_RUNNING
            fields.append(field)
        return {
            "path": SECTION_PATH,
            "title": "Transcoder",
            "description": "",
            "fields": fields,
        }

    async def apply(self, renderer_id: str, changes: Mapping[str, Any]) -> list[dict]:
        before = settings = self._prefs.transcoding(renderer_id)
        outcomes = []
        for path, value in changes.items():
            name = path.rpartition(".")[2]
            try:
                choice = TranscodingSettings.choices()[name](str(value))
            except ValueError:
                current = getattr(settings, name).value
                outcomes.append(outcome(path, False, current, "not one of the choices"))
                continue
            settings = replace(settings, **{name: choice})
            outcomes.append(outcome(path, True, choice.value))
        if settings != before:
            self._prefs.set_transcoding(renderer_id, settings)
            self._on_changed()
        return outcomes
