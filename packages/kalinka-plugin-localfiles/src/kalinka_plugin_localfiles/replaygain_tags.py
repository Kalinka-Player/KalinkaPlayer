"""Read track and album ReplayGain from ID3, Vorbis and MP4 tag mappings,
and from a Musepack stream header."""

import math


def read_replaygain(tags: dict) -> dict[str, float]:
    values = {key.lower().removeprefix("txxx:"): value for key, value in tags.items()}
    result = {}
    for scope in ("track", "album"):
        for kind in ("gain", "peak"):
            raw = values.get(f"replaygain_{scope}_{kind}")
            if isinstance(raw, (list, tuple)):
                raw = raw[0] if raw else None
            try:
                value = float(str(raw).strip().lower().removesuffix("db").strip())
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and (kind != "peak" or value > 0):
                field = (
                    f"replaygain_{kind}"
                    if scope == "track"
                    else f"replaygain_album_{kind}"
                )
                result[field] = value
    return result


def read_musepack_replaygain(info) -> dict[str, float]:
    """The ReplayGain in mutagen's account of a Musepack stream header. An
    unmeasured stream's peak is zero."""
    result = {}
    for scope, prefix in (("title", "replaygain"), ("album", "replaygain_album")):
        gain = getattr(info, f"{scope}_gain", None)
        peak = getattr(info, f"{scope}_peak", None)
        if gain is not None and peak:
            result[f"{prefix}_gain"] = float(gain)
            # mutagen gives the peak against twice full scale.
            result[f"{prefix}_peak"] = float(peak) * 2
    return result
