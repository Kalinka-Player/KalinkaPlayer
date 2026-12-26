"""Matching against a local copy of MusicBrainz."""

import logging
import sqlite3
from unittest.mock import MagicMock, Mock

import musicbrainzngs
import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.enricher.enricher_plugin import (
    EntityEnrichmentError,
    EntityOutageError,
)
from kalinka_plugin_localfiles.enricher.match_utils import (
    flatten_mb_tracklist,
    parse_mb_track_count,
    release_total_length_seconds,
)
from kalinka_plugin_localfiles.enricher.mb_catalogue import (
    LocalCatalogue,
    MusicBrainzCatalogue,
)
from kalinka_plugin_localfiles.enricher.mb_mirror import (
    MusicBrainzMirror,
    holds_copy,
    open_mirror,
)
from kalinka_plugin_localfiles.enricher.musicbrainz_plugin import MusicBrainzPlugin
from kalinka_plugin_localfiles.enricher.service_backoff import ServiceBackoff
from mb_copy import CopyBuilder, mbid
from mb_stub import async_returning, make_mb_plugin


@pytest.fixture
def copy(tmp_path):
    return CopyBuilder(tmp_path / "musicbrainz.db")


def _mirror(copy):
    copy.close()
    return MusicBrainzMirror(copy.path)


def _album(number, first_recording, titles, **release):
    return {
        "number": number,
        "tracks": [
            (1, i + 1, first_recording + i, title, 200 + i)
            for i, title in enumerate(titles)
        ],
        **release,
    }


def _ids(items):
    return [item["id"] for item in items]


class TestReleaseRecords:
    def test_a_release_reads_back_as_the_web_service_gives_it(self, copy):
        band = copy.artist(1, "Band")
        guest = copy.artist(2, "Guest")
        copy.group(
            10,
            "Album",
            band,
            [
                {
                    "number": 11,
                    "date": (1999, 5),
                    "front": True,
                    "tracks": [
                        (1, 0, 100, "Hidden", 30),
                        (1, 1, 101, "One", 200),
                        (1, 2, 102, "Two", 210, guest),
                        (2, 1, 103, "Three", 220),
                    ],
                },
                # Shares recordings, in another order and at another length.
                {
                    "number": 12,
                    "title": "Album (Deluxe)",
                    "date": (1998, 1, 2),
                    "tracks": [(1, 1, 103, "Three", 215), (1, 2, 101, "One", 200)],
                },
            ],
            genres=(300, 200),
        )
        mirror = _mirror(copy)

        first, second = mirror.release(mbid(11)), mirror.release(mbid(12))

        assert (first["title"], second["title"]) == ("Album", "Album (Deluxe)")
        assert first["date"] == "1999-05"
        assert second["date"] == "1998-01-02"
        assert first["release-group"] == {
            "id": mbid(10),
            "title": "Album",
            "first-release-date": "1998-01-02",
        }
        assert first["cover-art-archive"] == {"front": "true"}
        assert second["cover-art-archive"] == {"front": "false"}
        assert [t["name"] for t in second["tag-list"]] == ["jazz", "rock"]
        assert first["text-representation"] == {"language": "eng"}
        assert [
            (t["medium"], t["track"], t["title"], t["length_s"], t["recording_id"])
            for t in flatten_mb_tracklist(first)
        ] == [
            (1, 1, "One", 200, mbid(101)),
            (1, 2, "Two", 210, mbid(102)),
            (2, 1, "Three", 220, mbid(103)),
        ]
        assert release_total_length_seconds(second) == 415

    @pytest.mark.parametrize("unknown", [mbid(99), "not an id", ""])
    def test_an_id_it_lacks_is_none(self, copy, unknown):
        mirror = _mirror(copy)
        assert mirror.release(unknown) is None
        assert mirror.artist(unknown) is None


class TestReleaseSearch:
    def test_the_exact_title_outranks_a_longer_one(self, copy):
        queen = copy.artist(1, "Queen")
        copy.group(10, "Greatest Hits II", queen, [_album(11, 100, ["A"])])
        copy.group(20, "Greatest Hits", queen, [_album(21, 200, ["B", "C"])])

        found = _mirror(copy).search_releases("greatest hits", "Queen")

        assert _ids(found) == [mbid(21), mbid(11)]
        assert found[0]["ext:score"] == "100"
        assert int(found[1]["ext:score"]) < 90
        assert parse_mb_track_count(found[0]) == 2

    @pytest.mark.parametrize("asked", ["Ballads and Blues", "BALLADS & BLUES"])
    @pytest.mark.parametrize("held", ["Ballads & Blues", "Ballads and Blues"])
    def test_and_is_the_same_word_however_written(self, copy, asked, held):
        singer = copy.artist(1, "Singer")
        copy.group(10, held, singer, [_album(11, 100, ["A"])])
        [found] = _mirror(copy).search_releases(asked, "Singer")
        assert found["ext:score"] == "100"

    def test_another_artists_album_of_that_title_is_not_found(self, copy):
        copy.group(10, "Live", copy.artist(1, "One"), [_album(11, 100, ["A"])])
        mirror = _mirror(copy)
        assert mirror.search_releases("Live", "Two") == []
        assert mirror.search_releases("Alive", "One") == []
        assert mirror.search_releases("", "One") == []
        assert mirror.search_releases("Live", "???") == []

    def test_either_artist_of_a_joint_credit_finds_it(self, copy):
        joint = copy.credit(
            5, "A & B", copy.artist(1, "Freddie"), copy.artist(2, "Montserrat")
        )
        copy.group(10, "Barcelona", joint, [_album(11, 100, ["A"])])
        [found] = _mirror(copy).search_releases("Barcelona", "Montserrat")
        assert found["ext:score"] == "100"

    def test_the_exact_title_is_found_behind_many_longer_ones(self, copy):
        band = copy.artist(1, "Band")
        for i in range(150):
            copy.group(1000 + i, f"Love {i}", band, [_album(2000 + i, 5000 + i, ["A"])])
        copy.group(10, "Love", band, [_album(11, 100, ["A"])])
        assert _mirror(copy).search_releases("Love", "Band")[0]["id"] == mbid(11)

    def test_pressings_of_one_album_do_not_crowd_out_another(self, copy):
        weezer = copy.artist(1, "Weezer")
        copy.group(
            10,
            "Weezer",
            weezer,
            [
                _album(11, 100, ["A"], status=2),
                _album(12, 100, ["A"], front=True, date=(2004,)),
                _album(13, 100, ["A"], front=True, date=(1994,)),
            ],
        )
        copy.group(20, "Weezer", weezer, [_album(21, 200, ["B"])])

        found = _ids(_mirror(copy).search_releases("Weezer", "Weezer"))

        assert set(found[:2]) == {mbid(13), mbid(21)}
        assert found[2:] == [mbid(12), mbid(11)]


class TestArtistSearch:
    def test_the_larger_catalogue_settles_a_shared_name(self, copy):
        copy.artist(1, "Nirvana", rank=2)
        copy.artist(2, "Nirvana", rank=7)
        assert _ids(_mirror(copy).search_artists("nirvana")) == [mbid(2), mbid(1)]

    def test_an_exact_name_comes_before_a_bigger_artists_alias(self, copy):
        copy.artist(1, "Little Steven", aliases=["SMS"], rank=9)
        copy.artist(2, "SMS", rank=1)
        assert _ids(_mirror(copy).search_artists("SMS")) == [mbid(2), mbid(1)]

    def test_each_alias_is_offered_to_the_matcher_whole(self, copy):
        copy.artist(1, "Кино", aliases=["Gruppa Kino", "Kino"])
        [found] = _mirror(copy).search_artists("Kino")
        assert [a["alias"] for a in found["alias-list"]] == ["Gruppa Kino", "Kino"]
        assert (found["country"], found["area"]["name"]) == ("GB", "United Kingdom")

    def test_a_repeated_word_must_be_repeated(self, copy):
        copy.artist(1, "The Beatles", rank=9)
        copy.artist(2, "The The")
        assert _ids(_mirror(copy).search_artists("The The")) == [mbid(2)]

    @pytest.mark.parametrize(
        "asked, held",
        [
            ("Bjork", "Björk"),
            ("Виктор Цой", "Виктор Цой"),
            ("Виктор Цои\u0306", "Виктор Цой"),
            ("AC/DC", "AC⚡DC"),
        ],
    )
    def test_spellings_that_are_one_name(self, copy, asked, held):
        copy.artist(1, held)
        assert _ids(_mirror(copy).search_artists(asked)) == [mbid(1)]

    def test_a_name_with_no_words_finds_nothing(self, copy):
        copy.artist(1, "!!!")
        assert _mirror(copy).search_artists("!!!") == []


class TestRecordingSearch:
    def test_on_the_artists_own_album(self, copy):
        band = copy.artist(1, "Band")
        copy.group(
            10,
            "Album",
            band,
            [
                _album(11, 100, ["Song", "Song (live)", "Other"]),
                _album(12, 100, ["Song", "Song (live)"]),
            ],
        )
        found = _mirror(copy).search_recordings("Song", "Band", "Album")
        assert _ids(found) == [mbid(100), mbid(101)]
        assert found[0]["length"] == "200000"

    def test_on_a_compilation_only_that_artists_track(self, copy):
        various = copy.artist(1, "Various Artists")
        abba = copy.artist(2, "ABBA")
        copy.group(
            10,
            "Hits",
            various,
            [
                {
                    "number": 11,
                    "tracks": [
                        (1, 1, 100, "Waterloo", 160, abba),
                        (1, 2, 101, "Waterloo", 200, various),
                    ],
                }
            ],
        )
        assert _ids(_mirror(copy).search_recordings("Waterloo", "ABBA", "Hits")) == [
            mbid(100)
        ]


class _Web(MusicBrainzCatalogue):
    """A web service that knows ids only, and may be down."""

    releases_to_compare = 3

    def __init__(self, error=None):
        self.error = error
        self.asked = []

    def _answer(self, kind, value):
        self.asked.append(value)
        if self.error:
            raise self.error
        return {kind: {"id": value, "title": "Web", "name": "Web"}}

    async def get_artist(self, mbid):
        return self._answer("artist", mbid)

    async def get_release(self, mbid):
        return self._answer("release", mbid)

    async def search_artists(self, *names):
        raise AssertionError("a name was asked of the web service")

    search_releases = search_recordings = search_artists


def _local(mirror, web=None, backoff=None, on_failure=None):
    return LocalCatalogue(
        mirror, web or _Web(), backoff or ServiceBackoff(), on_failure or Mock()
    )


class TestLocalCatalogue:
    @pytest.mark.asyncio
    async def test_names_never_leave_the_machine(self, copy):
        catalogue = _local(_mirror(copy), _Web())
        assert await catalogue.search_artists("Nobody") == {"artist-list": []}
        assert await catalogue.search_releases("No", "Body") == {"release-list": []}
        assert await catalogue.search_recordings("No", "Bo", "Dy") == {
            "recording-list": []
        }

    @pytest.mark.asyncio
    async def test_only_an_id_it_lacks_is_asked_of_the_web(self, copy):
        copy.group(10, "Album", copy.artist(1, "Band"), [_album(11, 100, ["A"])])
        web = _Web()
        catalogue = _local(_mirror(copy), web)
        assert (await catalogue.get_release(mbid(11)))["release"]["title"] == "Album"
        assert (await catalogue.get_artist(mbid(1)))["artist"]["name"] == "Band"
        assert web.asked == []
        assert (await catalogue.get_release(mbid(99)))["release"]["title"] == "Web"
        assert (await catalogue.get_artist(mbid(98)))["artist"]["name"] == "Web"

    @pytest.mark.asyncio
    async def test_an_outage_holds_the_row_and_is_not_rediscovered(self, copy):
        web = _Web(musicbrainzngs.NetworkError("down"))
        backoff = ServiceBackoff()
        catalogue = _local(_mirror(copy), web, backoff)
        for _ in range(3):
            with pytest.raises(EntityOutageError):
                await catalogue.get_release(mbid(99))
        assert len(web.asked) == 1
        assert backoff.next_retry_in() is not None

    @pytest.mark.asyncio
    async def test_an_id_nobody_knows_is_a_verdict(self, copy):
        catalogue = _local(_mirror(copy), _Web(musicbrainzngs.ResponseError("404")))
        for _ in range(2):
            with pytest.raises(musicbrainzngs.ResponseError):
                await catalogue.get_release(mbid(99))

    @pytest.mark.asyncio
    async def test_a_copy_that_cannot_be_read_is_given_up_once(self, copy):
        copy.group(10, "Album", copy.artist(1, "Band"), [_album(11, 100, ["A"])])
        copy.damage_records()
        told = Mock()
        catalogue = _local(_mirror(copy), on_failure=told)
        for _ in range(2):
            with pytest.raises(EntityEnrichmentError):
                await catalogue.search_releases("Album", "Band")
        told.assert_called_once()

    @pytest.mark.asyncio
    async def test_one_failed_lookup_does_not_condemn_the_copy(self):
        mirror, told = MagicMock(), Mock()
        mirror.search_artists.side_effect = ValueError("a bug")
        with pytest.raises(EntityEnrichmentError):
            await _local(mirror, on_failure=told).search_artists("Band")
        told.assert_not_called()


class TestOpeningACopy:
    def test_there_may_be_none(self, tmp_path):
        assert open_mirror(tmp_path / "none.db") is None
        assert open_mirror(tmp_path) is None

    def test_it_says_which_copy_it_is(self, copy):
        copy.close()
        assert open_mirror(copy.path).version == "2026-12-16"

    def test_an_unreadable_one_is_passed_over(self, tmp_path, caplog):
        newer = CopyBuilder(tmp_path / "newer.db", format=2)
        newer.close()
        (tmp_path / "garbage.db").write_bytes(b"not a database" * 100)
        (tmp_path / "empty.db").touch()
        with caplog.at_level(logging.WARNING):
            for name in ("newer.db", "garbage.db", "empty.db"):
                assert open_mirror(tmp_path / name) is None
        assert len(caplog.records) == 3

    def test_only_a_copy_is_taken_for_one(self, copy, tmp_path):
        newer = CopyBuilder(tmp_path / "newer.db", format=2)
        newer.close()
        copy.close()
        (tmp_path / "garbage.db").write_bytes(b"not a database" * 100)
        with sqlite3.connect(tmp_path / "other.db") as other:
            other.execute("CREATE TABLE meta(key, value)")
        assert holds_copy(copy.path) and holds_copy(newer.path)
        assert not holds_copy(tmp_path / "garbage.db")
        assert not holds_copy(tmp_path / "other.db")
        assert not holds_copy(tmp_path)

    def test_its_arrival_reopens_unmatched_rows(self, copy):
        plugin = make_mb_plugin()
        on_the_web = plugin.config_signature()
        catalogue = _local(_mirror(copy))
        plugin.use_catalogue(catalogue)
        on_the_copy = plugin.config_signature()
        catalogue.version = "2027-03-20"
        assert "catalogue" not in on_the_web
        assert on_the_web != on_the_copy != plugin.config_signature()


def _plugin(catalogue):
    plugin = MusicBrainzPlugin(LocalFilesConfig(), MagicMock(), catalogue)
    plugin.db_manager.get_album_tracks_for_alignment = async_returning(
        [
            {"id": f"t{i}", "title": title, "duration": 200 + i}
            for i, title in enumerate(["One", "Two", "Three"])
        ]
    )
    plugin.db_manager.save_release_candidates = async_returning(None)
    return plugin


_ALBUM = {
    "id": "al",
    "title": "Album",
    "artist_name": "Band",
    "track_count": 3,
    "duration": 603,
}


class TestThePluginOnALocalCopy:
    @pytest.mark.asyncio
    async def test_the_edition_that_fits_is_found_among_many(self, copy):
        band = copy.artist(1, "Band")
        pressings = [
            _album(20 + i, 200 + 10 * i, ["X", "Y", "Z"], date=(1990 + i,))
            for i in range(9)
        ]
        copy.group(
            10,
            "Album",
            band,
            [
                *pressings,
                _album(11, 100, ["One", "Two", "Three"], date=(2005,)),
            ],
            genres=(300, 200),
        )
        plugin = _plugin(_local(_mirror(copy), _Web()))

        result = await plugin.enrich_album(dict(_ALBUM))

        assert result["mbid"] == mbid(11)
        claims = {c["field"]: c["value"] for c in result["claims"]}
        assert claims == {
            "title": "Album",
            "genre": "jazz",
            "year": 2005,
            "original_year": 1990,
            "language": "eng",
        }

    @pytest.mark.asyncio
    async def test_a_row_waiting_for_the_web_keeps_no_verdict(self, copy):
        web = _Web(musicbrainzngs.NetworkError("down"))
        plugin = _plugin(_local(_mirror(copy), web))
        with pytest.raises(EntityEnrichmentError):
            await plugin.enrich_album({**_ALBUM, "tag_release_id": mbid(99)})
        with pytest.raises(EntityEnrichmentError):
            await plugin.enrich_artist(
                {"id": "ar", "name": "Band", "tag_artist_id": mbid(98)}
            )
