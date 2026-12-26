"""Which MusicBrainz the enricher asks, as its local copy comes and goes."""

import asyncio
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import musicbrainzngs
import pytest

from kalinka_plugin_localfiles import module_setup
from kalinka_plugin_localfiles.config_model import LocalFilesConfig, MusicBrainzSource
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher import enricher as enricher_module
from kalinka_plugin_localfiles.enricher import mb_copy_keeper, mb_download
from kalinka_plugin_localfiles.enricher.enricher import MetadataEnricher
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.enricher.enricher_plugin import (
    EntityEnrichmentError,
    EntityOutageError,
)
from kalinka_plugin_localfiles.enricher.mb_catalogue import WEB_SERVICE, WebCatalogue
from kalinka_plugin_localfiles.enricher.mb_copy_keeper import LocalCopyKeeper
from kalinka_plugin_localfiles.enricher.mb_copy_state import (
    CopyState,
    CopyStatus,
    status_on_record,
)
from kalinka_plugin_localfiles.enricher.musicbrainz_plugin import MusicBrainzPlugin
from kalinka_plugin_localfiles.enricher.service_backoff import ServiceBackoff
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from mb_copy import CopyBuilder
from mb_published import PART

Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def library(tmp_path, home):
    config = LocalFilesConfig(
        db_path=str(tmp_path / "localfiles.db"), artwork_path=str(tmp_path / "art")
    )
    config.enricher.plugins.musicbrainz_database.local_copy = str(
        home / "musicbrainz.db"
    )
    asyncio.run(init_db(config.db_path))
    return config


@pytest.fixture
def copy_path(home, copy_bytes):
    path = home / "musicbrainz.db"
    path.write_bytes(copy_bytes)
    return path


def _recorded(config):
    return LocalFilesInputModuleDb(config).musicbrainz_copy()


class _Kept:
    """A keeper at work, and what it told the enricher."""

    def __init__(self, config, monkeypatch, url=None):
        if url:
            monkeypatch.setattr(mb_copy_keeper, "MANIFEST_URL", url)
        db = AsyncEnricherDb(config)
        self.config = config
        self.plugin = MusicBrainzPlugin(config, db)
        self.backoff = ServiceBackoff()
        self.changed = Mock()
        self.states = []
        self.statuses = []
        record = db.set_musicbrainz_copy

        async def recorded(status):
            await record(status)
            self.statuses.append(status)
            self.states.append(status and status.state)

        db.set_musicbrainz_copy = recorded
        self.keeper = LocalCopyKeeper(
            config.enricher.plugins.musicbrainz_database,
            self.plugin,
            db,
            self.backoff,
            self.changed,
        )

    async def __aenter__(self):
        await self.keeper.start()
        self._running = asyncio.create_task(self.keeper.run())
        return self

    async def __aexit__(self, *_error):
        self._running.cancel()

    async def until(self, state):
        async def reached():
            while state not in self.states:
                await asyncio.sleep(0.005)

        await asyncio.wait_for(reached(), 10)

    @property
    def version(self):
        return self.plugin.config_signature().get("version")


def _newer(tmp_path, version):
    builder = CopyBuilder(tmp_path / "newer.db", version=version)
    builder.close()
    return builder.path.read_bytes()


class TestACopyThatIsThere:
    @pytest.mark.asyncio
    async def test_it_is_used_before_anything_is_asked(self, library, copy_path):
        enricher = MetadataEnricher(library, AsyncEnricherDb(library))
        on_the_web = enricher.compute_fingerprint()
        enricher._backoff.record_failure("MusicBrainzPlugin")
        await enricher.musicbrainz_copy.start()
        assert enricher.compute_fingerprint() != on_the_web
        assert not enricher._backoff.is_cooling("MusicBrainzPlugin")
        assert _recorded(library) == CopyStatus(CopyState.IN_USE, version="2026-12-16")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("off", ["source", "enabled"])
    async def test_without_a_use_for_it_only_a_download_begun_is_removed(
        self, library, copy_path, home, off
    ):
        db = AsyncEnricherDb(library)
        await db.set_musicbrainz_copy(CopyStatus(CopyState.DOWNLOADING))
        for leftover in ("0123456789ab.partial", "packed"):
            (home / f"musicbrainz.db.{leftover}").touch()
        (home / "notes.partial").touch()
        plugins = library.enricher.plugins
        if off == "source":
            plugins.musicbrainz_database.source = MusicBrainzSource.WEB
        else:
            plugins.musicbrainz.enabled = False
        enricher = MetadataEnricher(library, db)
        before = enricher.compute_fingerprint()
        await enricher.musicbrainz_copy.start()
        await asyncio.wait_for(enricher.musicbrainz_copy.run(), 10)
        assert enricher.compute_fingerprint() == before
        assert _recorded(library) is None
        assert {f.name for f in home.iterdir()} == {"musicbrainz.db", "notes.partial"}

    @pytest.mark.asyncio
    async def test_a_damaged_one_makes_way_for_the_web(
        self, library, home, monkeypatch, published
    ):
        builder = CopyBuilder(home / "musicbrainz.db")
        band = builder.artist(1, "Band")
        track = (0, 1, 100, "A", 60)
        builder.group(10, "Album", band, [{"number": 11, "tracks": [track]}])
        builder.damage_records()
        builder.close()
        async with _Kept(library, monkeypatch, published.url) as kept:
            with pytest.raises(EntityEnrichmentError):
                await kept.plugin._catalogue.search_releases("Album", "Band")
            await kept.until(CopyState.UNAVAILABLE)
            assert isinstance(kept.plugin._catalogue, WebCatalogue)
            kept.changed.assert_called_once()
            assert not builder.path.exists()
            assert _recorded(library).state is CopyState.UNAVAILABLE

    @pytest.mark.asyncio
    async def test_a_lost_one_is_downloaded_again_in_time(
        self, library, copy_path, copy_bytes, monkeypatch, published
    ):
        published.publish(copy_bytes)
        monkeypatch.setattr(mb_copy_keeper, "_DAY_S", 0.01)
        async with _Kept(library, monkeypatch, published.url) as kept:
            kept.states.clear()
            copy_path.unlink()
            kept.keeper._lose(OSError("unplugged"))
            await kept.until(CopyState.IN_USE)
            assert copy_path.read_bytes() == copy_bytes

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "published_on, used", [("2027-03-15", "2026-12-16"), ("2027-03-16", None)]
    )
    async def test_it_is_replaced_once_much_older_than_the_published_one(
        self, library, copy_path, tmp_path, monkeypatch, published, published_on, used
    ):
        published.publish(_newer(tmp_path, published_on), version=published_on)
        monkeypatch.setattr(mb_copy_keeper, "_DAY_S", 0.01)
        async with _Kept(library, monkeypatch, published.url) as kept:
            for _ in range(500):
                if published.asked.count("manifest.json") >= 3:
                    break
                await asyncio.sleep(0.01)
            assert kept.version == (used or published_on)
            assert kept.changed.called == (used is None)
            assert set(kept.states) == {CopyState.IN_USE}


class TestGettingACopy:
    @pytest.mark.asyncio
    async def test_its_arrival_reopens_what_the_web_had_no_answer_for(
        self, library, copy_bytes, monkeypatch, published
    ):
        published.publish(copy_bytes)
        monkeypatch.setattr(mb_copy_keeper, "MANIFEST_URL", published.url)
        db = AsyncEnricherDb(library)
        passes = []

        async def run_enrichment(enricher):
            passes.append(enricher.compute_fingerprint())
            enricher_module._enricher_queue.put_nowait("stop")

        reset = AsyncMock(return_value=None)
        monkeypatch.setattr(db, "reset_failed_for_fingerprint", reset)
        monkeypatch.setattr(MetadataEnricher, "run_enrichment", run_enrichment)
        monkeypatch.setattr(enricher_module, "_enricher_queue", asyncio.Queue())
        monkeypatch.setattr(enricher_module, "_shutdown_event", asyncio.Event())
        monkeypatch.setattr(
            mb_copy_keeper, "_RESERVE", dict.fromkeys(MusicBrainzSource, 0)
        )
        await asyncio.wait_for(enricher_module._enricher_worker(library, db), 10)

        on_the_web, on_the_copy = [call.args[0] for call in reset.await_args_list]
        assert on_the_web != on_the_copy
        assert passes == [on_the_copy]
        assert _recorded(library).state is CopyState.IN_USE

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source, state",
        [
            (MusicBrainzSource.AUTOMATIC, CopyState.NO_ROOM),
            (MusicBrainzSource.LOCAL, CopyState.IN_USE),
        ],
    )
    async def test_only_the_automatic_choice_keeps_room_for_the_library(
        self, library, copy_bytes, monkeypatch, published, source, state
    ):
        published.publish(copy_bytes)
        monkeypatch.setattr(
            mb_download.shutil, "disk_usage", lambda _path: Usage(0, 0, 10**9)
        )
        library.enricher.plugins.musicbrainz_database.source = source
        async with _Kept(library, monkeypatch, published.url) as kept:
            await kept.until(state)

    @pytest.mark.asyncio
    async def test_what_is_not_a_copy_is_never_replaced(
        self, library, home, copy_bytes, monkeypatch, published
    ):
        published.publish(copy_bytes)
        library.enricher.plugins.musicbrainz_database.source = MusicBrainzSource.LOCAL
        for taken in (home, home / "other.db"):
            if taken != home:
                taken.write_bytes(b"precious")
            library.enricher.plugins.musicbrainz_database.local_copy = str(taken)
            async with _Kept(library, monkeypatch, published.url) as kept:
                await kept.until(CopyState.WRONG_PATH)
        assert (home / "other.db").read_bytes() == b"precious"
        assert published.asked == []

    @pytest.mark.asyncio
    async def test_a_path_that_cannot_be_looked_at_stops_nothing(
        self, library, monkeypatch
    ):
        def refuse(*_args):
            raise PermissionError("not yours")

        monkeypatch.setattr(mb_copy_keeper, "open_mirror", refuse)
        async with _Kept(library, monkeypatch) as kept:
            await kept.until(CopyState.UNAVAILABLE)

    @pytest.mark.asyncio
    async def test_the_settings_follow_the_download(
        self, library, copy_bytes, monkeypatch, published
    ):
        published.publish(copy_bytes)
        library.enricher.plugins.musicbrainz_database.source = MusicBrainzSource.LOCAL
        async with _Kept(library, monkeypatch, published.url) as kept:
            await kept.until(CopyState.IN_USE)
        size = len(copy_bytes)
        assert [s.received for s in kept.statuses if s and s.size] == [
            *range(0, size, PART),
            size,
        ]

    @pytest.mark.asyncio
    async def test_a_web_service_failing_after_its_arrival_is_not_held_against_it(
        self, library, monkeypatch, copy_path
    ):
        async with _Kept(library, monkeypatch) as kept:
            copy = kept.plugin._catalogue

            class Slow(WebCatalogue):
                async def search_artists(self, _name):
                    kept.plugin.use_catalogue(copy)
                    raise musicbrainzngs.NetworkError("503")

            kept.plugin.use_catalogue(Slow())
            found = await kept.plugin.enrich_artist({"id": "a", "name": "Band"})
            assert found["updates"]["mbid"]

    @pytest.mark.asyncio
    async def test_a_download_that_gets_on_is_soon_continued(
        self, library, copy_bytes, monkeypatch, published
    ):
        waits = []

        class Waits(ServiceBackoff):
            def record_failure(self, service):
                waits.append(super().record_failure(service))
                return 0.0

        library.enricher.plugins.musicbrainz_database.source = MusicBrainzSource.LOCAL
        monkeypatch.setattr(mb_copy_keeper, "ServiceBackoff", Waits)
        published.publish(copy_bytes)
        kept_back = {p: p.read_bytes() for p in sorted(published.folder.glob("p[12]"))}
        for part in kept_back:
            part.unlink()
        async with _Kept(library, monkeypatch, published.url) as kept:
            for part, data in kept_back.items():
                stuck = len(waits) + 3
                while len(waits) < stuck:
                    await asyncio.sleep(0.005)
                assert waits[-1] > waits[-2] or waits[-1] == 6 * 3600
                assert _recorded(library).state is not CopyState.IN_USE
                part.write_bytes(data)
            await kept.until(CopyState.IN_USE)
        assert waits.count(600.0) >= 2
        assert CopyState.UNAVAILABLE in kept.states


class TestAnOutageBehindTheCopy:
    @pytest.mark.asyncio
    async def test_the_row_is_asked_about_again_when_the_web_may_be_back(self, library):
        enricher = MetadataEnricher(library, AsyncEnricherDb(library))
        musicbrainz = Mock(runs_after_resolution=False)
        fingerprints = Mock(runs_after_resolution=False)
        fingerprints.waits_for_others = AsyncMock(return_value=True)
        enricher.plugins = [musicbrainz, fingerprints]
        enricher._backoff.record_failure(WEB_SERVICE)
        enrich = AsyncMock(side_effect=EntityOutageError(WEB_SERVICE, "no such id"))
        _, deferred = await enricher._run_plugin_chain(
            "Band", {"id": "artist_1"}, [], lambda p: True, enrich, lambda e: False
        )
        assert deferred
        assert enrich.await_count == 1
        assert not enricher._backoff.is_cooling(type(musicbrainz).__name__)
        assert "artist_1" in enricher._retries.outage
        enricher.deferred_rows = 1
        assert 0 < enricher.next_retry_delay() <= 60


class TestTheStatusLine:
    @staticmethod
    async def _shown(config):
        plugin = module_setup.KalinkaPluginLocalFiles()
        plugin._context = SimpleNamespace(config=config)
        plugin._inputmodule = SimpleNamespace(
            db_manager=LocalFilesInputModuleDb(config)
        )
        return await plugin.resolve_dynamic_field("musicbrainz.status_view")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status, said",
        [
            (None, "musicbrainz.org."),
            (CopyStatus(CopyState.IN_USE, version="2026-12-16"), "2026-12-16"),
            (
                CopyStatus(CopyState.DOWNLOADING, "", 2243035136, 1207959552, 290),
                "1.2 of 2.2 GB (53%), about 5 minutes left. Matching uses",
            ),
            (
                CopyStatus(CopyState.DOWNLOADING, "", 2243035136, 67108864, 7000),
                "0.1 of 2.2 GB (2%), about 2 hours left.",
            ),
            (
                CopyStatus(CopyState.DOWNLOADING, "", 2243035136, 2176000000, 20),
                "2.2 of 2.2 GB (97%), about 1 minute left.",
            ),
            (CopyStatus(CopyState.DOWNLOADING, size=2243035136), "2.2 GB (0%). Match"),
            (CopyStatus(CopyState.DOWNLOADING, "", 9, 9), "**Checking**"),
            (CopyStatus(CopyState.NO_ROOM, size=6298000000), "6.3 GB free and 1.0 GB"),
            (CopyStatus(CopyState.UNAVAILABLE), "cannot be downloaded"),
            (CopyStatus(CopyState.WRONG_PATH), "another kind of file"),
        ],
    )
    async def test_it_says_what_matching_uses(self, library, monkeypatch, status, said):
        monkeypatch.setattr(
            module_setup.shutil, "disk_usage", lambda _path: Usage(0, 0, 10**9)
        )
        await AsyncEnricherDb(library).set_musicbrainz_copy(status)
        assert said in await self._shown(library)

    @pytest.mark.asyncio
    async def test_a_change_to_the_web_shows_at_once(self, library):
        await AsyncEnricherDb(library).set_musicbrainz_copy(
            CopyStatus(CopyState.IN_USE, version="2026-12-16")
        )
        library.enricher.plugins.musicbrainz_database.source = MusicBrainzSource.WEB
        assert await self._shown(library) == "Matching uses musicbrainz.org."

    @pytest.mark.asyncio
    async def test_it_is_off_with_the_enricher(self, library):
        library.enricher.enabled = False
        assert (await self._shown(library)).startswith("**Disabled**")

    @pytest.mark.parametrize("value", [None, "", "[]", '{"state": "novel"}', "{"])
    def test_a_record_it_does_not_know_is_no_status(self, value):
        assert status_on_record(value) is None
