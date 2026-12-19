#!/usr/bin/env python3
"""Rows that settled while a source never answered are asked again later.

A row held pending past its allowance settles for what did answer, which is
right while MusicBrainz sheds load for an afternoon. But it then stayed
settled: nothing reopened an artist that MusicBrainz never got to, so
Wikidata never had an id to look it up by, and most of a library kept no
picture after the outage was long over.
"""

from __future__ import annotations

import aiosqlite
import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.enricher.enricher import (
    MAX_DEFERRALS,
    MetadataEnricher,
)
from kalinka_plugin_localfiles.enricher.enricher_plugin import (
    EntityEnrichmentError,
    TransientEnrichmentError,
)
from kalinka_plugin_localfiles.enricher.enricher_db import (
    RETRY_FIRST_DELAY,
    RETRY_MAX_DELAY,
    AsyncEnricherDb,
)

AR1 = "artist_" + "1" * 16
AR2 = "artist_" + "2" * 16
GONE = "artist_" + "f" * 16


async def _db(tmp_path) -> AsyncEnricherDb:
    config = LocalFilesConfig(
        db_path=str(tmp_path / "test.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    await init_db(config.db_path)
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.executemany(
            "INSERT INTO artists (id, name, enriched) VALUES (?, ?, 1)",
            [(AR1, "ABBA"), (AR2, "Vangelis")],
        )
        await conn.commit()
    return AsyncEnricherDb(config)


async def _enriched(db: AsyncEnricherDb) -> dict:
    async with aiosqlite.connect(db.db_path) as conn:
        cur = await conn.execute(
            "SELECT id, enriched FROM artists WHERE id != 'unknown_artist'"
        )
        return dict(await cur.fetchall())


async def _schedule(db: AsyncEnricherDb) -> dict:
    async with aiosqlite.connect(db.db_path) as conn:
        cur = await conn.execute(
            "SELECT entity_id, attempts, retry_at FROM enrichment_retries"
        )
        return {row[0]: (row[1], row[2]) for row in await cur.fetchall()}


class TestTheSchedule:
    @pytest.mark.asyncio
    async def test_the_first_retry_is_an_hour_away(self, tmp_path):
        db = await _db(tmp_path)
        await db.schedule_retries([AR1], now=1000.0)

        assert await _schedule(db) == {AR1: (1, 1000.0 + RETRY_FIRST_DELAY)}
        assert await db.next_retry_at() == 1000.0 + RETRY_FIRST_DELAY

    @pytest.mark.asyncio
    async def test_each_further_retry_waits_twice_as_long_up_to_a_week(
        self, tmp_path
    ):
        db = await _db(tmp_path)
        waits = []
        for _ in range(12):
            await db.schedule_retries([AR1], now=0.0)
            waits.append((await _schedule(db))[AR1][1])

        assert waits[:3] == [RETRY_FIRST_DELAY, 2 * RETRY_FIRST_DELAY,
                             4 * RETRY_FIRST_DELAY]
        assert waits[-1] == RETRY_MAX_DELAY

    @pytest.mark.asyncio
    async def test_an_id_of_no_known_table_is_ignored(self, tmp_path):
        db = await _db(tmp_path)
        await db.schedule_retries(["unknown_artist", "nonsense"])

        assert await _schedule(db) == {}
        assert await db.next_retry_at() is None


class TestReopening:
    @pytest.mark.asyncio
    async def test_a_due_row_is_reopened_and_a_later_one_is_not(self, tmp_path):
        db = await _db(tmp_path)
        await db.schedule_retries([AR1], now=0.0)
        await db.schedule_retries([AR2], now=10 * RETRY_FIRST_DELAY)

        reopened = await db.reopen_due_retries(now=RETRY_FIRST_DELAY)

        assert reopened == [AR1]
        assert await _enriched(db) == {AR1: 0, AR2: 1}

    @pytest.mark.asyncio
    async def test_a_reopened_row_is_not_due_again_at_once(self, tmp_path):
        """Otherwise a row the pass never reaches would wake the enricher
        immediately, over and over."""
        db = await _db(tmp_path)
        await db.schedule_retries([AR1], now=0.0)

        await db.reopen_due_retries(now=RETRY_FIRST_DELAY)

        attempts, retry_at = (await _schedule(db))[AR1]
        assert attempts == 1
        assert retry_at == 2 * RETRY_FIRST_DELAY

    @pytest.mark.asyncio
    async def test_the_schedule_of_a_row_that_is_gone_is_dropped(self, tmp_path):
        db = await _db(tmp_path)
        await db.schedule_retries([AR1, GONE], now=0.0)

        reopened = await db.reopen_due_retries(now=RETRY_FIRST_DELAY)

        assert reopened == [AR1]
        assert set(await _schedule(db)) == {AR1}

    @pytest.mark.asyncio
    async def test_a_settled_row_ends_its_schedule_and_a_pending_one_keeps_it(
        self, tmp_path
    ):
        db = await _db(tmp_path)
        await db.schedule_retries([AR1, AR2], now=0.0)
        await db.reopen_due_retries(now=RETRY_FIRST_DELAY)
        async with aiosqlite.connect(db.db_path) as conn:
            await conn.execute("UPDATE artists SET enriched = 1 WHERE id = ?", (AR1,))
            await conn.commit()

        settled = await db.forget_settled_retries({AR1, AR2})

        assert settled == [AR1]
        assert set(await _schedule(db)) == {AR2}


class _Db:
    """Records what the enricher asks of the schedule."""

    def __init__(self, reopened=(), settled=()):
        self.reopened = list(reopened)
        self.settled = set(settled)
        self.asked_settled = set()
        self.retried = set()
        self.next_at = None

    async def reopen_due_retries(self):
        return self.reopened

    async def forget_settled_retries(self, ids):
        self.asked_settled |= set(ids)
        return sorted(self.settled & set(ids))

    async def schedule_retries(self, ids):
        self.retried |= set(ids)

    async def next_retry_at(self):
        return self.next_at

    async def record_claim(self, *_a, **_k):
        pass


class _Fails:
    runs_after_resolution = False

    def __init__(self, error):
        self.error = error

    def can_enrich_artist(self):
        return True

    async def enrich_artist(self, artist):
        raise self.error


def _enricher(db, plugins=()) -> MetadataEnricher:
    enr = MetadataEnricher.__new__(MetadataEnricher)
    enr.db_manager = db
    enr.plugins = list(plugins)
    enr.deferred_rows = 0
    return enr


async def _hold_until_settled(enr, row_id):
    """Run the chain on one row pass after pass until it settles."""
    for _ in range(MAX_DEFERRALS + 1):
        enr._backoff.record_success("_Fails")
        _, deferred = await enr._run_plugin_chain(
            row_id, {"id": row_id, "name": "ABBA"}, [],
            lambda p: p.can_enrich_artist(),
            lambda p, e: p.enrich_artist(e),
            lambda e: False,
        )
        enr._still_worth_deferring(row_id, deferred)


class TestThePass:
    @pytest.mark.asyncio
    async def test_a_row_an_outage_held_until_it_settled_is_scheduled(self):
        enr = _enricher(_Db(), [_Fails(TransientEnrichmentError("503"))])
        await enr.reopen_due_retries()
        await _hold_until_settled(enr, AR1)

        await enr.save_retries()

        assert enr.db_manager.retried == {AR1}

    @pytest.mark.asyncio
    async def test_a_row_a_source_keeps_failing_on_is_not(self):
        """A picture Commons will not resolve fails the same way next week."""
        enr = _enricher(_Db(), [_Fails(EntityEnrichmentError("gone"))])
        await enr.reopen_due_retries()
        await _hold_until_settled(enr, AR1)

        await enr.save_retries()

        assert enr.db_manager.retried == set()

    @pytest.mark.asyncio
    async def test_a_reopened_row_that_settles_ends_its_schedule(self):
        """However it settles: with every field filled, or by another
        source while one is still cooling, nothing keeps it waiting."""
        db = _Db(reopened=[AR1, AR2], settled=[AR1])
        enr = _enricher(db)
        await enr.reopen_due_retries()

        await enr.save_retries()

        assert db.asked_settled == {AR1, AR2}
        assert enr._retries.reopened == {AR2}

    @pytest.mark.asyncio
    async def test_a_reopened_row_still_pending_is_asked_about_next_pass_too(self):
        db = _Db(reopened=[AR1])
        enr = _enricher(db)
        await enr.reopen_due_retries()
        await enr.save_retries()
        db.reopened, db.asked_settled = [], set()

        await enr.reopen_due_retries()
        await enr.save_retries()

        assert db.asked_settled == {AR1}

    @pytest.mark.asyncio
    async def test_a_row_that_settles_for_an_outage_again_is_rescheduled(self):
        db = _Db(reopened=[AR1])
        enr = _enricher(db, [_Fails(TransientEnrichmentError("503"))])
        await enr.reopen_due_retries()
        await _hold_until_settled(enr, AR1)

        await enr.save_retries()

        assert db.retried == {AR1}
        assert AR1 not in db.asked_settled
        assert enr._retries.reopened == set()

    @pytest.mark.asyncio
    async def test_the_enricher_wakes_for_the_next_retry(self, monkeypatch):
        db = _Db()
        db.next_at = 5000.0
        enr = _enricher(db)
        monkeypatch.setattr(
            "kalinka_plugin_localfiles.enricher.enricher.time.time", lambda: 4000.0
        )

        await enr.save_retries()

        assert enr.next_retry_delay() == 1000.0

    @pytest.mark.asyncio
    async def test_nothing_scheduled_means_no_wake(self):
        enr = _enricher(_Db())

        await enr.save_retries()

        assert enr.next_retry_delay() is None
