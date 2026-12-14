"""Fragmented MP4 audio re-indexed as one ordinary file, sample for sample."""

import io
import struct

import pytest
from kalinka_plugin_sdk.media.mp4 import open_mp4_audio
from kalinka_server.mp4_remux import (
    AudioTrack,
    Fragment,
    Truncated,
    UnsupportedMedia,
    progressive_header,
    read_audio_track,
    read_fragment,
)

from tests.dash_store import DashStore, top_level_boxes


def _box(kind: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _remuxed(name: str) -> tuple[bytes, bytes, list[Fragment]]:
    """A fixture's file header, its audio, and the fragments they came from."""
    store = DashStore(name)
    track = read_audio_track(store.files["init-stream0.m4s"])
    fragments = [read_fragment(segment, 0, track) for segment in store.segments()]
    return progressive_header(track, fragments), store.sample_bytes(), fragments


def _table(header: bytes, kind: bytes) -> bytes:
    """A sample table's body, found by name: each occurs once in a header."""
    at = header.index(kind) - 4
    (size,) = struct.unpack_from(">I", header, at)
    return header[at + 8 : at + size]


@pytest.mark.parametrize(
    "name, codec, rate, bits, frames",
    [
        ("16", "flac", 44100, 16, 55125),
        ("24", "flac", 96000, 24, 120000),
        # The samples as stored: the 1.25 s that plays, and the priming before it.
        ("aac", "aac", 44100, None, 55125 + 1024),
    ],
)
def test_the_file_reads_as_the_audio_the_fragments_hold(
    name, codec, rate, bits, frames
):
    header, samples, _ = _remuxed(name)
    audio = open_mp4_audio(io.BytesIO(header + samples))
    assert audio.codec == codec
    assert audio.info.sample_rate == rate
    assert audio.info.bits_per_sample == bits
    assert audio.info.length == pytest.approx(frames / rate)


@pytest.mark.parametrize("name", ["16", "24", "aac"])
def test_the_tables_find_every_sample_where_the_fragments_left_it(name):
    header, samples, fragments = _remuxed(name)
    sizes = struct.unpack_from(
        f">{sum(len(f.sample_sizes) for f in fragments)}I", _table(header, b"stsz"), 12
    )
    assert sum(sizes) == len(samples)
    offsets = struct.unpack_from(f">{len(fragments)}I", _table(header, b"stco"), 8)
    at = len(header)
    for offset, fragment in zip(offsets, fragments):
        assert offset == at
        at += fragment.payload_size
    assert at == len(header) + len(samples)


def test_every_flac_sample_located_through_the_tables_is_a_frame():
    header, samples, fragments = _remuxed("16")
    file = header + samples
    count = sum(len(f.sample_sizes) for f in fragments)
    sizes = struct.unpack_from(f">{count}I", _table(header, b"stsz"), 12)
    at = struct.unpack_from(">I", _table(header, b"stco"), 8)[0]
    for size in sizes:
        assert file[at : at + 2] in (b"\xff\xf8", b"\xff\xf9")
        at += size
    assert at == len(file)


def test_the_media_data_box_spans_exactly_the_samples():
    header, samples, _ = _remuxed("24")
    boxes = [kind for kind, _ in top_level_boxes(header + samples)]
    assert boxes == [b"ftyp", b"moov", b"mdat"]
    size, kind = struct.unpack(">I4s", header[-8:])
    assert (size, kind) == (8 + len(samples), b"mdat")


def test_aac_priming_is_skipped_by_an_edit_as_the_stream_had_it():
    store = DashStore("aac")
    track = read_audio_track(store.files["init-stream0.m4s"])
    assert track.media_start == 1024
    header, _, _ = _remuxed("aac")
    entries, played, start, rate = struct.unpack_from(
        ">IIiI", _table(header, b"elst"), 4
    )
    assert (entries, start, rate) == (1, 1024, 0x10000)
    assert played == 55125


def test_lossless_audio_carries_no_edit():
    header, _, _ = _remuxed("16")
    assert b"elst" not in header


def test_a_fragment_cut_before_its_tables_end_says_how_much_it_needs():
    store = DashStore("16")
    track = read_audio_track(store.files["init-stream0.m4s"])
    segment = store.segments()[0]
    whole = read_fragment(segment, 0, track)
    given = 64
    for _ in range(2):
        with pytest.raises(Truncated) as short:
            read_fragment(segment[:given], 0, track)
        assert given < short.value.needed <= whole.payload_offset + 16
        given = short.value.needed
    assert read_fragment(segment[:given], 0, track) == whole


def test_a_fragment_is_placed_by_where_its_bytes_began():
    store = DashStore("16")
    track = read_audio_track(store.files["init-stream0.m4s"])
    segment = store.segments()[0]
    at_zero = read_fragment(segment, 0, track)
    moved = read_fragment(segment, 1000, track)
    assert moved.payload_offset == at_zero.payload_offset + 1000
    assert moved.end == at_zero.end + 1000


TRACK = AudioTrack(track_id=1, timescale=1000, sample_description=_box(b"stsd"))


def _moof(*runs: bytes, tfhd_flags: int = 0x020000, track_id: int = 1) -> bytes:
    tfhd = _box(b"tfhd", struct.pack(">II", tfhd_flags, track_id))
    return _box(b"moof", _box(b"traf", tfhd, *runs))


def _trun(sizes: list[int], data_offset: int | None, duration: int = 10) -> bytes:
    flags = 0x000300 | (0x000001 if data_offset is not None else 0)
    offset = struct.pack(">i", data_offset) if data_offset is not None else b""
    return _box(
        b"trun",
        struct.pack(">II", flags, len(sizes)),
        offset,
        *(struct.pack(">II", duration, size) for size in sizes),
    )


def test_two_runs_of_one_fragment_follow_one_another():
    moof_size = len(_moof(_trun([3, 4], 0), _trun([5], None)))
    moof = _moof(_trun([3, 4], moof_size + 8), _trun([5], None))
    fragment = read_fragment(moof + _box(b"mdat", bytes(12)), 0, TRACK)
    assert fragment.sample_sizes == (3, 4, 5)
    assert fragment.payload_offset == moof_size + 8
    assert fragment.end == moof_size + 8 + 12


def test_media_data_that_runs_to_the_end_of_the_segment_has_no_end_of_its_own():
    moof_size = len(_moof(_trun([6], 0)))
    moof = _moof(_trun([6], moof_size + 8))
    open_ended = moof + struct.pack(">I4s", 0, b"mdat") + bytes(6)
    assert read_fragment(open_ended, 0, TRACK).end is None


def test_boxes_ahead_of_the_index_are_passed_over():
    moof_size = len(_moof(_trun([6], 0)))
    moof = _moof(_trun([6], moof_size + 8))
    lead = _box(b"styp", b"msdh") + _box(b"sidx", bytes(24))
    fragment = read_fragment(lead + moof + _box(b"mdat", bytes(6)), 0, TRACK)
    assert fragment.payload_offset == len(lead) + moof_size + 8


def test_a_fragment_of_another_track_holds_no_samples_of_this_one():
    moof = _moof(_trun([6], 100), track_id=2)
    fragment = read_fragment(moof + _box(b"mdat", bytes(6)), 0, TRACK)
    assert fragment.sample_sizes == ()
    assert fragment.payload_size == 0


@pytest.mark.parametrize(
    "segment",
    [
        _box(b"mdat", bytes(6)),
        _moof(_trun([6], None)) + _box(b"mdat", bytes(6)),
        _moof(_trun([6], 4)) + _box(b"mdat", bytes(6)),
        _moof(_trun([60], len(_moof(_trun([60], 0))) + 8)) + _box(b"mdat", bytes(6)),
        _moof(_trun([6], 100), tfhd_flags=0x000001) + _box(b"mdat", bytes(6)),
    ],
    ids=[
        "no index",
        "no data offset",
        "samples inside the index",
        "samples past the media data",
        "samples addressed outside the fragment",
    ],
)
def test_a_fragment_not_laid_out_as_dash_audio_is_refused(segment):
    with pytest.raises(UnsupportedMedia):
        read_fragment(segment, 0, TRACK)


def test_an_initialization_segment_without_audio_is_refused():
    with pytest.raises(UnsupportedMedia):
        read_audio_track(_box(b"moov", _box(b"mvhd", bytes(100))))


def test_a_box_that_ends_inside_its_fields_is_refused_as_any_other():
    handler = _box(b"hdlr", bytes(8), b"soun", bytes(12))
    media = _box(b"mdia", handler, _box(b"mdhd", bytes(4)))
    init = _box(b"moov", _box(b"trak", _box(b"tkhd", bytes(84)), media))
    with pytest.raises(UnsupportedMedia):
        read_audio_track(init)


def test_a_run_that_claims_more_samples_than_any_fragment_lists_is_refused():
    endless = _box(b"trun", struct.pack(">IIi", 0x000001, 0xFFFFFFF0, 100))
    with pytest.raises(UnsupportedMedia):
        read_fragment(_moof(endless) + _box(b"mdat", bytes(6)), 0, TRACK)


def test_runs_that_claim_as_much_between_them_are_refused():
    """Each run costs a few bytes when its samples have no fields of their
    own, so many of them must not add up to what one may not claim."""
    first = _box(b"trun", struct.pack(">IIi", 0x000001, 600_000, 100))
    second = _box(b"trun", struct.pack(">II", 0, 600_000))
    with pytest.raises(UnsupportedMedia):
        read_fragment(_moof(first, second) + _box(b"mdat", bytes(6)), 0, TRACK)


def test_the_sample_description_is_carried_as_one_whole_box():
    init = DashStore("16").files["init-stream0.m4s"]
    described = read_audio_track(init).sample_description
    assert struct.unpack(">I4s", described[:8]) == (len(described), b"stsd")
    assert described in init


def test_encrypted_samples_are_refused():
    init = DashStore("16").files["init-stream0.m4s"]
    with pytest.raises(UnsupportedMedia, match="in the clear"):
        read_audio_track(init.replace(b"fLaC", b"enca", 1))


def test_a_fragment_without_samples_takes_up_no_room():
    full = Fragment(
        payload_offset=100, sample_sizes=(4, 4), sample_durations=(10, 10), end=200
    )
    empty = Fragment(payload_offset=300, sample_sizes=(), sample_durations=(), end=310)
    assert progressive_header(TRACK, [full, empty]) == progressive_header(TRACK, [full])


def test_a_file_past_four_gigabytes_addresses_its_chunks_in_64_bits():
    big = Fragment(
        payload_offset=0,
        sample_sizes=(0x7FFFFFFF,) * 3,
        sample_durations=(10,) * 3,
        end=None,
    )
    header = progressive_header(TRACK, [big, big])
    assert b"stco" not in header
    first, second = struct.unpack_from(">QQ", _table(header, b"co64"), 8)
    assert first == len(header)
    assert second == len(header) + 3 * 0x7FFFFFFF
    marker, kind, size = struct.unpack(">I4sQ", header[-16:])
    assert (marker, kind, size) == (1, b"mdat", 16 + 6 * 0x7FFFFFFF)


def test_a_duration_past_32_bits_is_written_wide():
    long = Fragment(
        payload_offset=0,
        sample_sizes=(1,) * 2,
        sample_durations=(0xFFFFFFFF,) * 2,
        end=None,
    )
    header = progressive_header(TRACK, [long])
    mvhd = _table(header, b"mvhd")
    assert mvhd[0] == 1
    assert struct.unpack_from(">Q", mvhd, 24)[0] == 2 * 0xFFFFFFFF
