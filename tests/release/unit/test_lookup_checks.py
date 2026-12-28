"""The checks on what was looked up fail when it is wrong, not only when it is missing."""

from __future__ import annotations

import copy as copies
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from checks import check_3_settings, check_6_enrichment as checks
from musicbrainz import SNAPSHOT_REPO, VERSION, MusicBrainzCopy
from subject import Subject

_PARTS = {"part-1.zst", "part-2.zst"}


def _asked(name: str, method: str = "GET", status: int = 200, repo: str = SNAPSHOT_REPO) -> dict[str, Any]:
    return {"method": method, "status": status, "path": f"/{repo}/releases/download/{VERSION}/{name}"}


def _state() -> dict[str, Any]:
    def table(columns: tuple[str, ...], *rows: tuple) -> dict[str, Any]:
        return {"columns": list(columns), "key": ["id"], "rows": [list(row) for row in rows]}

    return {"databases": {"localfiles.db": {"integrity": ["ok"], "foreign_keys": [], "tables": {
        "artists": table(("id", "name", "mbid"), (1, "One", "artist-1")),
        "albums": table(("id", "title", "artist_id", "year", "genre", "mbid"),
                        (1, "First", 1, 1999, "Jazz", "release-1"), (2, "Second", 1, 2001, None, "release-2")),
        "tracks": table(("id", "title", "album_id", "artist_id", "track_number", "disc_number", "file_path", "mbid"),
                        (1, "Aria", 1, 1, 1, 1, "/a", "recording-1"), (2, "Aria", 2, 1, 1, 1, "/b", "recording-2")),
        "favorites": table(("id",)),
    }}}}


@pytest.fixture
def subject(tmp_path) -> Subject:
    class _Copy(MusicBrainzCopy):
        parts = _PARTS

    known = _Copy(tmp_path, {"One": "artist-1"}, {"First": "release-1", "Second": "release-2"},
                  {("First", "Aria"): "recording-1", ("Second", "Aria"): "recording-2"})
    return SimpleNamespace(host=SimpleNamespace(musicbrainz=known), candidate=SimpleNamespace(acoustid_key=True))


def _looked_up(after: dict[str, Any], *, had_copy: bool = False, downloaded: set[str] = _PARTS) -> checks.LookedUp:
    return checks.LookedUp(_state(), after, had_copy, downloaded, f"**Ready** — the local copy of {VERSION}.", {})


def _put(state: dict[str, Any], table: str, row: int, column: str, value: Any) -> None:
    contents = state["databases"]["localfiles.db"]["tables"][table]
    contents["rows"][row][contents["columns"].index(column)] = value


def test_only_what_was_handed_out_whole_counts_as_downloaded():
    assert checks.parts_in([
        _asked("part-1.zst"), _asked("part-2.zst", method="HEAD"), _asked("part-3.zst", status=404),
        _asked("manifest-v1.json"), _asked("part-4.zst", repo="Kalinka-Player/KalinkaPlayer"),
    ]) == {"part-1.zst"}


@pytest.mark.parametrize("had_copy, downloaded, passes", [
    (False, _PARTS, True), (True, set(), True), (False, set(), False), (False, {"part-1.zst"}, False), (True, _PARTS, False),
])
def test_the_copy_has_to_come_while_the_box_is_checked(subject: Subject, had_copy: bool, downloaded: set[str], passes: bool):
    _expect(passes, lambda: checks.test_the_copy_is_downloaded_and_used(
        subject, _looked_up(_state(), had_copy=had_copy, downloaded=downloaded)))


@pytest.mark.parametrize("table, row, value", [
    ("artists", 0, "release-1"), ("albums", 1, "release-1"), ("tracks", 1, "recording-1"), ("tracks", 1, None)])
def test_another_ones_id_is_no_match(subject: Subject, table: str, row: int, value: str):
    after = _state()
    checks.test_everything_in_the_copy_is_matched(subject, _looked_up(after))
    _put(after, table, row, "mbid", value)
    _expect(False, lambda: checks.test_everything_in_the_copy_is_matched(subject, _looked_up(after)))


@pytest.mark.parametrize("row, genre, passes", [(1, "classical", True), (0, None, False), (0, "classical", False)])
def test_only_a_missing_genre_may_change(row: int, genre: str, passes: bool):
    after = copies.deepcopy(_state())
    _put(after, "albums", row, "genre", genre)
    _expect(passes, lambda: checks.test_nothing_the_owner_had_changes(_looked_up(after)))


@pytest.mark.parametrize("objections", [[], ["Save the AcoustID application key first."]])
def test_an_account_that_cannot_be_connected_is_noticed(subject: Subject, objections: list[str]):
    class _Streamer:
        def get(self, _: str) -> dict[str, Any]:
            return {"enum_options": {f"{check_3_settings._ACOUSTID}.account": [{"label": "Connect to AcoustID"}]}}

        def objections(self, changes: dict[str, Any]) -> list[str]:
            assert changes[f"{check_3_settings._ACOUSTID}.api_key"] == "", "the owner's own key would do instead"
            return objections

    _expect(not objections, lambda: check_3_settings.test_acoustid_can_connect_an_account(subject, _Streamer()))


def _expect(passes: bool, check: Callable[[], None]) -> None:
    if passes:
        check()
    else:
        with pytest.raises(AssertionError):
            check()
