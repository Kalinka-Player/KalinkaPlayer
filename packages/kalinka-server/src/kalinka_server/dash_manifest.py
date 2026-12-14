"""The DASH manifests a renderer plays, read the way the native renderer does.

One profile: a static presentation of a single Period whose audio is FLAC or
AAC in fragmented MP4, addressed through a SegmentTemplate with a
SegmentTimeline that runs unbroken from zero. Anything else is refused, as
``DashManifest.cpp`` refuses it, so a manifest plays the same whichever side
reads it.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Iterator, Optional
from urllib.parse import urljoin, urlsplit

_NAMESPACE = "urn:mpeg:dash:schema:mpd:2011"
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_SEGMENTS = 100_000
_MAX_URL_CHARS = 16384
_MAX_NUMBER = 1_000_000_000_000
_WEEK_S = 7 * 86400

#: RFC 6381 codec names, to the names TrackSource.audio_codec uses.
CODECS = {
    "flac": "flac",
    "fLaC": "flac",
    "mp4a.40.2": "aac",
    "mp4a.40.5": "aac",
    "mp4a.40.29": "aac",
}

_DURATION = re.compile(r"P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?")


class UnsupportedManifest(ValueError):
    """The manifest is malformed, or outside the one profile played."""


@dataclass(frozen=True)
class DashSegment:
    url: str
    #: In the manifest's timescale.
    duration: int


@dataclass(frozen=True)
class DashManifest:
    """The one representation of a manifest that gets played.

    The URLs are whatever the manifest named and may carry a signature, so
    they must never reach a log.
    """

    #: "flac" or "aac".
    codec: str
    timescale: int
    initialization: str
    segments: tuple[DashSegment, ...]


def _invalid() -> UnsupportedManifest:
    return UnsupportedManifest("Unsupported or invalid DASH audio manifest")


def _number(text: Optional[str]) -> int:
    if not text or not text.isascii() or not text.isdigit():
        raise _invalid()
    value = int(text)
    if value > _MAX_NUMBER:
        raise _invalid()
    return value


def _seconds(text: Optional[str]) -> float:
    match = _DURATION.fullmatch(text) if text and len(text) <= 64 else None
    if match is None:
        raise _invalid()
    total = sum(
        float(part) * unit
        for part, unit in zip(match.groups(), (86400, 3600, 60, 1))
        if part is not None
    )
    if total > _WEEK_S:
        raise _invalid()
    return total


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    return node.findall(f"{{{_NAMESPACE}}}{name}")


def _only_child(node: ET.Element, name: str) -> Optional[ET.Element]:
    found = _children(node, name)
    if len(found) > 1:
        raise _invalid()
    return found[0] if found else None


def _resolve(reference: str, base: str) -> str:
    refused = UnsupportedManifest("DASH requires HTTP or HTTPS media URLs")
    try:
        url = urljoin(base, reference) if base else reference
        parts = urlsplit(url)
        # Reading the port is what checks it.
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise refused from None
    if (
        not host
        or parts.scheme not in ("http", "https")
        or len(url) > _MAX_URL_CHARS
        or any(char <= " " or char == "\x7f" for char in url)
    ):
        raise refused
    return url


class _Template:
    """A SegmentTemplate URL pattern, and what its identifiers stand for."""

    def __init__(self, base_url: str, representation: str, bandwidth: int):
        self._base_url = base_url
        self._representation = representation
        self._bandwidth = bandwidth

    def expand(self, pattern: str, time: int, number: int) -> str:
        parts = pattern.split("$")
        # Text and identifiers alternate, so an unclosed one leaves an even count.
        if len(parts) % 2 == 0:
            raise _invalid()
        out = []
        for index, part in enumerate(parts):
            out.append(part if index % 2 == 0 else self._identifier(part, time, number))
        return _resolve("".join(out), self._base_url)

    def _identifier(self, token: str, time: int, number: int) -> str:
        if not token:
            return "$"
        if token == "RepresentationID":
            return self._representation
        name, percent, width = token.partition("%")
        values = {"Number": number, "Time": time, "Bandwidth": self._bandwidth}
        if name not in values:
            raise _invalid()
        digits = str(values[name])
        if not percent:
            return digits
        if not width.startswith("0") or not width.endswith("d"):
            raise _invalid()
        padded = _number(width[1:-1])
        if not 0 < padded <= 20:
            raise _invalid()
        return digits.zfill(padded)


def _timeline(
    timeline: ET.Element, timescale: int, end_time: int
) -> Iterator[tuple[int, int]]:
    """Each segment's start and duration, in order."""
    entries = _children(timeline, "S")
    time = 0
    count_so_far = 0
    for position, entry in enumerate(entries):
        if entry.get("t") is not None and _number(entry.get("t")) != time:
            raise _invalid()
        duration = _number(entry.get("d"))
        if not duration or duration > timescale * 3600:
            raise _invalid()
        repeat = entry.get("r")
        count = 1
        if repeat == "-1":
            limit = end_time
            if position + 1 < len(entries):
                limit = _number(entries[position + 1].get("t"))
            if limit <= time:
                raise _invalid()
            count = (limit - time + duration - 1) // duration
        elif repeat is not None:
            count += _number(repeat)
        if (
            count > _MAX_SEGMENTS - count_so_far
            or duration * count > timescale * _WEEK_S - time
        ):
            raise _invalid()
        count_so_far += count
        for _ in range(count):
            yield time, duration
            time += duration


def parse(data: bytes, manifest_url: str = "") -> DashManifest:
    """Read a manifest, choosing the representation the native renderer would.

    @param manifest_url Where it came from, for the URLs it names relative to
        itself; empty for one that was not fetched from anywhere, whose URLs
        must then be absolute.
    @raise UnsupportedManifest If it is malformed, encrypted, or outside the
        profile.
    """
    if not data or len(data) > _MAX_MANIFEST_BYTES:
        raise _invalid()
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise _invalid()
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError):
        # An encoding the parser does not read is one of the last two.
        raise _invalid() from None
    if root.tag != f"{{{_NAMESPACE}}}MPD" or root.get("type", "static") != "static":
        raise _invalid()
    if any(node.tag.endswith("}ContentProtection") for node in root.iter()):
        raise UnsupportedManifest("Encrypted DASH audio is not supported")

    duration_s = _seconds(root.get("mediaPresentationDuration"))
    period = _only_child(root, "Period")
    if period is None or duration_s <= 0:
        raise _invalid()
    if period.get("start") is not None and _seconds(period.get("start")) != 0:
        raise _invalid()

    chosen = None
    for adaptation in _children(period, "AdaptationSet"):
        for representation in _children(adaptation, "Representation"):
            codec = representation.get("codecs") or adaptation.get("codecs", "")
            if codec not in CODECS:
                continue
            bandwidth = representation.get("bandwidth")
            bitrate = _number(bandwidth) if bandwidth else 0
            if chosen is None or bitrate > chosen[3]:
                chosen = (adaptation, representation, codec, bitrate)
    if chosen is None:
        raise UnsupportedManifest("DASH supports FLAC and AAC audio only")
    adaptation, representation, codec, bitrate = chosen

    base_url = _resolve(manifest_url, "") if manifest_url else ""
    initialization = media = ""
    timescale, start_number = 1, 1
    timeline = None
    for node in (root, period, adaptation, representation):
        # Alternative BaseURLs name mirrors of the same media; the first is enough.
        bases = _children(node, "BaseURL")
        if bases:
            base_url = _resolve((bases[0].text or "").strip(), base_url)
        if _only_child(node, "SegmentList") is not None:
            raise _invalid()
        if _only_child(node, "SegmentBase") is not None:
            raise _invalid()
        template = _only_child(node, "SegmentTemplate")
        if template is None:
            continue
        initialization = template.get("initialization") or initialization
        media = template.get("media") or media
        if template.get("timescale"):
            timescale = _number(template.get("timescale"))
        if template.get("startNumber"):
            start_number = _number(template.get("startNumber"))
        offset = template.get("presentationTimeOffset")
        if offset and _number(offset) != 0:
            raise _invalid()
        own_timeline = _only_child(template, "SegmentTimeline")
        if own_timeline is not None:
            timeline = own_timeline
    if (
        timeline is None
        or not initialization
        or not media
        or not 0 < timescale <= 1_000_000_000
        or not start_number
    ):
        raise _invalid()

    end_time = round(duration_s * timescale)
    template = _Template(base_url, representation.get("id", ""), bitrate)
    segments = [
        DashSegment(template.expand(media, time, number), duration)
        for number, (time, duration) in enumerate(
            _timeline(timeline, timescale, end_time), start_number
        )
    ]
    covered = sum(segment.duration for segment in segments)
    # An AAC timeline also counts priming and padding the duration leaves out.
    tolerance = 0.2 if codec.startswith("mp4a") else 0.02
    if not segments or abs(covered - end_time) > timescale * tolerance:
        raise _invalid()
    return DashManifest(
        codec=CODECS[codec],
        timescale=timescale,
        initialization=template.expand(initialization, 0, start_number),
        segments=tuple(segments),
    )
