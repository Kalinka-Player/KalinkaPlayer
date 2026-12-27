"""Getting the local copy of MusicBrainz onto the device."""

import json
from collections import namedtuple

import pytest

from kalinka_plugin_localfiles.enricher import mb_download
from kalinka_plugin_localfiles.enricher.mb_copy_state import CopyState, CopyStatus
from kalinka_plugin_localfiles.enricher.mb_download import CopyDownload
from mb_published import PART

Usage = namedtuple("Usage", "total used free")


def _download(published, home, reserve=0):
    return CopyDownload(home / "musicbrainz.db", reserve, published.url)


def _fetch(download):
    """Fetch until the copy is in place or something keeps it."""
    while (status := download.fetch()) is not None:
        if status.state is not CopyState.DOWNLOADING:
            return status
    return None


def _free(monkeypatch, amount):
    monkeypatch.setattr(
        mb_download.shutil, "disk_usage", lambda _path: Usage(0, 0, amount)
    )


class TestDownloading:
    def test_the_copy_arrives_whole_and_alone(self, published, home, copy_bytes):
        published.publish(copy_bytes)
        download = _download(published, home)
        assert download.check() == CopyStatus(
            CopyState.DOWNLOADING, size=len(copy_bytes)
        )
        assert _fetch(download) is None
        assert (home / "musicbrainz.db").read_bytes() == copy_bytes
        assert [f.name for f in home.iterdir()] == ["musicbrainz.db"]

    def test_it_tells_how_far_it_is(
        self, published, home, copy_bytes, monkeypatch, caplog
    ):
        published.publish(copy_bytes)
        size = len(copy_bytes)
        now = [1000.0]
        monkeypatch.setattr(mb_download.time, "monotonic", lambda: now[0])
        download = _download(published, home)
        steps = [download.check()]
        with caplog.at_level("INFO", logger="mb_download"):
            while steps[-1]:
                now[0] += 10
                steps.append(download.fetch())
        *arriving, whole, in_place = steps
        assert [s.received for s in arriving] == list(range(0, size, PART))
        assert [s.left_s for s in arriving[:2]] == [0, round(10 * (size - PART) / PART)]
        assert (whole.received, whole.left_s, in_place) == (size, 0, None)
        logged = [r for r in caplog.records if "%)" in r.getMessage()]
        assert len(logged) == len(arriving)

    def test_only_what_it_fetched_itself_says_how_long_the_rest_takes(
        self, published, home, copy_bytes, monkeypatch
    ):
        published.publish(copy_bytes)
        begun = _download(published, home)
        begun.check()
        begun.fetch()
        now = [1000.0]
        monkeypatch.setattr(mb_download.time, "monotonic", lambda: now[0])
        resumed = _download(published, home)
        status = resumed.check()
        assert (status.received, status.left_s) == (PART, 0)
        now[0] += 10
        left = len(copy_bytes) - 2 * PART
        assert resumed.fetch().left_s == round(10 * left / PART)

    def test_it_goes_on_where_it_stopped(self, published, home, copy_bytes):
        published.publish(copy_bytes)
        third = (published.folder / "p2").read_bytes()
        (published.folder / "p2").unlink()
        stopped = _download(published, home)
        stopped.check()
        assert _fetch(stopped).state is CopyState.UNAVAILABLE
        assert not (home / "musicbrainz.db").exists()

        (published.folder / "p2").write_bytes(third)
        published.asked.clear()
        # As a power cut leaves it, part way through the third part.
        (partial_file,) = home.glob("*.partial")
        with open(partial_file, "ab") as f:
            f.write(b"\0" * 100)
        resumed = _download(published, home)
        resumed.check()
        assert _fetch(resumed) is None
        assert (home / "musicbrainz.db").read_bytes() == copy_bytes
        assert "p1" not in published.asked and "p2" in published.asked

    def test_another_publication_starts_afresh(self, published, home, copy_bytes):
        published.publish(copy_bytes)
        (published.folder / "p1").unlink()
        first = _download(published, home)
        first.check()
        assert _fetch(first).state is CopyState.UNAVAILABLE

        newer = copy_bytes[::-1]
        published.publish(newer, name="q")
        second = _download(published, home)
        second.check()
        assert list(home.glob("*.partial")) == []
        assert _fetch(second) is None
        assert (home / "musicbrainz.db").read_bytes() == newer

    def test_a_damaged_part_is_not_kept(self, published, home, copy_bytes):
        published.publish(copy_bytes)
        whole = (published.folder / "p1").read_bytes()
        (published.folder / "p1").write_bytes(whole[:-1] + b"?")
        download = _download(published, home)
        download.check()
        assert _fetch(download).state is CopyState.UNAVAILABLE
        (partial_file,) = home.iterdir()
        assert partial_file.stat().st_size == PART

    def test_a_part_that_unpacks_to_another_size_is_not_kept(
        self, published, home, copy_bytes
    ):
        published.publish(copy_bytes)
        manifest = json.loads((published.folder / "manifest.json").read_text())
        manifest["parts"][0]["size"] -= 1
        manifest["parts"][1]["size"] += 1
        (published.folder / "manifest.json").write_text(json.dumps(manifest))
        download = _download(published, home)
        download.check()
        assert _fetch(download).state is CopyState.UNAVAILABLE
        assert not (home / "musicbrainz.db").exists()

    def test_a_copy_that_does_not_add_up_is_not_fetched_twice(
        self, published, home, copy_bytes
    ):
        published.publish(copy_bytes, sha256="0" * 64)
        download = _download(published, home)
        download.check()
        assert _fetch(download).state is CopyState.UNAVAILABLE
        assert list(home.iterdir()) == []
        assert download.check().state is CopyState.UNAVAILABLE

    @pytest.mark.parametrize(
        "changes", [{"format": 2}, {"size": 1}, {"sha256": "../x"}, {"parts": None}]
    )
    def test_a_manifest_it_cannot_follow(self, published, home, copy_bytes, changes):
        published.publish(copy_bytes, **changes)
        assert _download(published, home).check().state is CopyState.UNAVAILABLE
        assert list(home.iterdir()) == []

    def test_nothing_published(self, published, home):
        assert _download(published, home).check().state is CopyState.UNAVAILABLE

    def test_a_folder_that_is_gone_is_not_made(self, published, home, copy_bytes):
        published.publish(copy_bytes)
        download = _download(published, home / "unplugged")
        assert download.check().state is CopyState.UNAVAILABLE
        assert not (home / "unplugged").exists()


class TestRoom:
    def test_what_must_stay_free_is_left_alone(
        self, published, home, copy_bytes, monkeypatch
    ):
        published.publish(copy_bytes)
        needed = len(copy_bytes) + PART + 5000
        _free(monkeypatch, needed - 1)
        download = _download(published, home, reserve=5000)
        assert download.check() == CopyStatus(CopyState.NO_ROOM, size=needed)
        _free(monkeypatch, needed)
        assert download.check().state is CopyState.DOWNLOADING

    def test_a_disk_that_fills_up_meanwhile_gets_its_room_back(
        self, published, home, copy_bytes, monkeypatch
    ):
        published.publish(copy_bytes)
        (published.folder / "p1").unlink()
        download = _download(published, home)
        download.check()
        assert _fetch(download).state is CopyState.UNAVAILABLE
        assert list(home.glob("*.partial"))
        _free(monkeypatch, 100)
        assert _fetch(download).state is CopyState.NO_ROOM
        assert list(home.iterdir()) == []
