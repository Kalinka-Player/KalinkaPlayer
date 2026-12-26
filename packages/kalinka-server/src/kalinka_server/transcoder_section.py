"""The audio conversion section of a renderer's settings."""

from __future__ import annotations

from dataclasses import replace
from enum import Enum
from typing import Any, Callable, Mapping, NamedTuple

from .dsd_settings_carry_over import renderer_path
from .renderer_core_fields import enum_field, outcome
from .renderer_prefs import RendererPreferences
from .transcoding_settings import (
    DSD_SETTINGS,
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

_RENDERER_DSD = frozenset(renderer_path(name) for name in DSD_SETTINGS)

_AT_ONCE = "A change restarts the playing track where it is."
_NOT_RUNNING = (
    "The conversion service is not running on the server, so nothing is "
    "converted now."
)


class _Setting(NamedTuple):
    title: str
    description: str
    details: str
    options: dict[Enum, tuple[str, str]]
    #: Starts a group of settings under this title.
    heading: str | None = None


_SETTINGS = {
    "mode": _Setting(
        "Convert tracks",
        "Which tracks the server converts before they are played.",
        "The server can convert a track to another format or sample rate, and "
        "send the result to the output instead of the original. Each output "
        "has its own choice.\n\n"
        "**Automatic**\n"
        "- Tracks the output can play reach it unchanged.\n"
        "- Tracks it cannot play are converted to PCM. That includes DSD, "
        "unless it reaches the DAC as native DSD or DoP.\n"
        "- Lossless tracks above the rate the output plays at are lowered to "
        "it, because the output would do that anyway.\n"
        "- The format and rate are chosen for you. The DSD settings below "
        "apply.\n\n"
        "**Enabled**\n"
        "- Files that already match the chosen format and rate play directly "
        "unless they join a continuous conversion.\n"
        "- Use it to save network traffic, or to give a DAC one fixed rate.\n"
        "- Bluetooth and AirPlay are never converted.\n\n"
        "**Disabled**\n"
        "- Nothing is converted here.\n"
        "- An output that can turn DSD into PCM itself does so, with the DSD "
        "settings on its own page.\n"
        "- Tracks the output cannot play are skipped, with the reason.",
        {
            TranscodeMode.automatic: (
                "Automatic",
                "Converts only what the output cannot play in full.",
            ),
            TranscodeMode.enabled: (
                "Enabled",
                "Applies the settings below to every track.",
            ),
            TranscodeMode.disabled: ("Disabled", "Never converts."),
        },
    ),
    "format": _Setting(
        "Format",
        "What converted tracks are sent as.",
        "**PCM (WAV)**\n"
        "- Lossless and uncompressed.\n"
        "- The least work for the server and the output, and the most "
        "traffic. The best choice on a home network.\n\n"
        "**FLAC**\n"
        "- Lossless, at about half the traffic of PCM.\n"
        "- The server compresses the audio and the output unpacks it "
        "again.\n\n"
        "**Ogg Vorbis**\n"
        "- Lossy, at about 256 kbit/s and no more than 48 kHz.\n"
        "- The least traffic, for a slow or metered connection.\n\n"
        "Compatible outputs receive a continuous stream across matching tracks in all three formats. "
        "If the output cannot play the chosen format, or runs an older version "
        "that cannot take every PCM stream, FLAC or PCM is used instead. "
        + _AT_ONCE,
        {
            TranscodeFormat.wav: ("PCM (WAV)", "Lossless and uncompressed."),
            TranscodeFormat.flac: (
                "FLAC",
                "Lossless, at about half the traffic of PCM.",
            ),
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
        "**Match the output’s rate**\n"
        "- The server resamples up or down to the rate the output plays at. "
        "For example, it sends a 44.1 kHz track to a 48 kHz browser at 48 kHz.\n"
        "- If the output plays several rates, the server keeps the track’s "
        "rate when possible. If the output reports none, the same rules "
        "as **Same as the track** apply.\n\n"
        "**Same as the track**\n"
        "- Keeps the track’s own rate, even above the one the output plays "
        "at, unless the output refuses it.\n\n"
        "**A fixed rate**\n"
        "- Every track is resampled to it, up or down. Going up adds traffic, "
        "not detail.\n\n" + _AT_ONCE,
        {
            TranscodeRate.output: (
                "Up to the output’s rate",
                "Lowers only what the output would lower anyway.",
            ),
            TranscodeRate.match_output: (
                "Match the output’s rate",
                "Resamples up or down on the server to match the output.",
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
        "needed.\n\n" + _AT_ONCE,
        {
            DsdPcmRate.auto: ("Automatic", "Goes by Resample to."),
            DsdPcmRate.x1: ("44.1 or 48 kHz", ""),
            DsdPcmRate.x2: ("88.2 or 96 kHz", ""),
            DsdPcmRate.x4: ("176.4 or 192 kHz", ""),
            DsdPcmRate.x8: ("352.8 or 384 kHz", ""),
        },
        heading="DSD",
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
        "itself.\n\n" + _AT_ONCE,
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
        "- Peaks above it clip.\n\n" + _AT_ONCE,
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
    """An output's audio conversion settings, kept in the renderer preferences.

    @param available Whether a transcoder is running.
    @param on_changed Takes the renderer id once a changed setting is saved.
    @param leaves_dsd Whether that renderer says what DSD it plays as DSD, and
        so leaves the rest to be converted here.
    """

    def __init__(
        self,
        prefs: RendererPreferences,
        available: Callable[[], bool],
        on_changed: Callable[[str], None],
        leaves_dsd: Callable[[str], bool] = lambda _: False,
    ):
        self._prefs = prefs
        self._available = available
        self._on_changed = on_changed
        self._leaves_dsd = leaves_dsd

    def owns(self, path: str) -> bool:
        prefix, _, name = path.rpartition(".")
        return prefix == SECTION_PATH and name in _SETTINGS

    def replaces(self, renderer_id: str) -> frozenset[str]:
        # With nothing converted here, the renderer converts DSD by its own.
        converts = (
            self._available()
            and self._prefs.transcoding(renderer_id).mode is not TranscodeMode.disabled
        )
        return (
            _RENDERER_DSD
            if converts and self._leaves_dsd(renderer_id)
            else frozenset()
        )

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
            if setting.heading:
                field["heading"] = setting.heading
            if name != "mode":
                modes = [TranscodeMode.enabled]
                if name in DSD_SETTINGS:
                    modes.append(TranscodeMode.automatic)
                field["active_when"] = {
                    "path": MODE_PATH,
                    "values": [mode.value for mode in modes],
                }
            elif not self._available():
                field["description"] += " " + _NOT_RUNNING
            fields.append(field)
        return {
            "path": SECTION_PATH,
            "title": "Audio conversion",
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
            self._on_changed(renderer_id)
        return outcomes
