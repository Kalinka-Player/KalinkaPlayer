"""AcoustID's two keys, and the day it starts asking for the second.

An application key says which program is calling, a user key on whose behalf.
From 1 January 2027 a lookup without a user key is refused with error 21, and
refused alike for every track, as it is for a key AcoustID does not accept:
one thing to fix in Settings, not a failure per file.
"""

import asyncio
import time
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite
import pytest
import requests

from kalinka_plugin_localfiles import module_setup
from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher import acoustid_plugin
from kalinka_plugin_localfiles.enricher.acoustid_plugin import (
    AcoustIdPlugin,
    _KeysRefused,
)
from kalinka_plugin_localfiles.enricher.acoustid_keys import AcoustIdRefusal
from kalinka_plugin_localfiles.enricher import enricher as enricher_module
from kalinka_plugin_localfiles.enricher.enricher import MetadataEnricher
from kalinka_plugin_localfiles.enricher.enricher_db import AsyncEnricherDb
from kalinka_plugin_localfiles.resolution.resolver import GUESSED
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_sdk.module_health import ModuleHealthState

APP_KEY = "application-key-do-not-log"
USER_KEY = "user-key-do-not-log"
FPCALC = "/usr/bin/fpcalc"

MATCHES = [{"score": 0.95, "recordings": [{"id": "rec-mbid"}]}]


class _Response:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = {"status": "ok", "results": MATCHES} if body is None else body
        self.text = str(self._body)

    def json(self):
        return self._body


def _refusal(code, message, status_code=400):
    return _Response(
        status_code,
        {"status": "error", "error": {"code": code, "message": message}},
    )


USER_KEY_REQUIRED = _refusal(21, 'missing required parameter "user"')
USER_KEY_REJECTED = _refusal(6, "invalid user API key")

REQUIRED = AcoustIdRefusal.USER_KEY_REQUIRED
REJECTED = AcoustIdRefusal.USER_KEY_REJECTED


class _Service:
    """AcoustID as ``requests.post`` reaches it: one answer for every call."""

    def __init__(self, answer):
        self.answer = answer
        self.requests = []

    def post(self, url, data=None, headers=None, **kwargs):
        self.requests.append({"url": url, "data": data, "headers": headers})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def service(monkeypatch):
    def serve(answer=None):
        served = _Service(answer or _Response())
        monkeypatch.setattr(acoustid_plugin.requests, "post", served.post)
        return served

    return serve


class _Db:
    """What the plugin needs of the library to reach a lookup."""

    def __init__(self, on_record=None):
        self.on_record = on_record
        self.stored = ("AQAA", 200)
        self.refusals = []
        self.owed = []

    async def get_acoustid_refusal(self):
        return self.on_record

    async def get_stored_fingerprint(self):
        return self.stored

    async def set_acoustid_refusal(self, refusal):
        self.refusals.append(refusal)

    async def owe_acoustid_lookup(self, track_id):
        self.owed.append(track_id)

    async def save_fingerprint(self, *args):
        return None

    async def get_fingerprint(self, track_id):
        return None

    async def get_album_track_paths(self, album_id):
        return []

    async def get_resolved_origin(self, *args):
        return None

    async def get_track_artist_origin(self, track_id):
        return None

    async def get_album_by_id(self, album_id):
        return None


def _config(tmp_path, *, app_key=APP_KEY, user_key=None) -> LocalFilesConfig:
    config = LocalFilesConfig(
        music_folders=[str(tmp_path)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    config.enricher.plugins.acoustid.api_key = app_key
    config.enricher.plugins.acoustid.user_key = user_key
    return config


def _plugin(tmp_path, db=None, **keys) -> AcoustIdPlugin:
    with patch.object(acoustid_plugin.shutil, "which", return_value=FPCALC):
        plugin = AcoustIdPlugin(_config(tmp_path, **keys), db or _Db())
    plugin.request_interval = 0
    plugin._generate_fingerprint = Mock(return_value=("AQAA", 200, True))
    return plugin


def _track(n=1):
    return {"id": f"track_{n}", "file_path": f"/music/{n:02d}.flac", "title": ""}


class TestTheKeysAreSentInTheirOwnRoles:
    def test_an_application_key_alone_is_sent_alone(self, tmp_path, service):
        """The configuration every install had before the user key existed."""
        sent = service()

        found = _plugin(tmp_path)._lookup_fingerprint("AQAA", 200)

        (request,) = sent.requests
        assert request["headers"] == {"Acoustid-App-Key": APP_KEY}
        assert not {"client", "user"} & request["data"].keys()
        assert found == MATCHES

    def test_a_user_key_goes_beside_it(self, tmp_path, service):
        sent = service()

        found = _plugin(tmp_path, user_key=USER_KEY)._lookup_fingerprint("AQAA", 200)

        (request,) = sent.requests
        assert request["headers"] == {
            "Acoustid-App-Key": APP_KEY,
            "Acoustid-User-Key": USER_KEY,
        }
        assert not {"client", "user"} & request["data"].keys()
        assert APP_KEY not in request["url"] and USER_KEY not in request["url"]
        assert found == MATCHES

    def test_a_pasted_key_loses_its_line_breaks(self, tmp_path, service):
        """Around it or inside it: no header may carry one."""
        sent = service()

        _plugin(
            tmp_path,
            app_key=f" {APP_KEY}\n",
            user_key=f"{USER_KEY[:4]}\r\n {USER_KEY[4:]}\n",
        )._lookup_fingerprint("AQAA", 200)

        assert sent.requests[0]["headers"] == {
            "Acoustid-App-Key": APP_KEY,
            "Acoustid-User-Key": USER_KEY,
        }

    @pytest.mark.parametrize("quotes", ["\u201c\u201d", '""', "''", "``"])
    def test_nor_does_it_keep_the_quotes_it_was_copied_with(
        self, tmp_path, service, quotes
    ):
        """Typographic ones cannot be written in a header at all, so the
        lookup would fail here, for every track."""
        sent = service()

        _plugin(
            tmp_path, user_key=f"{quotes[0]}{USER_KEY}{quotes[1]}"
        )._lookup_fingerprint("AQAA", 200)

        assert sent.requests[0]["headers"]["Acoustid-User-Key"] == USER_KEY


class TestARefusalIsToldApart:
    @pytest.mark.parametrize("status_code", [400, 401, 200])
    @pytest.mark.parametrize(
        "code, refusal",
        [
            (21, REQUIRED),
            (6, REJECTED),
            (4, AcoustIdRefusal.APPLICATION_KEY_REJECTED),
        ],
    )
    def test_a_refusal_of_the_keys_is_known_by_its_code(
        self, tmp_path, service, status_code, code, refusal
    ):
        """The code is in the body; no HTTP status is documented for it."""
        service(_refusal(code, "refused", status_code))
        plugin = _plugin(tmp_path)

        with pytest.raises(_KeysRefused):
            plugin._lookup_fingerprint("AQAA", 200)

        assert plugin._refusal is refusal

    def test_any_other_refusal_is_no_match(self, tmp_path, service, caplog):
        service(_refusal(3, "invalid fingerprint"))
        plugin = _plugin(tmp_path)

        with caplog.at_level("ERROR"):
            assert plugin._lookup_fingerprint("AQAA", 200) is None

        assert "invalid fingerprint" in caplog.text
        assert plugin.can_enrich_track() is True

    def test_an_answer_quoting_a_key_is_logged_without_it(
        self, tmp_path, service, caplog
    ):
        service(_refusal(20, f'parameter "user" {USER_KEY} is malformed'))

        with caplog.at_level("DEBUG"):
            _plugin(tmp_path, user_key=USER_KEY)._lookup_fingerprint("AQAA", 200)

        assert "is malformed" in caplog.text
        assert USER_KEY not in caplog.text and APP_KEY not in caplog.text

    def test_an_exception_quoting_a_key_is_logged_without_it(
        self, tmp_path, service, caplog
    ):
        service(requests.exceptions.InvalidHeader(f"Invalid header value {USER_KEY!r}"))

        with caplog.at_level("DEBUG"):
            _plugin(tmp_path, user_key=USER_KEY)._lookup_fingerprint("AQAA", 200)

        assert "Invalid header value" in caplog.text
        assert USER_KEY not in caplog.text

    def test_a_key_saved_in_quotes_is_not_logged_from_an_escaped_answer(
        self, tmp_path, service, caplog
    ):
        """Quoted again in JSON, the saved value is not what the answer
        holds; the key as it was sent is."""
        answer = _refusal(20, "malformed")
        answer.text = f'{{"error": {{"message": "user \\"{USER_KEY}\\" is bad"}}}}'
        service(answer)

        with caplog.at_level("DEBUG"):
            _plugin(tmp_path, user_key=f'"{USER_KEY}"')._lookup_fingerprint("AQAA", 200)

        assert "is bad" in caplog.text
        assert USER_KEY not in caplog.text

    def test_an_answer_sent_for_before_the_refusal_withdraws_nothing(
        self, tmp_path, monkeypatch
    ):
        """Two lookups on their way as AcoustID starts to refuse: the one
        served says nothing of how the keys are taken now."""
        plugin = _plugin(tmp_path)

        def served_late(url, **kwargs):
            plugin._refused_at = time.monotonic() + 1
            plugin._refusal = REQUIRED
            return _Response()

        monkeypatch.setattr(acoustid_plugin.requests, "post", served_late)

        assert plugin._lookup_fingerprint("AQAA", 200) == MATCHES
        assert plugin._refusal is REQUIRED
        assert plugin.can_enrich_track() is False


class TestOneRefusalStandsThePluginDown:
    @pytest.mark.asyncio
    async def test_it_is_said_once_however_many_tracks_were_waiting(
        self, tmp_path, service, caplog
    ):
        """Lookups already on their way when the first is refused may be
        refused too; none of them is another error."""
        service(USER_KEY_REQUIRED)
        db = _Db()
        plugin = _plugin(tmp_path, db)

        with caplog.at_level("WARNING"):
            answers = await asyncio.gather(
                *(plugin.enrich_track(_track(n)) for n in range(1, 6))
            )

        assert answers == [None] * 5
        assert plugin.can_enrich_track() is False
        assert db.refusals == [REQUIRED]
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "user key" in caplog.text
        assert APP_KEY not in caplog.text

    @pytest.mark.asyncio
    async def test_a_key_acoustid_does_not_accept_is_one_refusal_too(
        self, tmp_path, service, caplog
    ):
        """Mistyped, or not approved yet: every lookup would fail alike."""
        sent = service(USER_KEY_REJECTED)
        db = _Db()
        plugin = _plugin(tmp_path, db, user_key=USER_KEY)

        with caplog.at_level("WARNING"):
            for n in range(1, 4):
                assert await plugin.enrich_track(_track(n)) is None

        assert len(sent.requests) == 1
        assert db.refusals == [REJECTED]
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "does not accept the user key" in caplog.text
        assert USER_KEY not in caplog.text

    @pytest.mark.asyncio
    async def test_no_later_track_is_sent(self, tmp_path, service):
        sent = service(USER_KEY_REQUIRED)
        plugin = _plugin(tmp_path)

        await plugin.enrich_track(_track(1))
        await asyncio.gather(*(plugin.enrich_track(_track(n)) for n in range(2, 6)))

        assert len(sent.requests) == 1

    @pytest.mark.asyncio
    async def test_a_served_lookup_withdraws_an_earlier_refusal(
        self, tmp_path, service
    ):
        """A refusal recorded by a run before the user key was set, or while
        AcoustID was only trying the rule out."""
        service()
        db = _Db()
        plugin = _plugin(tmp_path, db, user_key=USER_KEY)

        await plugin.enrich_track(_track(1))
        await plugin.enrich_track(_track(2))

        assert db.refusals == [None]
        assert plugin.can_enrich_track() is True

    @pytest.mark.asyncio
    async def test_a_lookup_that_was_not_served_withdraws_nothing(
        self, tmp_path, service
    ):
        service(_refusal(5, "internal error"))
        db = _Db()

        await _plugin(tmp_path, db, user_key=USER_KEY).enrich_track(_track(1))

        assert db.refusals == []

    @pytest.mark.asyncio
    async def test_a_library_that_cannot_record_it_still_stands_down(
        self, tmp_path, service
    ):
        sent = service(USER_KEY_REQUIRED)
        db = _Db()
        db.set_acoustid_refusal = Mock(side_effect=OSError("disk full"))
        plugin = _plugin(tmp_path, db)

        assert await plugin.enrich_track(_track(1)) is None
        assert await plugin.enrich_track(_track(2)) is None

        assert len(sent.requests) == 1

    @pytest.mark.asyncio
    async def test_a_record_that_failed_is_made_by_the_next_track(
        self, tmp_path, service
    ):
        """Otherwise Settings would go on showing AcoustID as ready."""
        service(USER_KEY_REQUIRED)
        db = _Db()
        recorded = db.set_acoustid_refusal
        db.set_acoustid_refusal = Mock(side_effect=OSError("database is locked"))
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        db.set_acoustid_refusal = recorded
        await plugin.note_missed(_track(2))
        await plugin.note_missed(_track(3))

        assert db.refusals == [REQUIRED]

    @pytest.mark.asyncio
    async def test_a_withdrawal_that_failed_is_made_by_the_next_track(
        self, tmp_path, service
    ):
        """Otherwise the tracks remembered would stay closed for the run."""
        service()
        db = _Db()
        recorded = db.set_acoustid_refusal
        db.set_acoustid_refusal = Mock(side_effect=OSError("database is locked"))
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        db.set_acoustid_refusal = recorded
        await plugin.note_missed(_track(1))
        await plugin.note_missed(_track(2))

        assert db.refusals == [None]

    @pytest.mark.asyncio
    async def test_after_an_hour_one_lookup_asks_again(self, tmp_path, service, caplog):
        """A librarian runs for weeks, and AcoustID may come to take the
        keys without anything here changing: a key approved, a trial over."""
        sent = service(USER_KEY_REQUIRED)
        db = _Db()
        plugin = _plugin(tmp_path, db)
        with caplog.at_level("WARNING"):
            await plugin.enrich_track(_track(1))

            plugin._refused_at -= acoustid_plugin._REFUSAL_HOLD_S
            assert plugin.can_enrich_track() is True
            await plugin.enrich_track(_track(2))
            await plugin.enrich_track(_track(3))

        assert len(sent.requests) == 2
        assert plugin.can_enrich_track() is False
        assert db.refusals == [REQUIRED]
        assert [r.levelname for r in caplog.records] == ["WARNING"]

    @pytest.mark.asyncio
    async def test_asking_again_finds_the_keys_taken(self, tmp_path, service):
        service(USER_KEY_REQUIRED)
        db = _Db()
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        service()
        plugin._refused_at -= acoustid_plugin._REFUSAL_HOLD_S
        await plugin.enrich_track(_track(2))

        assert db.refusals == [REQUIRED, None]
        assert plugin.can_enrich_track() is True


class TestATrackThatMissedItsLookupIsRemembered:
    @pytest.mark.asyncio
    async def test_while_the_keys_are_refused(self, tmp_path, service):
        service(USER_KEY_REQUIRED)
        db = _Db()
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        await plugin.note_missed(_track(1))
        await plugin.note_missed(_track(2))

        assert db.owed == ["track_1", "track_2"]

    @pytest.mark.asyncio
    async def test_not_one_the_audio_would_never_be_asked_about(
        self, tmp_path, service
    ):
        service(USER_KEY_REQUIRED)
        db = _Db()
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        await plugin.note_missed({**_track(2), "cue_segment": 1})

        assert db.owed == []

    @pytest.mark.asyncio
    async def test_not_while_acoustid_serves_lookups(self, tmp_path, service):
        service()
        db = _Db()
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        await plugin.note_missed(_track(2))

        assert db.owed == []

    @pytest.mark.asyncio
    async def test_a_library_that_cannot_note_it_fails_no_track(
        self, tmp_path, service
    ):
        service(USER_KEY_REQUIRED)
        db = _Db()
        db.owe_acoustid_lookup = Mock(side_effect=OSError("disk full"))
        plugin = _plugin(tmp_path, db)
        await plugin.enrich_track(_track(1))

        await plugin.note_missed(_track(2))


class _OtherSource:
    """A metadata source later in the chain than AcoustID."""

    runs_after_resolution = False

    def __init__(self):
        self.asked = []

    def can_enrich_track(self):
        return True

    async def enrich_track(self, track):
        self.asked.append(track["id"])
        return {"updates": {"genre": "Jazz"}}


class TestTheOtherSourcesCarryOn:
    async def _run(self, enricher, track):
        updated = dict(track)
        result = await enricher._run_plugin_chain(
            track["id"],
            updated,
            [],
            lambda p: p.can_enrich_track(),
            lambda p, e: p.enrich_track(e),
            lambda e: False,
        )
        return updated, result

    @pytest.mark.asyncio
    async def test_a_refused_track_is_settled_by_the_rest_of_the_chain(
        self, tmp_path, service
    ):
        sent = service(USER_KEY_REQUIRED)
        acoustid, other = _plugin(tmp_path), _OtherSource()
        enricher = MetadataEnricher.__new__(MetadataEnricher)
        enricher.plugins = [acoustid, other]

        first, (had_updates, deferred) = await self._run(enricher, _track(1))
        second, _ = await self._run(enricher, _track(2))

        assert first["genre"] == second["genre"] == "Jazz"
        assert other.asked == ["track_1", "track_2"]
        # Held pending, the track would be asked about again on every pass.
        assert had_updates and not deferred
        assert not enricher._backoff.is_cooling("AcoustIdPlugin")
        assert len(sent.requests) == 1
        assert acoustid._generate_fingerprint.call_count == 1


class TestTheUserKeyLeavesTheFingerprintAlone:
    """A moved fingerprint reopens every unmatched artist, album and track
    for every source. The tracks a missing key cost a lookup are remembered
    one by one instead."""

    def test_setting_it_moves_nothing(self, tmp_path):
        with_it = _plugin(tmp_path, user_key=USER_KEY).config_signature()

        assert with_it == _plugin(tmp_path).config_signature()

    def test_nor_does_an_upgrade(self, tmp_path):
        assert _plugin(tmp_path).config_signature() == {
            "api_key_present": True,
            "fpcalc_present": True,
        }


class TestAskingAgain:
    """One stored fingerprint, put to AcoustID while its refusal stands."""

    @pytest.mark.asyncio
    async def test_a_new_run_asks_about_the_refusal_the_last_one_left(
        self, tmp_path, service, caplog
    ):
        sent = service(USER_KEY_REQUIRED)
        db = _Db(on_record=REQUIRED)
        plugin = _plugin(tmp_path, db)

        with caplog.at_level("WARNING"):
            assert await plugin.ask_again() is False

        assert len(sent.requests) == 1
        assert plugin._generate_fingerprint.call_count == 0
        assert plugin.can_enrich_track() is False
        assert db.refusals == []
        assert [r.levelname for r in caplog.records] == ["WARNING"]

    @pytest.mark.asyncio
    async def test_keys_now_taken_withdraw_it(self, tmp_path, service):
        service()
        db = _Db(on_record=REJECTED)
        plugin = _plugin(tmp_path, db, user_key=USER_KEY)

        assert await plugin.ask_again() is True

        assert db.refusals == [None]
        assert plugin.can_enrich_track() is True

    @pytest.mark.asyncio
    async def test_a_different_refusal_replaces_it(self, tmp_path, service):
        """The key entered since is one AcoustID does not accept."""
        service(USER_KEY_REJECTED)
        db = _Db(on_record=REQUIRED)

        assert await _plugin(tmp_path, db, user_key="mistyped").ask_again() is False

        assert db.refusals == [REJECTED]

    @pytest.mark.asyncio
    async def test_with_nothing_refused_nothing_is_asked(self, tmp_path, service):
        sent = service()
        plugin = _plugin(tmp_path)

        assert await plugin.ask_again() is False
        await plugin.enrich_track(_track(1))
        assert await plugin.ask_again() is False

        assert len(sent.requests) == 1

    @pytest.mark.asyncio
    async def test_a_refusal_is_asked_about_once_an_hour(self, tmp_path, service):
        sent = service(USER_KEY_REQUIRED)
        plugin = _plugin(tmp_path, _Db(on_record=REQUIRED))

        await plugin.ask_again()
        await plugin.ask_again()
        assert len(sent.requests) == 1

        plugin._refused_at -= acoustid_plugin._REFUSAL_HOLD_S
        plugin._asked_at -= acoustid_plugin._REFUSAL_HOLD_S
        await plugin.ask_again()
        await plugin.ask_again()
        assert len(sent.requests) == 2

    @pytest.mark.asyncio
    async def test_no_word_either_way_is_asked_about_again_in_minutes(
        self, tmp_path, service, caplog
    ):
        """A streamer starts before its network does."""
        sent = service(requests.ConnectionError("no route to host"))
        db = _Db(on_record=REQUIRED)
        plugin = _plugin(tmp_path, db)

        with caplog.at_level("WARNING"):
            assert await plugin.ask_again() is False
            assert await plugin.ask_again() is False
        assert len(sent.requests) == 1
        # Nothing this run has seen says the keys are still refused.
        assert caplog.records == []

        service()
        plugin._asked_at -= acoustid_plugin._ASK_AGAIN_GAP_S
        assert await plugin.ask_again() is True
        assert db.refusals == [None]

    @pytest.mark.asyncio
    async def test_without_a_stored_fingerprint_nothing_is_sent(
        self, tmp_path, service
    ):
        sent = service()
        db = _Db(on_record=REQUIRED)
        db.stored = None

        assert await _plugin(tmp_path, db).ask_again() is False

        assert sent.requests == []
        assert db.refusals == []

    @pytest.mark.asyncio
    async def test_a_plugin_that_cannot_look_up_asks_nothing(self, tmp_path, service):
        sent = service()
        plugin = _plugin(tmp_path, _Db(on_record=REQUIRED))
        plugin.fpcalc = None

        assert await plugin.ask_again() is False

        assert sent.requests == []


async def _library(tmp_path, tracks=3, **keys):
    config = _config(tmp_path, **keys)
    await init_db(config.db_path)
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute(
            "INSERT INTO artists (id, name) VALUES ('artist_1', 'Somebody')"
        )
        await conn.executemany(
            "INSERT INTO tracks "
            "(id, title, artist_id, file_path, format, duration, enriched) "
            "VALUES (?, 'Song', 'artist_1', ?, 'flac', 200, 0)",
            [(f"track_{n}", f"/music/{n:02d}.flac") for n in range(1, tracks + 1)],
        )
        await conn.commit()
    return config


async def _write(config, query, *values):
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute(query, values)
        await conn.commit()


async def _rows(config, query):
    async with aiosqlite.connect(config.db_path) as conn:
        return await (await conn.execute(query)).fetchall()


async def _pending(config):
    rows = await _rows(config, "SELECT id FROM tracks WHERE enriched = 0 ORDER BY id")
    return [row[0] for row in rows]


async def _owed(config):
    rows = await _rows(config, "SELECT track_id FROM acoustid_owed ORDER BY track_id")
    return [row[0] for row in rows]


def _enricher(config, is_playing=acoustid_plugin.never_playing):
    """An enricher whose only source is AcoustID, as one run of it."""
    db = AsyncEnricherDb(config)
    with patch.object(acoustid_plugin.shutil, "which", return_value=FPCALC):
        enricher = MetadataEnricher(config, db, is_playing)
    acoustid = next(p for p in enricher.plugins if isinstance(p, AcoustIdPlugin))
    acoustid.request_interval = 0
    acoustid._generate_fingerprint = Mock(return_value=("AQAA", 200, True))
    enricher.plugins = [acoustid]
    enricher._acoustid_position = 0
    return enricher, acoustid, db


async def _enrich_pending(enricher, db):
    for track in await db.get_non_enriched_tracks():
        await enricher._enrich_track(track)


async def _refused_run(config):
    """A run in which AcoustID refuses the keys; returns its enricher."""
    enricher, acoustid, db = _enricher(config)
    await _enrich_pending(enricher, db)
    return enricher, acoustid, db


class _TagMatcher:
    """A source ahead of AcoustID that identifies every track but the first."""

    runs_after_resolution = False

    def can_enrich_track(self):
        return True

    async def enrich_track(self, track):
        if track["id"] == "track_1":
            return None
        return {"updates": {"mbid": f"mbid-of-{track['id']}"}}


NO_MATCH = {"status": "ok", "results": []}


class TestLookupsResumeWithoutARescan:
    @pytest.mark.asyncio
    async def test_an_account_switch_mid_pass_reopens_only_skipped_lookups(
        self, tmp_path, service
    ):
        config = await _library(tmp_path, user_key="previous")
        sent = service(_Response(body=NO_MATCH))
        enricher, _, db = _enricher(config)
        tracks = await db.get_non_enriched_tracks()
        await enricher._enrich_track(tracks[0])
        config.enricher.plugins.acoustid.user_key = USER_KEY
        for track in tracks[1:]:
            await enricher._enrich_track(track)
        assert len(sent.requests) == 1
        missed = sorted(track["id"] for track in tracks[1:])
        assert await _owed(config) == missed
        with patch.object(acoustid_plugin.shutil, "which", return_value=FPCALC):
            await enricher.refresh_acoustid()
            await enricher.ask_acoustid_again()
            assert await enricher.resume_lookups() is True
        assert await _pending(config) == missed
        assert not await _owed(config)
        (active,) = enricher.plugins
        active._generate_fingerprint = Mock(return_value=("AQAA", 200, True))
        active.request_interval = 0
        await _enrich_pending(enricher, db)
        assert [r["headers"]["Acoustid-User-Key"] for r in sent.requests] == [
            "previous", USER_KEY, USER_KEY
        ]
        assert not await _pending(config)

    @pytest.mark.asyncio
    async def test_device_approval_reopens_missed_tracks_without_a_cached_fingerprint(
        self, tmp_path, service
    ):
        sent = service()
        config = await _library(tmp_path, user_key="rejected")
        db = AsyncEnricherDb(config)
        await _write(config, "UPDATE tracks SET enriched = 1")
        await db.set_acoustid_refusal(REJECTED)
        await db.owe_acoustid_lookup("track_1")
        assert await db.get_stored_fingerprint() is None
        with patch.object(acoustid_plugin.shutil, "which", return_value=FPCALC):
            enricher = MetadataEnricher(config, db)
            config.enricher.plugins.acoustid.user_key = USER_KEY
            await enricher.refresh_acoustid()
            await enricher.ask_acoustid_again()
            assert await enricher.resume_lookups() is True

        assert await db.get_acoustid_refusal() is None
        assert await _pending(config) == ["track_1"]
        assert await _owed(config) == []
        assert sent.requests == []

    @pytest.mark.asyncio
    async def test_refused_tracks_settle_and_are_remembered(self, tmp_path, service):
        sent = service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)

        await _refused_run(config)

        assert len(sent.requests) == 1
        assert await _pending(config) == []
        assert await _owed(config) == ["track_1", "track_2", "track_3"]
        assert LocalFilesInputModuleDb(config).acoustid_refusal() is REQUIRED

    @pytest.mark.asyncio
    async def test_a_track_another_source_identified_is_not(self, tmp_path, service):
        """Its audio would not have been asked about with the keys taken."""
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        enricher, acoustid, db = _enricher(config)
        enricher.plugins = [_TagMatcher(), acoustid]

        await _enrich_pending(enricher, db)

        assert await _pending(config) == []
        assert await _owed(config) == ["track_1"]

    @pytest.mark.asyncio
    async def test_a_complete_track_named_by_a_guess_is(self, tmp_path, service):
        """A text search may have matched nothing but its file name."""
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        await _write(
            config,
            "UPDATE tracks SET album_id = 'album_1', mbid = 'from-a-text-search', "
            "track_number = 2 WHERE id = 'track_2'",
        )
        await _write(
            config,
            "INSERT INTO resolved_origin (entity_type, entity_id, field, source, tier) "
            "VALUES ('track', 'track_2', 'title', 'filename', ?)",
            GUESSED,
        )
        enricher, _, db = _enricher(config)

        await _enrich_pending(enricher, db)

        assert await _pending(config) == []
        assert "track_2" in await _owed(config)

    @pytest.mark.asyncio
    async def test_keys_still_refused_reopen_nothing(self, tmp_path, service):
        """No track is gone through again to find that out."""
        sent = service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        await _refused_run(config)

        enricher, acoustid, _ = _enricher(config)
        assert await enricher.ask_acoustid_again() is False

        assert len(sent.requests) == 2
        assert acoustid._generate_fingerprint.call_count == 0
        assert await _pending(config) == []
        assert await _owed(config) == ["track_1", "track_2", "track_3"]
        assert LocalFilesInputModuleDb(config).acoustid_refusal() is REQUIRED

    @pytest.mark.asyncio
    async def test_once_the_keys_are_taken_every_one_is_looked_up(
        self, tmp_path, service
    ):
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        await _refused_run(config)

        sent = service(_Response(body=NO_MATCH))
        config.enricher.plugins.acoustid.user_key = USER_KEY
        enricher, _, db = _enricher(config)
        assert await enricher.ask_acoustid_again() is True
        assert await enricher.resume_lookups() is True
        assert await _pending(config) == ["track_1", "track_2", "track_3"]
        await _enrich_pending(enricher, db)

        assert len(sent.requests) == 4
        assert all(
            request["headers"]["Acoustid-User-Key"] == USER_KEY
            for request in sent.requests
        )
        assert await _pending(config) == []
        assert await _owed(config) == []
        assert LocalFilesInputModuleDb(config).acoustid_refusal() is None

    @pytest.mark.asyncio
    async def test_a_corrected_key_resumes_them_too(self, tmp_path, service):
        """Nothing about the settings says the key is now another one."""
        service(USER_KEY_REJECTED)
        config = await _library(tmp_path, user_key="mistyped")
        enricher, _, db = _enricher(config)
        await db.reset_failed_for_fingerprint(enricher.compute_fingerprint())
        await _enrich_pending(enricher, db)
        assert LocalFilesInputModuleDb(config).acoustid_refusal() is REJECTED

        service(_Response(body=NO_MATCH))
        config.enricher.plugins.acoustid.user_key = USER_KEY
        enricher, _, db = _enricher(config)
        unchanged = await db.reset_failed_for_fingerprint(enricher.compute_fingerprint())
        assert unchanged is None
        assert await enricher.ask_acoustid_again() is True
        assert await enricher.resume_lookups() is True

        assert await _pending(config) == ["track_1", "track_2", "track_3"]
        assert LocalFilesInputModuleDb(config).acoustid_refusal() is None

    @pytest.mark.asyncio
    async def test_a_track_still_on_its_way_through_stays_remembered(
        self, tmp_path, service
    ):
        """It may yet settle without its lookup."""
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        _, _, db = await _refused_run(config)
        await _write(config, "UPDATE tracks SET enriched = 0 WHERE id = 'track_2'")

        assert await db.reopen_owed_lookups(10) == 2

        assert await _pending(config) == ["track_1", "track_2", "track_3"]
        assert await _owed(config) == ["track_2"]

    @pytest.mark.asyncio
    async def test_a_track_since_removed_is_forgotten(self, tmp_path, service):
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        _, _, db = await _refused_run(config)
        await _write(config, "DELETE FROM tracks WHERE id = 'track_3'")

        assert await db.reopen_owed_lookups(10) == 2

        assert await _pending(config) == ["track_1", "track_2"]
        assert await _owed(config) == []

    @pytest.mark.asyncio
    async def test_the_fingerprint_asked_about_is_not_always_the_same(
        self, tmp_path, service
    ):
        """One AcoustID cannot make sense of would never show the keys taken."""
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path, tracks=2)
        db = AsyncEnricherDb(config)
        await db.save_fingerprint("track_1", "AQAA", 200, 1)
        await db.save_fingerprint("track_2", "AQBB", 200, 1)

        asked = {await db.get_stored_fingerprint() for _ in range(60)}

        assert asked == {("AQAA", 200), ("AQBB", 200)}

    @pytest.mark.asyncio
    async def test_a_library_that_cannot_be_read_stops_no_pass(self, tmp_path, service):
        service()
        config = await _library(tmp_path)
        enricher, acoustid, _ = _enricher(config)
        acoustid.db_manager = Mock(
            get_acoustid_refusal=Mock(side_effect=OSError("database is locked"))
        )

        assert await enricher.ask_acoustid_again() is False


class TestNoAudioIsReadWhileMusicPlays:
    """A high-rate track may need all that a share can deliver."""

    ALL = ["track_1", "track_2", "track_3"]

    @pytest.mark.asyncio
    async def test_tracks_settle_and_wait(self, tmp_path, service):
        sent = service()
        config = await _library(tmp_path)
        enricher, acoustid, db = _enricher(config, lambda: True)

        await _enrich_pending(enricher, db)

        assert acoustid._generate_fingerprint.call_count == 0
        assert sent.requests == []
        assert await _pending(config) == []
        assert await _owed(config) == self.ALL
        assert await enricher.resume_lookups() is False
        assert await _pending(config) == []

    @pytest.mark.asyncio
    async def test_they_are_identified_once_it_has_stopped(self, tmp_path, service):
        sent = service(_Response(body=NO_MATCH))
        config = await _library(tmp_path)
        playing = [True]
        enricher, _, db = _enricher(config, lambda: playing[0])
        await _enrich_pending(enricher, db)

        playing[0] = False
        assert await enricher.resume_lookups() is True
        assert await _pending(config) == self.ALL
        await _enrich_pending(enricher, db)

        assert len(sent.requests) == 3
        assert await _pending(config) == []
        assert await _owed(config) == []
        assert await enricher.resume_lookups() is False

    @pytest.mark.asyncio
    async def test_music_that_starts_midway_stops_the_next_track(self, tmp_path, service):
        service(_Response(body=NO_MATCH))
        config = await _library(tmp_path)
        playing = [False]
        enricher, acoustid, db = _enricher(config, lambda: playing[0])

        def read(*args):
            playing[0] = True
            return "AQAA", 200, True

        acoustid._generate_fingerprint = Mock(side_effect=read)
        await asyncio.gather(
            *(enricher._enrich_track(t) for t in await db.get_non_enriched_tracks())
        )

        # Two are read at a time, and the second may have begun already.
        assert acoustid._generate_fingerprint.call_count <= 2
        assert await _owed(config)
        assert await _pending(config) == []

    @pytest.mark.asyncio
    async def test_a_kept_fingerprint_is_still_looked_up(self, tmp_path, service):
        sent = service(_Response(body=NO_MATCH))
        config = await _library(tmp_path, tracks=1)
        enricher, acoustid, db = _enricher(config, lambda: True)
        await _write(
            config,
            "INSERT INTO track_evidence (track_id, updated_at) VALUES ('track_1', 0)",
        )
        await db.save_fingerprint("track_1", "AQAA", 200, 1)

        await _enrich_pending(enricher, db)

        assert len(sent.requests) == 1
        assert acoustid._generate_fingerprint.call_count == 0
        assert await _owed(config) == []

    @pytest.mark.asyncio
    async def test_a_restart_forgets_none(self, tmp_path, service):
        service()
        config = await _library(tmp_path)
        enricher, _, db = _enricher(config, lambda: True)
        await _enrich_pending(enricher, db)

        restarted, _, _ = _enricher(config)
        assert await restarted.resume_lookups() is True
        assert await _pending(config) == self.ALL

    @pytest.mark.asyncio
    async def test_refused_keys_leave_them_waiting(self, tmp_path, service):
        service(USER_KEY_REQUIRED)
        config = await _library(tmp_path)
        enricher, _, _ = await _refused_run(config)

        assert await enricher.resume_lookups() is False
        assert await _owed(config) == self.ALL

    @pytest.mark.asyncio
    async def test_a_pass_takes_up_a_few_at_a_time_until_music_starts(
        self, tmp_path, monkeypatch, service
    ):
        """Each is put to the sources before AcoustID once more."""
        service(_Response(body=NO_MATCH))
        monkeypatch.setattr(acoustid_plugin, "_RESUMED_AT_ONCE", 2)
        config = await _library(tmp_path, tracks=9)
        playing = [True]
        enricher, acoustid, db = _enricher(config, lambda: playing[0])
        enricher.entity_concurrency = 1
        await enricher.run_enrichment()
        assert len(await _owed(config)) == 9

        def read(path, _duration):
            playing[0] = path == "/music/03.flac"
            return "AQAA", 200, True

        playing[0] = False
        acoustid._generate_fingerprint = Mock(side_effect=read)
        asked = []
        first = _TagMatcher()
        first.enrich_track = AsyncMock(side_effect=lambda t: asked.append(t["id"]))
        enricher.plugins.insert(0, first)
        await enricher.run_enrichment()

        assert asked == [f"track_{n}" for n in range(1, 5)]
        assert await _owed(config) == [f"track_{n}" for n in range(4, 10)]

        playing[0] = False
        acoustid._generate_fingerprint = Mock(return_value=("AQAA", 200, True))
        assert await enricher.resume_lookups() is True
        await enricher.run_enrichment()
        assert await _owed(config) == []
        assert await _pending(config) == []

    @pytest.mark.asyncio
    async def test_none_is_reopened_while_a_row_waits_for_a_service(
        self, tmp_path, service
    ):
        """Each pass uses up some of the time that row is held for."""
        service()
        config = await _library(tmp_path)
        playing = [True]
        enricher, _, db = _enricher(config, lambda: playing[0])
        await _enrich_pending(enricher, db)
        playing[0] = False

        enricher.deferred_rows = 1
        assert await enricher.resume_lookups() is False
        enricher.deferred_rows = 0
        assert await enricher.resume_lookups() is True

    @pytest.mark.asyncio
    async def test_an_account_switched_mid_pass_is_waited_for(self, tmp_path, service):
        """The plugin is about to be replaced and would only miss them again."""
        service(_Response(body=NO_MATCH))
        config = await _library(tmp_path, user_key="previous")
        enricher, _, _ = _enricher(config)
        config.enricher.plugins.acoustid.user_key = USER_KEY

        await asyncio.wait_for(enricher.run_enrichment(), 5)

        assert await _owed(config) == self.ALL

    @pytest.mark.asyncio
    async def test_a_locked_library_is_asked_again(self, tmp_path, service):
        service()
        config = await _library(tmp_path)
        enricher, acoustid, db = _enricher(config, playing := Mock(return_value=True))
        await _enrich_pending(enricher, db)
        playing.return_value = False

        with patch.object(db, "reopen_owed_lookups", side_effect=OSError("locked")):
            assert await enricher.resume_lookups() is False
        assert await enricher.resume_lookups() is True

    @pytest.mark.asyncio
    async def test_the_idle_worker_notices_by_itself(self, tmp_path, monkeypatch, service):
        service()
        config = await _library(tmp_path)
        playing = Mock(return_value=True)
        enricher, _, db = _enricher(config, playing)
        await db.reset_failed_for_fingerprint(enricher.compute_fingerprint())
        await _enrich_pending(enricher, db)
        passes = []

        async def start(self):
            passes.append(await _pending(config))
            enricher_module._enricher_queue.put_nowait("stop")

        monkeypatch.setattr(enricher, "musicbrainz_copy", AsyncMock())
        monkeypatch.setattr(MetadataEnricher, "start", start)
        monkeypatch.setattr(enricher_module, "MetadataEnricher", lambda *args: enricher)
        monkeypatch.setattr(enricher_module, "IDLE_WAKE_S", 0.01)
        monkeypatch.setattr(enricher_module, "_enricher_queue", asyncio.Queue())
        monkeypatch.setattr(enricher_module, "_shutdown_event", asyncio.Event())
        worker = asyncio.create_task(enricher_module._enricher_worker(config, db, playing))
        await asyncio.sleep(0.1)
        assert passes == []
        playing.return_value = False
        await asyncio.wait_for(worker, 5)

        assert passes == [self.ALL]


class TestWithoutAnApplicationKeyNothingIsSent:
    def test_the_enricher_does_not_load_the_plugin(self, tmp_path):
        config = _config(tmp_path, app_key="", user_key=USER_KEY)

        enricher = MetadataEnricher(config, AsyncEnricherDb(config))

        assert not any(isinstance(p, AcoustIdPlugin) for p in enricher.plugins)

    @pytest.mark.asyncio
    async def test_a_user_key_alone_looks_nothing_up(self, tmp_path, service):
        sent = service()
        plugin = _plugin(tmp_path, app_key="", user_key=USER_KEY)

        assert plugin.can_enrich_track() is False
        assert plugin._lookup_fingerprint("AQAA", 200) is None
        assert sent.requests == []


class TestTheSettingsPageOffersAccountLinking:
    """The enricher meets the refusal in the librarian process, long after
    setup; the Status field beside the keys is read in the server's."""

    async def _library(self, tmp_path, *, refused, **keys):
        config = _config(tmp_path, **keys)
        await init_db(config.db_path)
        await AsyncEnricherDb(config).set_acoustid_refusal(refused)
        return config, LocalFilesInputModuleDb(config)

    async def _module(self, tmp_path, *, fpcalc=FPCALC, **library):
        config, db = await self._library(tmp_path, **library)
        plugin = module_setup.KalinkaPluginLocalFiles()
        plugin._librarian_proc = Mock(is_alive=Mock(return_value=True))

        async def no_wait(_seconds):
            return None

        with patch.object(module_setup.shutil, "which", return_value=fpcalc), (
            patch.object(module_setup.asyncio, "sleep", no_wait)
        ):
            await plugin._evaluate_subfeatures(config)
        plugin._context = Mock(config=config)
        plugin._inputmodule = Mock(db_manager=db)
        return plugin

    @pytest.mark.asyncio
    async def test_the_refusal_crosses_to_the_server_process(self, tmp_path):
        config, db = await self._library(tmp_path, refused=REQUIRED)
        assert db.acoustid_refusal() is REQUIRED

        await AsyncEnricherDb(config).set_acoustid_refusal(REJECTED)
        assert db.acoustid_refusal() is REJECTED
        await AsyncEnricherDb(config).set_acoustid_refusal(None)
        assert db.acoustid_refusal() is None

    @pytest.mark.asyncio
    async def test_the_status_offers_a_connection(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REQUIRED)

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert status.startswith("**Warning**")
        assert "Connect to AcoustID" in status and "api-key" not in status

    @pytest.mark.asyncio
    async def test_a_key_acoustid_does_not_accept_is_named(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REJECTED, user_key=USER_KEY)

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert status.startswith("**Warning**")
        assert "does not accept the user key" in status
        assert USER_KEY not in status

    @pytest.mark.asyncio
    async def test_so_is_an_application_key_it_does_not_accept(self, tmp_path):
        plugin = await self._module(
            tmp_path, refused=AcoustIdRefusal.APPLICATION_KEY_REJECTED
        )

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert status.startswith("**Warning**")
        assert "does not accept the application key" in status
        assert APP_KEY not in status

    @pytest.mark.asyncio
    async def test_a_removed_key_is_no_longer_the_one_refused(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REJECTED)

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert status.startswith("**Ready**")

    @pytest.mark.asyncio
    async def test_the_module_badge_names_acoustid(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REQUIRED)

        with patch.object(plugin, "_known_folder_statuses", return_value=[]):
            state = await plugin.get_state()

        assert state.state is ModuleHealthState.WARNING
        assert "AcoustID" in state.message

    @pytest.mark.asyncio
    async def test_nothing_is_asked_before_acoustid_refuses(self, tmp_path):
        plugin = await self._module(tmp_path, refused=None)

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert status.startswith("**Ready**")

    @pytest.mark.asyncio
    async def test_an_entered_key_answers_the_refusal(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REQUIRED, user_key=USER_KEY)

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert status.startswith("**Ready**")

    @pytest.mark.asyncio
    async def test_a_missing_binary_is_still_the_first_thing_to_fix(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REQUIRED, fpcalc=None)

        status = await plugin.resolve_dynamic_field("acoustid.status_view")

        assert "fpcalc" in status and "user key" not in status

    @pytest.mark.asyncio
    async def test_the_enricher_status_stays_about_the_enricher(self, tmp_path):
        plugin = await self._module(tmp_path, refused=REQUIRED)

        status = await plugin.resolve_dynamic_field("enricher.status_view")

        assert status.startswith("**Ready**")
