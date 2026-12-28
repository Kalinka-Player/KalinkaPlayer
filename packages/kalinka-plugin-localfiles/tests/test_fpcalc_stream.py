"""Fingerprinting a track on a share without copying it.

``fpcalc`` listens to two minutes of audio, so a pipe costs it those and a
copy costs it the whole file. What a pipe cannot do is go back, or say how
long the file is.
"""

import hashlib
import io
import json
import shutil
import stat
import struct
import subprocess
import sys
import wave
from array import array
from math import sin
from unittest.mock import MagicMock, patch

import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.enricher import fpcalc
from kalinka_plugin_localfiles.enricher.acoustid_plugin import (
    AcoustIdPlugin,
    _MusicPlays,
)
from kalinka_plugin_localfiles.storage.local import LocalStorage

MB = 1024 * 1024


def _box(kind, body=b"", *, long=False):
    if long:
        return struct.pack(">I4sQ", 1, kind, 16 + len(body)) + body
    return struct.pack(">I4s", 8 + len(body), kind) + body


FTYP = _box(b"ftyp", b"M4A \0\0\0\0")
MOOV = _box(b"moov", b"i" * 40)
MDAT = _box(b"mdat", b"a" * 40)
INDEX_LAST = FTYP + MDAT + MOOV


@pytest.fixture
def stand_in(tmp_path):
    """Installs a program in fpcalc's place: ``body`` sees the audio as
    ``audio``, a pipe or a file, and its name or ``-`` as ``name``."""

    def install(body):
        path = tmp_path / "fpcalc"
        path.write_text(
            f"#!{sys.executable} -IS\n"
            "import json, sys, time\n"
            "name = sys.argv[2]\n"
            "audio = sys.stdin.buffer.raw if name == '-' else open(name, 'rb', 0)\n"
            "def take(size):\n"
            "    while size > 0 and (got := audio.read(size)): size -= len(got)\n"
            "def say(**what): print(json.dumps(what))\n" + body
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    return install


def _mp3(header=b""):
    """MPEG-1 Layer III at 128 kbit/s; the header takes the first frame."""
    frame = b"\xff\xfb\x90\x00" + bytes(413)
    first = frame[:36] + header + frame[36 + len(header) :]
    return first + frame * 8


LENGTH = b"Info" + struct.pack(">II", 1, 9)
ID3 = b"ID3\x04\0\0\0\0\x01\0" + bytes(128)


class TestWhatCanBeStreamed:
    @pytest.mark.parametrize(
        "media_type,start,streams",
        [
            ("audio/flac", b"fLaC", True),
            (None, b"", True),
            ("audio/x-musepack", b"MPCK", False),
            ("audio/aac", b"\xff\xf1", False),
            ("audio/mp4", FTYP + MOOV + MDAT, True),
            ("audio/mp4", FTYP + _box(b"free", bytes(2 * MB)) + MOOV + MDAT, True),
            ("audio/mp4", INDEX_LAST, False),
            ("audio/mp4", FTYP + _box(b"mdat", b"a" * 40, long=True) + MOOV, False),
            ("audio/mp4", FTYP + _box(b"uuid", b"u" * 40, long=True) + MOOV, True),
            ("audio/mp4", FTYP, False),
            ("audio/mp4", struct.pack(">I4s", 0, b"free") + bytes(40), False),
            ("audio/mpeg", _mp3(LENGTH), True),
            ("audio/mpeg", ID3 + _mp3(LENGTH), True),
            ("audio/mpeg", _mp3(), False),
            ("audio/mpeg", b"not audio", False),
        ],
    )
    def test_told_by_the_type_and_the_start_of_the_file(
        self, media_type, start, streams
    ):
        source = io.BytesIO(start)
        assert fpcalc.streamable(source, media_type) is streams
        assert source.tell() == 0


class TestAStream:
    def test_is_read_no_further_than_fpcalc_listens(self, stand_in):
        source = io.BytesIO(bytes(40 * MB))
        binary = stand_in(f"take({8 * MB}); say(fingerprint='F', duration=0)")

        result = fpcalc.fingerprint_stream(binary, source)

        assert json.loads(result.stdout)["fingerprint"] == "F"
        assert 8 * MB <= source.tell() <= 10 * MB

    def test_arrives_whole_and_ends(self, stand_in):
        audio = bytes(range(256)) * 13_000
        binary = stand_in(
            "import hashlib\n"
            "say(fingerprint=hashlib.md5(audio.readall()).hexdigest())"
        )
        result = fpcalc.fingerprint_stream(binary, io.BytesIO(audio))

        assert json.loads(result.stdout)["fingerprint"] == (
            hashlib.md5(audio).hexdigest()
        )

    def test_works_where_the_pipe_cannot_be_widened(self, stand_in):
        binary = stand_in("say(size=len(audio.readall()))")
        with patch.object(fpcalc.fcntl, "fcntl", side_effect=PermissionError()):
            result = fpcalc.fingerprint_stream(binary, io.BytesIO(bytes(3 * MB)))
        assert json.loads(result.stdout) == {"size": 3 * MB}

    @pytest.mark.parametrize("size", [8, 4 * MB])
    def test_a_stalled_fpcalc_is_stopped(self, stand_in, monkeypatch, size):
        """Whether it stops listening or never answers."""
        monkeypatch.setattr(fpcalc, "_STALLED_S", 0.3)
        started = []
        popen = subprocess.Popen

        def start(*args, **kwargs):
            started.append(popen(*args, **kwargs))
            return started[-1]

        with patch.object(subprocess, "Popen", start):
            with pytest.raises(subprocess.TimeoutExpired):
                fpcalc.fingerprint_stream(
                    stand_in("time.sleep(60)"), io.BytesIO(bytes(size))
                )
        assert started[0].returncode is not None

    def test_a_slow_share_is_waited_for(self, stand_in, monkeypatch):
        """The limit is on fpcalc: a slow network takes a hi-res track past
        any time that would still catch a stalled program."""
        monkeypatch.setattr(fpcalc, "_STALLED_S", 0.5)
        pieces = iter([b"a", b"b", b"c", b""])

        def read(_size):
            fpcalc.select.select([], [], [], 0.3)
            return next(pieces)

        result = fpcalc.fingerprint_stream(
            stand_in("say(size=len(audio.readall()))"), MagicMock(read=read)
        )
        assert json.loads(result.stdout) == {"size": 3}

    @pytest.mark.parametrize("error", [ConnectionResetError, BrokenPipeError])
    def test_a_share_that_drops_is_not_the_end_of_the_track(self, stand_in, error):
        """fpcalc would fingerprint the half that came, and match nothing or
        the wrong recording."""
        source = MagicMock(read=MagicMock(side_effect=[bytes(MB), error()]))
        with pytest.raises(error):
            fpcalc.fingerprint_stream(
                stand_in("audio.readall(); say(fingerprint='HALF', duration=9)"),
                source,
            )

    def test_a_missing_fpcalc_is_not_a_missing_track(self, tmp_path):
        with pytest.raises(fpcalc.FpcalcUnavailable, match="chromaprint"):
            fpcalc.fingerprint_stream(str(tmp_path / "none"), io.BytesIO(b"x"))


class _Share(LocalStorage):
    """Files only this process can read, as on a share it talks to itself."""

    def __init__(self, spill_dir):
        super().__init__(spill_dir=str(spill_dir))
        self.copied = 0

    def local_path(self, path):
        return None

    def materialize(self, path, before_piece=lambda: None):
        self.copied += 1
        return super().materialize(path, before_piece)


class TestATrackOnAShare:
    @pytest.fixture
    def track(self, tmp_path):
        path = tmp_path / "track.flac"
        path.write_bytes(b"fLaC" + bytes(3 * MB))
        return path

    @pytest.fixture
    def share(self, tmp_path):
        return _Share(tmp_path / "spill")

    @pytest.fixture
    def plugin(self, tmp_path, share):
        plugin = AcoustIdPlugin(
            LocalFilesConfig(
                music_folders=[str(tmp_path)],
                db_path=str(tmp_path / "localfiles.db"),
                artwork_path=str(tmp_path / "artwork"),
            ),
            db_manager=MagicMock(),
        )
        plugin.storage = MagicMock(for_path=lambda _path: share)
        return plugin

    @pytest.mark.parametrize("told", [0.0, 120.5])
    def test_is_not_copied_and_is_as_long_as_the_library_says(
        self, plugin, share, track, stand_in, told
    ):
        """A stream tells no length, or for a fragmented MP4 that of the part
        fpcalc listened to. AcoustID matches nothing by a wrong one."""
        plugin.fpcalc = stand_in(f"take(9); say(fingerprint=name, duration={told})")
        assert plugin._generate_fingerprint(str(track), 200) == ("-", 200, True)
        assert share.copied == 0

    @pytest.mark.parametrize("known_length", [200, 0], ids=["streamed", "copied"])
    def test_is_dropped_when_music_starts(
        self, plugin, share, track, stand_in, tmp_path, known_length
    ):
        """Playback may need all that the share can deliver."""
        plugin.fpcalc = stand_in("audio.readall(); say(fingerprint='F', duration=9)")
        reads = []

        def opened(path):
            source = open(path, "rb")
            return MagicMock(
                wraps=source,
                read=lambda size=-1: reads.append(size) or source.read(size),
                __enter__=lambda self: self,
                __exit__=lambda *_: source.close(),
            )

        plugin._is_playing = lambda: len(reads) >= 2
        with patch.object(share, "open", opened):
            with pytest.raises(_MusicPlays):
                plugin._generate_fingerprint(str(track), known_length)

        assert len(reads) == 2
        assert not any((tmp_path / "spill").glob("*"))

    def test_is_copied_when_the_library_does_not_know_its_length(
        self, plugin, share, track, stand_in
    ):
        plugin.fpcalc = stand_in("say(fingerprint=name[-5:], duration=210)")
        assert plugin._generate_fingerprint(str(track), 0) == (".flac", 210, True)
        assert share.copied == 1

    @pytest.mark.parametrize(
        "streamed",
        [
            pytest.param(
                "say(fingerprint='HALF', duration=9); sys.exit(3)", id="error"
            ),
            pytest.param("say(duration=9)", id="no fingerprint"),
            pytest.param("print('nonsense')", id="nonsense"),
        ],
    )
    def test_is_copied_when_the_stream_will_not_do(
        self, plugin, share, track, stand_in, streamed
    ):
        plugin.fpcalc = stand_in(
            f"if name == '-': {streamed}\n"
            "else: say(fingerprint='WHOLE', duration=210)"
        )
        assert plugin._generate_fingerprint(str(track), 200) == ("WHOLE", 210, True)
        assert share.copied == 1

    @pytest.mark.parametrize(
        "name,audio", [("a.m4a", INDEX_LAST), ("a.mpc", b"MPCK"), ("a.MP3", _mp3())]
    )
    def test_is_copied_at_once_when_only_the_file_will_do(
        self, plugin, tmp_path, stand_in, name, audio
    ):
        track = tmp_path / name
        track.write_bytes(audio)
        plugin.fpcalc = stand_in(
            "say(fingerprint='STREAMED' if name == '-' else 'WHOLE', duration=210)"
        )
        assert plugin._generate_fingerprint(str(track), 200) == ("WHOLE", 210, True)

    def test_is_not_copied_for_an_fpcalc_that_is_missing(
        self, plugin, share, track, tmp_path, caplog
    ):
        plugin.fpcalc = str(tmp_path / "none")
        assert plugin._generate_fingerprint(str(track), 200) == (None, None, False)
        assert share.copied == 0
        assert "chromaprint" in caplog.text

    def test_is_not_read_again_after_the_share_dropped(
        self, plugin, share, track, stand_in, caplog
    ):
        plugin.fpcalc = stand_in("audio.readall(); say(fingerprint='F', duration=9)")
        gone = OSError("the share went away")
        with patch.object(LocalStorage, "open") as opened:
            opened.return_value.__enter__.return_value.read.side_effect = [
                b"fLaC....",
                gone,
            ]
            assert plugin._generate_fingerprint(str(track), 200) == (None, None, False)
        assert share.copied == 0
        assert "the share went away" in caplog.text


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="needs fpcalc")
def test_a_stream_and_a_file_have_the_same_fingerprint(tmp_path):
    rate = 11025
    path = tmp_path / "tone.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(
            array(
                "h",
                (
                    int(9000 * sin(n * (0.1 + 0.05 * (n // rate % 7))))
                    for n in range(rate * 150)
                ),
            ).tobytes()
        )
    whole = json.loads(fpcalc.fingerprint_file("fpcalc", str(path)).stdout)
    with open(path, "rb") as source:
        streamed = json.loads(fpcalc.fingerprint_stream("fpcalc", source).stdout)
    assert len(whole["fingerprint"]) > 100
    assert streamed["fingerprint"] == whole["fingerprint"]
