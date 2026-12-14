"""A DASH presentation read as the one MP4 file it amounts to."""

import asyncio

import pytest
from kalinka_server import dash_remux
from kalinka_server.dash_manifest import UnsupportedManifest
from kalinka_server.dash_remux import RemuxedDash, UpstreamUnavailable
from kalinka_server.mp4_remux import (
    UnsupportedMedia,
    progressive_header,
    read_audio_track,
    read_fragment,
)

from tests.dash_store import DashStore


def _whole_file(store: DashStore) -> bytes:
    track = read_audio_track(store.files["init-stream0.m4s"])
    fragments = [read_fragment(segment, 0, track) for segment in store.segments()]
    return progressive_header(track, fragments) + store.sample_bytes()


async def _read(file: RemuxedDash, start: int, end: int) -> bytes:
    return b"".join([chunk async for chunk in file.read(start, end)])


@pytest.fixture
def store():
    return DashStore("16")


@pytest.fixture
async def file(store):
    async with store.client() as http:
        remuxed = RemuxedDash(store.load_manifest, http)
        await remuxed.prepare()
        yield remuxed


async def test_the_whole_file_is_the_header_and_every_segments_audio(store, file):
    expected = _whole_file(store)
    assert file.size == len(expected)
    assert await _read(file, 0, file.size - 1) == expected


@pytest.mark.parametrize("name", ["24", "aac"])
async def test_every_fixture_reads_whole(name):
    store = DashStore(name)
    async with store.client() as http:
        remuxed = RemuxedDash(store.load_manifest, http)
        await remuxed.prepare()
        assert await _read(remuxed, 0, remuxed.size - 1) == _whole_file(store)


async def test_any_range_reads_as_that_slice_of_the_file(store, file):
    expected = _whole_file(store)
    header = len(expected) - len(store.sample_bytes())
    first_segment_end = header + 17316 - 1
    for start, end in [
        (0, 0),
        (0, header - 1),
        (header - 5, header + 5),
        (header, header),
        (first_segment_end - 3, first_segment_end + 40000),
        (file.size - 1, file.size - 1),
        (30000, file.size - 1),
    ]:
        assert await _read(file, start, end) == expected[start : end + 1], (start, end)


async def test_indexing_reads_only_the_head_of_each_segment(store, file):
    media = [(name, range_) for name, range_ in store.requests if "chunk" in name]
    assert len(media) == 4
    assert all(range_ == "bytes=0-8191" for _, range_ in media)


async def test_a_seek_fetches_only_the_segments_it_lands_in(store, file):
    store.requests.clear()
    await _read(file, file.size - 100, file.size - 1)
    assert [name for name, _ in store.requests] == ["chunk-stream0-00004.m4s"]


async def test_indexing_is_shared_by_everyone_who_waits_for_it(store):
    async with store.client() as http:
        remuxed = RemuxedDash(store.load_manifest, http)
        await asyncio.gather(remuxed.prepare(), remuxed.prepare(), remuxed.prepare())
    assert store.manifests == 1


async def test_links_that_ran_out_are_replaced_through_a_fresh_manifest(store, file):
    expected = _whole_file(store)
    store.token = "t2"
    assert await _read(file, 0, file.size - 1) == expected
    assert store.manifests == 2


async def test_links_that_ran_out_together_are_replaced_once(store, file):
    store.token = "t2"
    await asyncio.gather(
        _read(file, file.size - 100, file.size - 1),
        _read(file, file.size - 200, file.size - 150),
    )
    assert store.manifests == 2


async def test_a_broken_transfer_does_not_use_up_the_fresh_links(store, file):
    """A pause long enough to outlive the connection outlives the links too:
    the request made again is refused, and must still be let try fresh ones."""
    expected = _whole_file(store)
    store.token = "t2"
    store.fail_next = [500]
    assert await _read(file, file.size - 100, file.size - 1) == expected[-100:]
    assert store.manifests == 2


async def test_fresh_links_to_other_audio_are_not_read_as_this_file(store, file):
    store.token = "t2"
    store.files["manifest.mpd"] = store.files["manifest.mpd"].replace(
        b'codecs="flac"', b'codecs="mp4a.40.2"'
    )
    with pytest.raises(UpstreamUnavailable, match="changed under its links"):
        await _read(file, file.size - 100, file.size - 1)


async def test_a_segment_of_another_length_is_not_the_one_indexed(store, file):
    store.files["chunk-stream0-00004.m4s"] += b"more"
    with pytest.raises(UpstreamUnavailable, match="not the one indexed"):
        await _read(file, file.size - 100, file.size - 1)


async def test_a_passing_failure_while_indexing_is_tried_once_more(store):
    store.fail_next = [500]
    async with store.client() as http:
        remuxed = RemuxedDash(store.load_manifest, http)
        await remuxed.prepare()
        assert remuxed.size == len(_whole_file(store))


async def test_one_segment_failing_stops_the_reads_of_the_rest(store):
    store.files["chunk-stream0-00001.m4s"] = bytes(20000)
    later = [f"chunk-stream0-0000{n}.m4s" for n in (2, 3, 4)]
    store.delays = dict.fromkeys(later, 0.2)
    async with store.client() as http:
        with pytest.raises(UnsupportedMedia):
            await RemuxedDash(store.load_manifest, http).prepare()
        await asyncio.sleep(0.3)
    assert not set(store.served) & set(later)


async def test_a_presentation_of_more_samples_than_a_header_lists_is_refused(
    store, monkeypatch
):
    monkeypatch.setattr(dash_remux, "_MAX_SAMPLES", 10)
    async with store.client() as http:
        with pytest.raises(UnsupportedMedia, match="too long"):
            await RemuxedDash(store.load_manifest, http).prepare()


async def test_a_store_that_answers_short_is_not_asked_without_end(store):
    store.max_body = 64
    async with store.client() as http:
        with pytest.raises(UpstreamUnavailable, match="less than was asked"):
            await asyncio.wait_for(RemuxedDash(store.load_manifest, http).prepare(), 5)
    assert len(store.requests) < 10


async def test_a_segment_of_fragments_without_end_is_refused(store, monkeypatch):
    monkeypatch.setattr(dash_remux, "_MAX_SEGMENT_FRAGMENTS", 3)
    store.files["chunk-stream0-00001.m4s"] *= 5
    async with store.client() as http:
        with pytest.raises(UnsupportedMedia, match="too many fragments"):
            await RemuxedDash(store.load_manifest, http).prepare()


async def test_samples_are_counted_before_a_segment_is_read_to_its_end(
    store, monkeypatch
):
    """One segment alone may claim more than a whole presentation holds."""
    monkeypatch.setattr(dash_remux, "_MAX_SAMPLES", 10)
    store.files["chunk-stream0-00001.m4s"] *= 50
    async with store.client() as http:
        with pytest.raises(UnsupportedMedia, match="too long"):
            await RemuxedDash(store.load_manifest, http).prepare()
    reads = [name for name, _ in store.requests if name.endswith("00001.m4s")]
    assert len(reads) < 10


async def test_a_loaders_own_failure_is_known_by_its_type_alone(store):
    async def load():
        raise RuntimeError("https://store.test/t1/manifest.mpd?key=secret")

    async with store.client() as http:
        with pytest.raises(UpstreamUnavailable) as failure:
            await RemuxedDash(load, http).prepare()
    assert str(failure.value) == "RuntimeError"
    assert failure.value.__cause__ is None


async def test_a_store_that_keeps_refusing_ends_the_transfer(store, file):
    store.failing = 500
    with pytest.raises(UpstreamUnavailable):
        await _read(file, file.size - 100, file.size - 1)


async def test_a_failed_index_is_tried_again_on_the_next_request(store):
    async with store.client() as http:
        remuxed = RemuxedDash(store.load_manifest, http)
        store.failing = 503
        with pytest.raises(UpstreamUnavailable):
            await remuxed.prepare()
        store.failing = None
        await remuxed.prepare()
        assert remuxed.size == len(_whole_file(store))


async def test_a_store_that_ignores_ranges_can_still_be_indexed(store):
    store.honour_ranges = False
    async with store.client() as http:
        remuxed = RemuxedDash(store.load_manifest, http)
        await remuxed.prepare()
        assert remuxed.size == len(_whole_file(store))
        with pytest.raises(UpstreamUnavailable):
            await _read(remuxed, remuxed.size - 100, remuxed.size - 1)


async def test_a_manifest_outside_the_profile_is_refused(store):
    store.files["manifest.mpd"] = store.files["manifest.mpd"].replace(
        b'type="static"', b'type="dynamic"'
    )
    async with store.client() as http:
        with pytest.raises(UnsupportedManifest):
            await RemuxedDash(store.load_manifest, http).prepare()


async def test_segments_that_are_not_fragments_are_refused(store):
    for name in list(store.files):
        if name.startswith("chunk"):
            store.files[name] = bytes(20000)
    async with store.client() as http:
        with pytest.raises(UnsupportedMedia):
            await RemuxedDash(store.load_manifest, http).prepare()


async def test_no_failure_names_a_link(store):
    store.failing = 500
    async with store.client() as http:
        with pytest.raises(UpstreamUnavailable) as failure:
            await RemuxedDash(store.load_manifest, http).prepare()
    assert "store.test" not in str(failure.value)
    assert failure.value.__cause__ is None
