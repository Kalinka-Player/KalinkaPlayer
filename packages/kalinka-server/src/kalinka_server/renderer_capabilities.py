"""What a renderer says it can do, as its Hello and CapabilitiesChanged carry it.

Only part of it is a plugin's business: ``output`` is what DirectPlayback tells
a plugin the output can play. The rest stays with the server.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_plugin_sdk.events import RendererOutputDevice

from .media_formats import FLAC, OGG, WAV, PlayableFormats


@dataclass(frozen=True)
class DspCapabilities:
    """What the renderer's DSP is built to do, whatever it is set to."""

    dsd_to_pcm: bool = False
    #: The SignalStep kinds the renderer can report.
    steps: tuple[str, ...] = ()
    max_output_channels: int = 0


@dataclass(frozen=True)
class RendererCapabilities:
    """One renderer's capabilities, replaced whole whenever it restates them.

    ``dsp`` is None from a renderer too old to describe its DSP.
    """

    output: OutputCapabilities
    dsp: Optional[DspCapabilities] = None
    #: Sends the level of what plays while a session asks for it.
    levels: bool = False
    #: The levels carry the spectrum when the session asks for that too.
    spectrum: bool = False
    formats: PlayableFormats = PlayableFormats()
    #: The sound card it plays through, and whether it is there; None when its
    #: output names no card, or from a renderer too old to say.
    output_device: Optional[RendererOutputDevice] = None
    #: PCM rates played without resampling; empty when unknown.
    output_rates: tuple[int, ...] = ()
    #: PCM rates taken, resampled on the way out or not; empty when unknown.
    accepted_rates: tuple[int, ...] = ()
    #: DSD rates that reach the sound card as DSD; None from a renderer too old
    #: to say, which converts the others itself.
    dsd_rates: Optional[tuple[int, ...]] = None
    music_pcm: int = 0
    music_history_by_rate: tuple[tuple[int, int], ...] = ()

    def supports_continuous(self, media_type: str) -> bool:
        """Whether this transport carries a single run with playout feedback."""
        if media_type == OGG:
            return self.music_pcm >= 2
        return self.music_pcm >= 1 and media_type in (WAV, FLAC)

    @property
    def direct(self) -> bool:
        """Whether Direct output is on, which alone keeps the DSP of a renderer
        from converting DSD."""
        return self.dsp is not None and not self.dsp.dsd_to_pcm
