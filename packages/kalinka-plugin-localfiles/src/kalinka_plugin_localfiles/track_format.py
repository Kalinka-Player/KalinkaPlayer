"""The format a track's file keeps its audio in, as a listing says it."""

from typing import Any, Dict

from kalinka_plugin_sdk.track_format import track_format


def stored_format(track: Dict[str, Any]) -> Dict[str, Any]:
    """A track row's format, under the names ``Track`` gives it.

    @param track A row read with ``TRACK_COLUMNS``.
    @return ``mime_type``, ``audio_codec``, ``sample_rate`` and
        ``bits_per_sample``, each None where the index does not say.
    """
    return track_format(
        mime_type=track.get("format"),
        audio_codec=track.get("audio_codec"),
        sample_rate=track.get("source_rate"),
        # MP4 records its decoder's output depth for AAC too.
        bits_per_sample=track.get("source_bits"),
    )
