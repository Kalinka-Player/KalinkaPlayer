"""The music on the streamer under test: every format and every way of filing
music that has gone wrong before, made here, plus real recordings for what
only real music exercises (Smart Search).

Each made track is a tone of its own pitch, so a recording of what the sound
card played says which track that was.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

import numpy as np
from mutagen.dsf import DSF
from mutagen.id3 import TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK

from recordings import ART_OF_FUGUE, GOLDBERG, Album as RecordedAlbum, fetch

MUSIC_DIR = "/srv/kalinka/music"
TRACK_SECONDS = 30
#: Far enough apart to tell with a window well under a second, and clear of each other's harmonics.
_FIRST_PITCH_HZ, _PITCH_STEP_HZ = 310, 37
_DSD_RATE = 2_822_400
#: The same on every stage: music moved to a new streamer keeps its dates, and
#: a file with another one counts as edited.
_WRITTEN_AT = 1_735_689_600.0


@dataclass(frozen=True)
class Encoding:
    """A file format as ffmpeg writes it."""

    extension: str
    arguments: tuple[str, ...]
    sample_rate: int = 44100


FLAC_CD = Encoding("flac", ("-c:a", "flac"))
FLAC_96 = Encoding("flac", ("-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"), 96000)
FLAC_192 = Encoding("flac", ("-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"), 192000)
MP3 = Encoding("mp3", ("-c:a", "libmp3lame", "-b:a", "192k"))
VORBIS = Encoding("ogg", ("-c:a", "libvorbis", "-q:a", "5"))
AAC = Encoding("m4a", ("-c:a", "aac", "-b:a", "192k"))
WAV = Encoding("wav", ("-c:a", "pcm_s16le",), 48000)
DSD64 = Encoding("dsf", (), _DSD_RATE)


@dataclass(frozen=True)
class Tone:
    """One made track: what its file says it is, and the pitch it plays."""

    path: str
    title: str
    artist: str
    album: str
    number: int
    pitch: int
    encoding: Encoding
    album_artist: str
    disc: Optional[int] = None
    genre: str = "Electronic"
    year: int = 2001

    @property
    def location(self) -> str:
        return f"{MUSIC_DIR}/{self.path}"


@dataclass
class Shelf:
    """Hands out paths and pitches as albums are described."""

    tones: list[Tone] = field(default_factory=list)

    def album(self, folder: str, artist: str, album: str, titles: tuple[str, ...], encoding: Encoding,
              *, artists: tuple[str, ...] = (), disc: Optional[int] = None, **facts) -> None:
        for number, title in enumerate(titles, start=1):
            self.tones.append(
                Tone(
                    path=f"{folder}/{number:02d} {title}.{encoding.extension}",
                    title=title,
                    artist=artists[number - 1] if artists else artist,
                    album=album,
                    number=number,
                    pitch=_FIRST_PITCH_HZ + _PITCH_STEP_HZ * len(self.tones),
                    encoding=encoding,
                    album_artist=artist,
                    disc=disc,
                    **facts,
                )
            )


def _made_library() -> tuple[Tone, ...]:
    shelf = Shelf()
    shelf.album("The Test Tones/Signal Path", "The Test Tones", "Signal Path",
                ("Carrier", "Sideband", "Envelope", "Noise Floor"), FLAC_CD, genre="Electronic", year=1999)
    shelf.album("The Test Tones/Above Hearing", "The Test Tones", "Above Hearing",
                ("Ninety Six",), FLAC_96, genre="Electronic", year=2012)
    shelf.album("The Test Tones/Further Above", "The Test Tones", "Further Above",
                ("One Ninety Two",), FLAC_192, genre="Electronic", year=2013)
    shelf.album("Lossy Letters/Perceptual", "Lossy Letters", "Perceptual",
                ("Layer Three",), MP3, genre="Jazz", year=1984)
    shelf.album("Lossy Letters/Residue", "Lossy Letters", "Residue", ("Floor Curve",), VORBIS, genre="Jazz", year=1986)
    shelf.album("Lossy Letters/Window Shape", "Lossy Letters", "Window Shape",
                ("Long Block",), AAC, genre="Jazz", year=1988)
    shelf.album("Plain Wave/Uncompressed", "Plain Wave", "Uncompressed", ("Samples",), WAV, genre="Ambient", year=1978)
    shelf.album("One Bit/Stream", "One Bit", "Stream", ("Density",), DSD64, genre="Ambient", year=2005)
    shelf.album("Björk Ångström/Überraschung — №1", "Björk Ångström", "Überraschung — №1",
                ("Søvnløs", "夜の音", "Ты и я"), FLAC_CD, genre="Folk", year=2008)
    for disc, titles in ((1, ("Overture", "First Act")), (2, ("Second Act", "Finale"))):
        shelf.album(f"The Test Tones/Two Halves/CD{disc}", "The Test Tones", "Two Halves",
                    titles, FLAC_CD, disc=disc, genre="Soundtrack", year=2015)
    shelf.album("Compilations/Four Corners", "Various Artists", "Four Corners",
                ("North", "East", "South", "West"), MP3,
                artists=("Ada North", "Bo East", "Cy South", "Di West"), genre="Pop", year=1995)
    return tuple(shelf.tones)


TONES = _made_library()

#: One file holding an album, with a cue sheet beside it that names its tracks.
CUE_FOLDER = "The Test Tones/Single File"
CUE_ALBUM = "Single File"
CUE_ARTIST = "The Test Tones"
CUE_YEAR = 2003
CUE_TITLES = ("Opening", "Middle", "Closing")
CUE_PITCHES = (1910, 2010, 2110)
CUE_TRACK_SECONDS = 20

#: Real recordings: one album on the streamer, one on a network share.
LOCAL_RECORDINGS = GOLDBERG
SHARED_RECORDINGS = ART_OF_FUGUE

TRACK_COUNT = len(TONES) + len(CUE_TITLES) + len(LOCAL_RECORDINGS.recordings) + len(SHARED_RECORDINGS.recordings)


def tone(title: str) -> Tone:
    return next(tone for tone in TONES if tone.title == title)


def write_library(folder: Path, share: Path, cache: Path) -> None:
    """Fill ``folder`` with what goes on the streamer, ``share`` with what
    goes on the network share. Files already there are kept."""
    folder.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda tone: _write_tone(folder, tone), TONES))
    _write_cue_album(folder)
    _write_cover(folder)
    _copy_recordings(LOCAL_RECORDINGS, folder, cache)
    _copy_recordings(SHARED_RECORDINGS, share, cache)
    for root in (folder, share):
        for path in root.rglob("*"):
            os.utime(path, (_WRITTEN_AT, _WRITTEN_AT))


def _copy_recordings(album: RecordedAlbum, root: Path, cache: Path) -> None:
    target = root / album.folder
    target.mkdir(parents=True, exist_ok=True)
    for recording in album.recordings:
        shutil.copyfile(fetch(recording, cache), target / recording.planted_name)


@contextmanager
def _in_full(path: Path, root: Path) -> Iterator[Path]:
    """Where to write ``path``, which appears below ``root`` only once it is
    complete: a file found there is never made again."""
    with tempfile.TemporaryDirectory(prefix="writing-", dir=root.parent) as directory:
        part = Path(directory) / path.name
        yield part
        path.parent.mkdir(parents=True, exist_ok=True)
        part.rename(path)


def _write_tone(folder: Path, tone: Tone) -> None:
    path = folder / tone.path
    if path.exists():
        return
    with _in_full(path, folder) as part:
        if tone.encoding is DSD64:
            _write_dsf(part, tone)
        else:
            _encode(part, tone)


def _encode(path: Path, tone: Tone) -> None:
    tags = {
        "title": tone.title, "artist": tone.artist, "album": tone.album, "album_artist": tone.album_artist,
        "track": str(tone.number), "genre": tone.genre, "date": str(tone.year),
        "disc": str(tone.disc) if tone.disc else "",
        "compilation": "1" if tone.album_artist == "Various Artists" else "",
    }
    _ffmpeg(
        *_sine(tone.pitch, tone.encoding.sample_rate, TRACK_SECONDS), "-ac", "2", *tone.encoding.arguments,
        *(argument for name, value in tags.items() if value for argument in ("-metadata", f"{name}={value}")),
        str(path),
    )


def _sine(pitch: int, rate: int, seconds: int) -> tuple[str, ...]:
    return "-f", "lavfi", "-i", f"sine=frequency={pitch}:sample_rate={rate}:duration={seconds}"


def _ffmpeg(*arguments: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *arguments], check=True)


def _write_cover(folder: Path) -> None:
    cover = folder / "The Test Tones/Signal Path/cover.jpg"
    if cover.exists():
        return
    with _in_full(cover, folder) as part:
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=600x600:duration=1", "-frames:v", "1", str(part))


def _write_cue_album(folder: Path) -> None:
    audio = folder / CUE_FOLDER / f"{CUE_ALBUM}.flac"
    sheet = audio.with_suffix(".cue")
    if audio.exists() and sheet.exists():
        return
    inputs = [argument for pitch in CUE_PITCHES for argument in _sine(pitch, 44100, CUE_TRACK_SECONDS)]
    with _in_full(audio, folder) as part:
        _ffmpeg(*inputs, "-filter_complex", f"concat=n={len(CUE_PITCHES)}:v=0:a=1", "-ac", "2", "-c:a", "flac", str(part))
    lines = [f'PERFORMER "{CUE_ARTIST}"', f'TITLE "{CUE_ALBUM}"', "REM GENRE Electronic", f"REM DATE {CUE_YEAR}",
             f'FILE "{audio.name}" WAVE']
    for number, title in enumerate(CUE_TITLES, start=1):
        start = (number - 1) * CUE_TRACK_SECONDS
        lines += [f"  TRACK {number:02d} AUDIO", f'    TITLE "{title}"', f'    PERFORMER "{CUE_ARTIST}"',
                  f"    INDEX 01 {start // 60:02d}:{start % 60:02d}:00"]
    with _in_full(sheet, folder) as part:
        part.write_text("\n".join(lines) + "\n")


def _write_dsf(path: Path, tone: Tone) -> None:
    """A stereo DSD64 file of the tone. The bits are a sine compared with a
    fast triangle: far simpler than a real modulator, and as pure where people hear."""
    samples = np.arange(_DSD_RATE * TRACK_SECONDS)
    carrier_period = 16
    triangle = np.abs((samples % carrier_period) / (carrier_period / 4) - 2) - 1
    bits = 0.25 * np.sin(2 * np.pi * tone.pitch * samples / _DSD_RATE) > triangle
    channel = np.packbits(bits, bitorder="little")
    block = 4096
    channel = np.pad(channel, (0, -len(channel) % block))
    data = np.stack([channel.reshape(-1, block)] * 2, axis=1).tobytes()
    total = 28 + 52 + 12 + len(data)
    header = b"DSD " + struct.pack("<QQQ", 28, total, 0)
    header += b"fmt " + struct.pack("<QIIIIIIQII", 52, 1, 0, 2, 2, _DSD_RATE, 1, len(samples), block, 0)
    header += b"data" + struct.pack("<Q", 12 + len(data))
    path.write_bytes(header + data)
    file = DSF(path)
    file.add_tags()
    for frame, value in ((TIT2, tone.title), (TPE1, tone.artist), (TPE2, tone.album_artist), (TALB, tone.album),
                         (TRCK, str(tone.number)), (TCON, tone.genre), (TDRC, str(tone.year))):
        file.tags.add(frame(encoding=3, text=value))
    file.save()
