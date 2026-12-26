"""How a local MusicBrainz copy stores a release group.

One record holds a release group with all its releases and their tracklists:

    releases, recordings            counts
    group id, release ids, recording ids    16 bytes each
    everything else                 zstd, with the copy's own dictionary

Ids are random bytes no compressor shrinks, so they stay outside. A recording
is written once however many releases of the group carry it, and a track is a
reference to one. Numbers are LEB128 varints, signed ones zigzag-coded.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Callable, List, NamedTuple, Optional

#: The layout :func:`decode_group` reads, as a copy's ``meta`` table names it.
SNAPSHOT_FORMAT = 1


class Track(NamedTuple):
    medium: int
    position: int
    recording_id: str
    title: str
    length_s: int
    #: Credit reference of the recording's artist.
    credit: int


@dataclass
class Release:
    id: str
    title: str
    credit: int
    status: int
    language: int
    #: ``YYYY``, ``YYYY-MM`` or ``YYYY-MM-DD``; None when undated.
    date: Optional[str]
    country: int
    has_front: bool
    tracks: List[Track] = field(default_factory=list)


@dataclass
class ReleaseGroup:
    id: str
    title: str
    credit: int
    #: The most voted for first.
    genres: List[int]
    releases: List[Release]


class _Reader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.position = 0

    def number(self) -> int:
        data, at = self._data, self.position
        byte = data[at]
        at += 1
        value = byte & 127
        shift = 7
        while byte > 127:
            byte = data[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
        self.position = at
        return value

    def signed(self) -> int:
        value = self.number()
        return (value >> 1) ^ -(value & 1)

    def text(self) -> str:
        return self.take(self.number()).decode()

    def take(self, size: int) -> bytes:
        start = self.position
        self.position = start + size
        return self._data[start : self.position]

    def rest(self) -> bytes:
        return self._data[self.position :]


def _date(year: int, month_day: int) -> Optional[str]:
    if not year:
        return None
    month, day = divmod(month_day, 100)
    if not month:
        return f"{year:04}"
    return f"{year:04}-{month:02}-{day:02}" if day else f"{year:04}-{month:02}"


def decode_group(
    record: bytes, decompress: Callable[[bytes], bytes], with_tracks: bool = True
) -> ReleaseGroup:
    """Read one release group's record.

    @param decompress Expands the compressed part, with the dictionary of the
        copy the record comes from.
    @param with_tracks False leaves the tracklists out, which take most of the
        time.
    """
    ids = _Reader(record)
    release_count, recording_count = ids.number(), ids.number()

    def take_id() -> str:
        return str(uuid.UUID(bytes=ids.take(16)))

    group_id = take_id()
    release_ids = [take_id() for _ in range(release_count)]
    recordings_at = ids.position
    ids.take(16 * recording_count)

    body = _Reader(decompress(ids.rest()))
    body.number()  # primary type
    for _ in range(body.number()):
        body.number()  # secondary type
    genres = [body.number() for _ in range(body.number())]
    title, credit = body.text(), body.number()
    releases = []
    for release_id in release_ids[: body.number()]:
        flags = body.number()
        releases.append(
            Release(
                id=release_id,
                title=title if flags & 4 else body.text(),
                credit=credit if flags & 2 else body.number(),
                status=flags >> 3,
                language=body.number(),
                date=_date(body.number(), body.number()),
                country=body.number(),
                has_front=bool(flags & 1),
            )
        )

    group = ReleaseGroup(group_id, title, credit, genres, releases)
    if not with_tracks:
        return group

    ids.position = recordings_at
    recording_ids = [take_id() for _ in range(recording_count)]
    recordings = body.number()
    slots: List[List[tuple]] = []
    recording = -1
    for _ in releases:
        placed: List[tuple] = []
        while medium := body.number():
            position = 0
            for _ in range(body.number()):
                position += body.signed() + 1
                recording += body.signed() + 1
                placed.append((medium - 1, position, recording))
        slots.append(placed)
    length_offsets = [[body.signed() for _ in placed] for placed in slots]
    lengths = [body.number() for _ in range(recordings)]
    credits = [body.number() for _ in range(recordings)]
    titles = body.rest().decode().split("\0")

    for release, placed, offsets in zip(releases, slots, length_offsets):
        release.tracks = [
            Track(
                medium=medium,
                position=position,
                recording_id=recording_ids[index],
                title=titles[index],
                length_s=lengths[index] + offset,
                credit=credits[index] - 1 if credits[index] else credit,
            )
            for (medium, position, index), offset in zip(placed, offsets)
        ]
    return group
