"""Minimal CUE-sheet parser for CD rips, as one image or as a file per track.

Reads the disc header (PERFORMER/TITLE/REM GENRE/REM DATE) and per-track
TITLE/PERFORMER/INDEX and the type of each referenced file and track.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..cue_audio import CueSegment, image_geometry
from ..storage import DirEntry, FileStorage

# cp1251 before latin-1 keeps Cyrillic titles readable; see _decode.
_ENCODINGS = ("utf-8-sig", "utf-16", "cp1251", "latin-1")

# Bumped when parse_cue reads a sheet differently, so the files it describes are read again.
CUE_READER_VERSION = 2

_INDEX_RE = re.compile(r"^\s*INDEX\s+(\d+)\s+(\d+):(\d+):(\d+)")
_QUOTED_RE = re.compile(r'"([^"]*)"')


class CueSheetRefused(PermissionError):
    """The storage answers but will not open this cue sheet."""


@dataclass
class CueTrack:
    number: Optional[int]
    title: Optional[str]
    performer: Optional[str]
    mode: str
    index01: Optional[int] = None
    index00: Optional[int] = None

    @property
    def start_seconds(self) -> Optional[float]:
        return self.index01 / 75 if self.index01 is not None else None


@dataclass
class CueFile:
    name: str
    tracks: List[CueTrack] = field(default_factory=list)
    kind: str = ""

    def matches(self, basename: str) -> bool:
        return os.path.basename(self.name.replace("\\", "/")).casefold() == basename.casefold()

    def segments(self, storage: FileStorage, path: str) -> list[tuple[CueTrack, CueSegment]]:
        """Windows in this FILE's own timebase. A data track and its pregap
        are excluded. Mixed-mode BIN offsets are meaningful only when every
        sector in the image has the same physical size."""
        raw = path.lower().endswith(".bin")
        if raw and (self.kind != "BINARY" or not self.matches(os.path.basename(path))):
            return []
        if not any(t.mode == "AUDIO" for t in self.tracks):
            return []
        only = self.tracks[0] if len(self.tracks) == 1 else None
        if not raw and only is not None and 0 in (only.index00, only.index01):
            return []  # A file per track, played whole, with any gap it opens with.
        frames, rate, channels, dtype = image_geometry(storage, path)
        numbers = [t.number for t in self.tracks]
        if None in numbers or len(set(numbers)) != len(numbers):
            raise ValueError("Missing or duplicate track number")
        starts = []
        for track in self.tracks:
            sector = track.index01
            if track.mode != "AUDIO":
                if not raw or track.mode not in {"MODE1/2352", "MODE2/2352"}:
                    raise ValueError(f"Unsupported track mode {track.mode}")
                if track.index00 is not None:
                    if sector is None or sector < track.index00 or sector * rate >= frames * 75:
                        raise ValueError("Invalid data track index")
                    sector = track.index00
            if sector is None:
                raise ValueError("Missing track index")
            starts.append((sector * rate + 37) // 75)
        windows = []
        for track, start, end in zip(self.tracks, starts, starts[1:] + [frames]):
            if start >= end:
                raise ValueError("Track indexes outside playable audio")
            if track.mode == "AUDIO":
                segment = CueSegment(start, end, rate, channels, dtype, track.number)
                max_overhead = 60 if dtype == "int32" else 36
                if segment.data_size > 0xffffffff - max_overhead:
                    raise ValueError("Track too large for a RIFF WAV stream")
                windows.append((track, segment))
        return windows


@dataclass
class CueSheet:
    performer: Optional[str] = None
    title: Optional[str] = None
    genre: Optional[str] = None
    date: Optional[str] = None
    disc_number: Optional[int] = None
    digest: str = ""
    files: List[CueFile] = field(default_factory=list)

    def signature(self, path: str) -> str:
        return f"{path}|{CUE_READER_VERSION}|{self.digest}"

    def file_for(self, basename: str) -> Optional[CueFile]:
        for file in self.files:
            if file.matches(basename):
                return file
        # A same-stem cue often names the image before it was transcoded.
        return self.files[0] if len(self.files) == 1 else None

    def tracks_for(self, audio_basename: str) -> List[CueTrack]:
        file = self.file_for(audio_basename)
        return file.tracks if file else []


def _decode(raw: bytes) -> str:
    # A wrong encoding can decode without erroring (utf-16 on single-byte text
    # yields garbage), so prefer whichever produces the ASCII cue keywords.
    fallback: Optional[str] = None
    for enc in _ENCODINGS:
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
        if fallback is None:
            fallback = text
        up = text.upper()
        if "TRACK" in up and "FILE" in up:
            return text
    return fallback if fallback is not None else raw.decode("latin-1", errors="replace")


def _quoted(line: str, keyword: str) -> Optional[str]:
    """Value after KEYWORD, preferring a quoted form, else the bare remainder."""
    rest = line.strip()[len(keyword):].strip()
    if not rest:
        return None
    m = _QUOTED_RE.search(rest)
    return m.group(1).strip() if m else rest.strip('"').strip()


def parse_cue(storage: FileStorage, path: str) -> Optional[CueSheet]:
    """Parse a cue. A missing or empty sheet has no tracks.

    @raise CueSheetRefused If the storage refuses this sheet while it still
        lists the sheet's folder.
    @raise OSError For any other storage failure, a refused login included.
    """
    try:
        with storage.open(path) as fh:
            raw = fh.read()
            text = _decode(raw)
    except FileNotFoundError:
        return None
    except PermissionError as error:
        # A refused login refuses the listing too, and that must propagate as it is.
        storage.listdir(os.path.dirname(path))
        raise CueSheetRefused(str(error)) from error

    sheet = CueSheet(digest=hashlib.sha256(raw).hexdigest())
    current: Optional[CueFile] = None
    track: Optional[CueTrack] = None
    # The track a FILE line interrupted, and its file: a per-track rip may put
    # its indexes under the next FILE, as EAC does when it appends each gap.
    spanning: Optional[tuple[CueFile, CueTrack]] = None

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        upper = s.upper()
        keyword = upper.split(maxsplit=1)[0]

        if upper.startswith("REM DISCNUMBER"):
            number = _quoted(s[3:].strip(), "DISCNUMBER")
            if number and number.isdigit():
                sheet.disc_number = int(number)
        elif upper.startswith("REM GENRE"):
            sheet.genre = _quoted(s[3:].strip(), "GENRE")
        elif upper.startswith("REM DATE"):
            sheet.date = _quoted(s[3:].strip(), "DATE")
        elif upper.startswith("REM "):
            continue
        elif keyword == "FILE":
            name = _quoted(s, "FILE")
            # Strip the trailing type token (WAVE / MP3 / ...) if it leaked in.
            if name and not _QUOTED_RE.search(s):
                name = name.rsplit(maxsplit=1)[0]
            if track is not None and current is not None:
                spanning = (current, track)
            current = CueFile(name=name or "", kind=s.split()[-1].upper())
            sheet.files.append(current)
            track = None
        elif keyword == "TRACK":
            spanning = None
            parts = s.split()
            num = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            track = CueTrack(number=num, title=None, performer=None,
                             mode=parts[-1].upper())
            if current is None:
                current = CueFile(name="")
                sheet.files.append(current)
            current.tracks.append(track)
        elif upper.startswith("TITLE"):
            value = _quoted(s, "TITLE")
            if track is not None:
                track.title = value
            else:
                sheet.title = value
        elif upper.startswith("PERFORMER"):
            value = _quoted(s, "PERFORMER")
            if track is not None:
                track.performer = value
            else:
                sheet.performer = value
        elif upper.startswith("INDEX"):
            m = _INDEX_RE.fullmatch(upper)
            if m is None:
                continue
            mm, ss, ff = int(m.group(2)), int(m.group(3)), int(m.group(4))
            if ss >= 60 or ff >= 75:
                continue
            sector = (mm * 60 + ss) * 75 + ff
            number = int(m.group(1))
            if (
                track is None
                and number in (0, 1)
                and spanning is not None
                and spanning[1].index01 is None
            ):
                # The track's audio is in this file. A gap it left at the end
                # of the previous file is in that file's timebase, not this one's.
                listed_in, track = spanning
                listed_in.tracks[:] = [t for t in listed_in.tracks if t is not track]
                track.index00 = None
                current.tracks.append(track)
                spanning = None
            if track is not None:
                if number == 1:
                    track.index01 = sector
                elif number == 0:
                    track.index00 = sector

    if not any(f.tracks for f in sheet.files):
        return None
    return sheet


class CueSheets:
    """Finds and parses the cue sheets beside audio files, listing each
    directory and parsing each sheet once: a scan reads every file of an
    album folder in turn, and each would otherwise list it again.

    @note Keeps what it listed, parsed and was refused for as long as it
        lives, so it is made for one scan; one thread uses it at a time.
    """

    def __init__(self, roots=None) -> None:
        self._roots = roots
        self._listed: Dict[str, List] = {}
        self._parsed: Dict[str, Optional[CueSheet]] = {}
        self._refused: Dict[str, CueSheetRefused] = {}

    def has_no_candidates(self, path: str) -> bool:
        return self._listed.get(os.path.dirname(path)) == []

    def listed(self, directory: str, entries: List[DirEntry]) -> None:
        self._listed[directory] = [e for e in entries if e.name.lower().endswith(".cue")]

    def signature(self, storage: FileStorage, path: str) -> Optional[str]:
        cue = self.find_for(storage, path)
        sheet = self.parse(storage, cue) if cue else None
        return sheet.signature(cue) if sheet else None

    def find_for(self, storage: FileStorage, audio_path: str) -> Optional[str]:
        """Locate a sibling .cue describing this audio file.

        Prefers a same-stem .cue (the common single-file-rip layout);
        otherwise scans the directory for a .cue whose FILE line references
        this file. One directory listing either way, which is what keeps it
        affordable over a share.

        @raise CueSheetRefused If no sheet it can read references this file
            and one beside it is refused, which may be the one that does.
        """
        directory = os.path.dirname(audio_path)
        base = os.path.basename(audio_path)
        stem = os.path.splitext(base)[0]

        candidates = self._listed.get(directory)
        if candidates is None:
            try:
                entries = storage.listdir(directory)
            except FileNotFoundError:
                return None
            candidates = [e for e in entries if e.name.lower().endswith(".cue")]
            self._listed[directory] = candidates

        same_stem = stem.lower() + ".cue"
        for entry in candidates:
            if entry.name.lower() == same_stem:
                return entry.path

        # sorted() so several cue files resolve deterministically (listing order
        # is storage-defined).
        refusal = None
        for entry in sorted(candidates, key=lambda e: e.name):
            try:
                sheet = self.parse(storage, entry.path)
            except CueSheetRefused as error:
                refusal = refusal or error
                continue
            if sheet and any(
                f.matches(base) for f in sheet.files
            ):
                return entry.path
        if refusal is not None:
            raise refusal
        return None

    def parse(self, storage: FileStorage, cue_path: str) -> Optional[CueSheet]:
        """:func:`parse_cue`, once per sheet, a refusal included."""
        if cue_path in self._refused:
            raise self._refused[cue_path]
        if cue_path not in self._parsed:
            allowed = self._roots is None or storage.contains(cue_path, self._roots)
            try:
                self._parsed[cue_path] = parse_cue(storage, cue_path) if allowed else None
            except CueSheetRefused as refusal:
                self._refused[cue_path] = refusal
                raise
        return self._parsed[cue_path]


def find_cue_for(storage: FileStorage, audio_path: str) -> Optional[str]:
    """:meth:`CueSheets.find_for`, listing afresh."""
    return CueSheets().find_for(storage, audio_path)
