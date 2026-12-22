"""Tests for the /ai_search/suggestions engine (kalinka_server.suggestions)."""

import asyncio
from datetime import date, datetime

import pytest

from kalinka_plugin_sdk.inputmodule import InputModule
from kalinka_plugin_sdk.datamodel import (
    Album,
    Artist,
    BrowseItem,
    BrowseItemList,
    Catalog,
    EntityId,
    EntityType,
    Genre,
    Preview,
    PreviewContentType,
    PreviewType,
    Track,
)
from kalinka_server.config_model import SearchConfig
from kalinka_server.suggestions import (
    DATA_VERSION,
    SuggestionEngine,
    active_holidays,
    build_candidates,
    daypart_for,
    easter_date,
    _fold,
    _keyword_hit,
)


# ---------------------------------------------------------------------------
# Context resolution
# ---------------------------------------------------------------------------


def test_easter_dates():
    assert easter_date(2024) == date(2024, 3, 31)
    assert easter_date(2025) == date(2025, 4, 20)
    assert easter_date(2026) == date(2026, 4, 5)


@pytest.mark.parametrize(
    "hour,expected",
    [
        (5, "morning"),
        (10, "morning"),
        (11, "afternoon"),
        (16, "afternoon"),
        (17, "evening"),
        (21, "evening"),
        (22, "night"),
        (23, "night"),
        (0, "night"),
        (4, "night"),
    ],
)
def test_daypart_boundaries(hour, expected):
    assert daypart_for(hour) == expected


def test_holiday_windows():
    assert "christmas" in active_holidays(date(2026, 12, 10))
    assert "christmas" not in active_holidays(date(2026, 11, 30))
    # New year wraps the year end.
    assert "new_year" in active_holidays(date(2026, 12, 28))
    assert "new_year" in active_holidays(date(2026, 1, 1))
    assert "valentine" in active_holidays(date(2026, 2, 10))
    assert "halloween" in active_holidays(date(2026, 10, 28))
    # Easter 2026 is April 5: window is the week before through Easter Monday.
    assert "easter" in active_holidays(date(2026, 3, 29))
    assert "easter" in active_holidays(date(2026, 4, 6))
    assert "easter" not in active_holidays(date(2026, 4, 7))
    # An ordinary summer day has no holiday context.
    assert active_holidays(date(2026, 7, 6)) == []


# ---------------------------------------------------------------------------
# Candidate composition
# ---------------------------------------------------------------------------


def test_candidates_unique_and_tagged():
    cands = build_candidates()
    queries = [c.query for c in cands]
    assert len(queries) == len(set(queries))
    contexts = {ctx for c in cands for ctx in c.contexts}
    assert {"morning", "afternoon", "evening", "night"} <= contexts
    assert "holiday:christmas" in contexts
    # Every candidate carries attestation keywords.
    assert all(c.keywords for c in cands)


def test_candidates_have_no_negation():
    # Negation is CLAP's known failure ("instrumental not rock" retrieves
    # rock) — the composed vocabulary must never contain it.
    for c in build_candidates():
        folded = f" {_fold(c.query)} "
        for bad in (" not ", " no ", " without ", " except "):
            assert bad not in folded, c.query


# ---------------------------------------------------------------------------
# Keyword matching
# ---------------------------------------------------------------------------


def test_keyword_word_boundaries():
    assert _keyword_hit(_fold("Pop Anthems Vol. 2"), ("pop",))
    assert not _keyword_hit(_fold("Popular Classics"), ("pop",))
    assert _keyword_hit(_fold("Trip-Hop Essentials"), ("hop",))
    assert not _keyword_hit(_fold("Trip-Hop Essentials"), ("hip hop",))
    assert _keyword_hit(_fold("R&B Classics"), ("r&b",))


def test_keyword_stems():
    assert _keyword_hit(_fold("Christmas Carols"), ("carol*",))
    assert _keyword_hit(_fold("The Haunting"), ("haunt*",))
    assert not _keyword_hit(_fold("Charcoal Nights"), ("carol*",))


# ---------------------------------------------------------------------------
# Attestation + serving against a fake library
# ---------------------------------------------------------------------------


def _track_item(idx: int, genre: str | None, title: str | None = None) -> BrowseItem:
    tid = EntityId(id=f"t{idx}", type=EntityType.TRACK, source="localfiles")
    artist = Artist(
        id=EntityId(id=f"a{idx}", type=EntityType.ARTIST, source="localfiles"),
        name=f"Artist {idx}",
    )
    album = Album(
        id=EntityId(id=f"al{idx}", type=EntityType.ALBUM, source="localfiles"),
        title=f"Album {idx}",
        artist=artist,
        genres=[
            Genre(
                id=EntityId(id=genre, type=EntityType.GENRE, source="localfiles"),
                name=genre,
            )
        ]
        if genre
        else [],
    )
    track = Track(
        id=tid,
        title=title or f"Track {idx}",
        duration=180,
        album=album,
        performer=artist,
    )
    return BrowseItem(
        id=tid, name=track.title, can_browse=False, can_add=True, track=track
    )


def _card(items: list[BrowseItem]) -> BrowseItemList:
    cat = EntityId(id="ai_search:tracks", type=EntityType.CATALOG, source="localfiles")
    card = BrowseItem(
        id=cat,
        name="FROM MY LIBRARY",
        can_browse=False,
        can_add=False,
        catalog=Catalog(
            id=cat,
            title="FROM MY LIBRARY",
            sources=["localfiles"],
            preview_config=Preview(
                type=PreviewType.CARD,
                content_type=PreviewContentType.TRACK,
                items_count=len(items),
            ),
        ),
        sections=items,
    )
    return BrowseItemList(offset=0, limit=10, total=1, items=[card])


class FakeLibrary(InputModule):
    """A library module with Smart Search on: jazz-only collection."""

    def __init__(self, genre="Jazz", n=10, with_genre=True):
        self._genre = genre
        self._n = n
        self._with_genre = with_genre

    def module_name(self):
        return "localfiles"

    async def ai_search(self, query, offset=0, limit=50):
        return _card(
            [
                _track_item(i, self._genre if self._with_genre else None)
                for i in range(self._n)
            ]
        )

    async def get_indexer_status(self):
        return {"clap_audio": {"total": 100, "done": 100}}


def _engine(library, tmp_path, seed=1234):
    engine = SuggestionEngine(
        lambda: library, SearchConfig(), cache_path=str(tmp_path / "cache.json")
    )
    engine._rng.seed(seed)
    return engine


@pytest.mark.asyncio
async def test_attest_scores_by_genre(tmp_path):
    engine = _engine(FakeLibrary(), tmp_path)
    jazz = next(c for c in engine._candidates if "jazz" in c.query.split())
    metal = next(c for c in engine._candidates if "metal" in c.query)
    jazz_score, n, genre_known = await engine._attest_one(jazz)
    metal_score, _, _ = await engine._attest_one(metal)
    assert n == 10 and genre_known == 10
    assert jazz_score >= 0.8  # all hits, all-distinct artists
    assert metal_score == 0.0  # jazz results can't validate a metal query


class SilentLibrary(FakeLibrary):
    """Answers every search with nothing, whatever its counts say it holds."""

    async def ai_search(self, query, offset=0, limit=50):
        return BrowseItemList(offset=0, limit=10, total=0, items=[])


class EmptyLibrary(SilentLibrary):
    """Has no analysed track to answer with."""

    async def get_indexer_status(self):
        return {
            "indexing": {"total": 0, "done": 0, "available": True},
            "enrichment": {"total": 0, "done": 0},
        }


class UnansweringLibrary(FakeLibrary):
    """Its search stack is not up: the models are still loading."""

    def __init__(self):
        super().__init__()
        self.asked = 0

    async def ai_search(self, query, offset=0, limit=50):
        self.asked += 1
        raise RuntimeError("Searcher unavailable")


class ChangingLibrary(FakeLibrary):
    """A library whose music is replaced under a running engine."""

    def __init__(self, now=None):
        super().__init__()
        self.now = now or FakeLibrary()

    async def ai_search(self, query, offset=0, limit=50):
        return await self.now.ai_search(query, offset, limit)

    async def get_indexer_status(self):
        return await self.now.get_indexer_status()

    def capabilities(self):
        return self.now.capabilities()


async def _retest(engine):
    """One test of the library as it now is: (its fingerprint, whether the
    test settled anything)."""
    fingerprint = engine._fingerprint(await engine._indexer_status())
    return fingerprint, await engine._attest_all(fingerprint)


async def _attested_against_jazz(tmp_path):
    library = ChangingLibrary()
    engine = _engine(library, tmp_path)
    await engine._attest_all("fp-jazz")
    assert engine._attested and (tmp_path / "cache.json").exists()
    return library, engine


@pytest.mark.asyncio
async def test_attest_empty_library_discards_run(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    engine = _engine(EmptyLibrary(), tmp_path)
    await _retest(engine)
    assert not engine._attested
    assert not (tmp_path / "cache.json").exists()


@pytest.mark.asyncio
async def test_an_emptied_library_drops_the_scores_it_earned(tmp_path, monkeypatch):
    """Scores for music that is gone must not vouch for what replaces it."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)

    library.now = EmptyLibrary()
    emptied, settled = await _retest(engine)
    assert settled

    assert not engine._attested and engine._scores == {}
    assert not (tmp_path / "cache.json").exists()
    result = engine.suggest(5, now=datetime(2026, 7, 6, 9, 0))
    assert not result.attested
    assert all(s.experimental for s in result.suggestions)
    # Tested, with nothing found: not asked again until the library changes.
    assert engine._cached_fp == emptied

    restarted = _engine(library, tmp_path)
    restarted._load_cache()
    assert not restarted._attested and restarted._scores == {}


@pytest.mark.asyncio
async def test_a_search_that_cannot_answer_keeps_the_scores(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)
    scores = dict(engine._scores)
    saved = (tmp_path / "cache.json").read_bytes()

    library.now = UnansweringLibrary()
    # One unanswered probe is enough to tell.
    assert not await engine._attest_all("fp-loading")
    assert library.now.asked == 1

    assert engine._attested and engine._scores == scores
    assert (tmp_path / "cache.json").read_bytes() == saved
    assert engine.suggest(5, now=datetime(2026, 7, 6, 9, 0)).attested
    # Untested, so the next pass asks again.
    assert engine._cached_fp == "fp-jazz"


@pytest.mark.asyncio
async def test_a_search_that_falters_before_finding_a_track_proves_nothing(
    tmp_path, monkeypatch
):
    """Not that the library is empty, whatever the probes before it found."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)
    scores = dict(engine._scores)

    class Faltering(EmptyLibrary):
        asked = 0

        async def ai_search(self, query, offset=0, limit=50):
            self.asked += 1
            if self.asked == 3:
                raise TimeoutError("Searcher did not answer in time")
            return await super().ai_search(query, offset, limit)

    library.now = Faltering()
    _, settled = await _retest(engine)

    assert not settled and library.now.asked == 3
    assert engine._attested and engine._scores == scores
    assert (tmp_path / "cache.json").exists()
    assert engine._cached_fp == "fp-jazz"


@pytest.mark.asyncio
async def test_a_probe_unanswered_among_found_tracks_scores_nothing(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)

    class Hiccup(FakeLibrary):
        asked = 0

        async def ai_search(self, query, offset=0, limit=50):
            self.asked += 1
            if self.asked == 3:
                raise TimeoutError("Searcher did not answer in time")
            return await super().ai_search(query, offset, limit)

    library = Hiccup()
    engine = _engine(library, tmp_path)
    fingerprint, settled = await _retest(engine)

    assert settled and library.asked == len(engine._candidates)
    assert engine._attested and engine._cached_fp == fingerprint
    assert engine._scores[engine._candidates[2].query] == 0.0


class UnreadableLibrary(SilentLibrary):
    async def get_indexer_status(self):
        raise RuntimeError("Database service unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [SilentLibrary, UnreadableLibrary])
async def test_empty_answers_alone_do_not_make_a_library_empty(
    tmp_path, monkeypatch, silent
):
    """Its own counts must say so too: an index that cannot be read answers
    with nothing just as an empty one does."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)
    scores = dict(engine._scores)
    saved = (tmp_path / "cache.json").read_bytes()

    library.now = silent()
    _, settled = await _retest(engine)

    assert not settled
    assert engine._attested and engine._scores == scores
    assert (tmp_path / "cache.json").read_bytes() == saved
    assert engine._cached_fp == "fp-jazz"


_SCAN_ONLY = {
    "indexing": {"total": 0, "done": 0, "available": True},
    "organizing": {"total": 0, "done": 0},
}


class ShiftingLibrary(SilentLibrary):
    """Reports ``before`` until it has been searched, and ``after`` from then."""

    def __init__(self, before, after):
        super().__init__()
        self._before, self._after = before, after
        self.asked = 0

    async def ai_search(self, query, offset=0, limit=50):
        self.asked += 1
        return await super().ai_search(query, offset, limit)

    async def get_indexer_status(self):
        return self._after if self.asked else self._before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before, after",
    [
        # Its counts could not all be read as the run ended.
        ({**_SCAN_ONLY, "clap_audio": {"total": 100, "done": 100}}, _SCAN_ONLY),
        # A music folder was added during the run.
        (
            {**_SCAN_ONLY, "enrichment": {"total": 0, "done": 0}},
            {**_SCAN_ONLY, "enrichment": {"total": 40, "done": 0, "pending": 40}},
        ),
    ],
)
async def test_a_library_that_changed_while_tested_is_looked_at_again(
    tmp_path, monkeypatch, before, after
):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)
    scores = dict(engine._scores)

    library.now = ShiftingLibrary(before, after)
    _, settled = await _retest(engine)

    assert not settled
    assert engine._attested and engine._scores == scores
    assert (tmp_path / "cache.json").exists()
    assert engine._cached_fp == "fp-jazz"


@pytest.mark.asyncio
async def test_a_library_with_no_analysis_stage_to_count_is_still_found_empty(
    tmp_path, monkeypatch
):
    """Online lookups switched off and no music: only the scan is reported."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)

    library.now = ShiftingLibrary(_SCAN_ONLY, _SCAN_ONLY)
    emptied, settled = await _retest(engine)

    assert settled and engine._cached_fp == emptied
    assert not engine._attested and engine._scores == {}
    assert not (tmp_path / "cache.json").exists()


async def _until(reached, tries=300):
    for _ in range(tries):
        if reached():
            return
        await asyncio.sleep(0.01)


def _refreshing(engine, monkeypatch):
    """The engine's loop, left to wait the six hours between settled looks."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    monkeypatch.setattr("kalinka_server.suggestions._STARTUP_DELAY_S", 0)
    monkeypatch.setattr("kalinka_server.suggestions._BUSY_RECHECK_S", 0.01)
    return asyncio.create_task(engine.refresh_loop())


@pytest.mark.asyncio
async def test_a_library_with_smart_search_off_keeps_its_scores_unasked(
    tmp_path, monkeypatch
):
    class SwitchedOff(SilentLibrary):
        asked = 0

        def capabilities(self):
            return frozenset()

        async def ai_search(self, query, offset=0, limit=50):
            self.asked += 1
            return await super().ai_search(query, offset, limit)

    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    library, engine = await _attested_against_jazz(tmp_path)
    scores = dict(engine._scores)
    library.now = SwitchedOff()
    engine._cached_fp = "another library"

    refreshing = _refreshing(engine, monkeypatch)
    await asyncio.sleep(0.1)
    assert library.now.asked == 0
    assert engine._attested and engine._scores == scores
    assert (tmp_path / "cache.json").exists()

    # Switched back on, it is tested without a restart.
    library.now = FakeLibrary(genre="Metal")
    await _until(lambda: engine._scores != scores)
    refreshing.cancel()
    assert engine._attested and engine._scores != scores


@pytest.mark.asyncio
async def test_a_search_that_was_not_up_is_asked_again_within_minutes(
    tmp_path, monkeypatch
):
    """After a restore there are no saved scores to serve meanwhile."""
    library = ChangingLibrary(UnansweringLibrary())
    engine = _engine(library, tmp_path)

    refreshing = _refreshing(engine, monkeypatch)
    await _until(lambda: library.now.asked >= 3)
    assert library.now.asked >= 3 and not engine._attested

    library.now = FakeLibrary()
    await _until(lambda: engine._attested)
    refreshing.cancel()
    assert engine._attested


@pytest.mark.asyncio
async def test_tests_that_settle_nothing_thin_out_until_one_does(
    tmp_path, monkeypatch
):
    """Each costs searches: one a minute for ever would wear on a streamer
    whose search stays down."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    monkeypatch.setattr("kalinka_server.suggestions._STARTUP_DELAY_S", 0)
    waits = []
    pause = asyncio.sleep

    async def sleep(seconds):
        if seconds:
            waits.append(seconds)
        await pause(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def waited(count):
        while len(waits) < count:
            await pause(0)

    library = ChangingLibrary(UnansweringLibrary())
    engine = _engine(library, tmp_path)
    refreshing = asyncio.create_task(engine.refresh_loop())
    await waited(12)
    minute, refresh = 60, 6 * 3600
    assert waits[:12] == [minute * 2**n for n in range(9)] + [refresh] * 3
    assert library.now.asked == len(waits)

    # Tested at last, it is left until the refresh.
    library.now = FakeLibrary()
    await _until(lambda: engine._attested)
    del waits[:]
    await waited(2)
    assert waits[:2] == [refresh, refresh]

    # What settles nothing after that starts again from a minute.
    del waits[:]
    grown = {"clap_audio": {"total": 200, "done": 200}}
    library.now = ShiftingLibrary(grown, grown)
    await waited(4)
    refreshing.cancel()
    again = [w for w in waits if w != refresh]
    assert again[:2] == [minute, 2 * minute]


@pytest.mark.asyncio
async def test_an_empty_library_is_tested_once_it_has_music(tmp_path, monkeypatch):
    library = ChangingLibrary(EmptyLibrary())
    engine = _engine(library, tmp_path)

    refreshing = _refreshing(engine, monkeypatch)
    await _until(lambda: engine._cached_fp is not None)
    assert not engine._attested

    library.now = FakeLibrary()
    await _until(lambda: engine._attested)
    refreshing.cancel()
    assert engine._attested


@pytest.mark.asyncio
async def test_a_tested_library_is_left_alone_until_the_next_refresh(
    tmp_path, monkeypatch
):
    class Growing(FakeLibrary):
        asked = 0
        analysed = 100

        async def ai_search(self, query, offset=0, limit=50):
            self.asked += 1
            return await super().ai_search(query, offset, limit)

        async def get_indexer_status(self):
            return {"clap_audio": {"total": self.analysed, "done": self.analysed}}

    library = Growing()
    engine = _engine(library, tmp_path)

    refreshing = _refreshing(engine, monkeypatch)
    await _until(lambda: engine._attested)
    library.analysed += 1
    await asyncio.sleep(0.1)
    refreshing.cancel()
    assert library.asked == len(engine._candidates)


@pytest.mark.asyncio
async def test_scores_saved_for_another_library_do_not_outlive_a_retest(
    tmp_path, monkeypatch
):
    """What a start finds when the music folders were removed meanwhile."""
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    monkeypatch.setattr("kalinka_server.suggestions._STARTUP_DELAY_S", 0)
    await _attested_against_jazz(tmp_path)

    engine = _engine(EmptyLibrary(), tmp_path)
    refreshing = asyncio.create_task(engine.refresh_loop())
    for _ in range(200):
        if not (tmp_path / "cache.json").exists():
            break
        await asyncio.sleep(0.01)
    refreshing.cancel()

    assert not engine._attested and engine._scores == {}
    assert not (tmp_path / "cache.json").exists()


@pytest.mark.asyncio
async def test_attest_low_metadata_serves_unvalidated(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    engine = _engine(FakeLibrary(with_genre=False), tmp_path)
    await engine._attest_all("fp")
    assert engine._attested and engine._low_metadata
    result = engine.suggest(5, now=datetime(2026, 7, 6, 9, 0))
    assert not result.attested
    assert len(result.suggestions) == 5
    assert all(s.experimental for s in result.suggestions)


@pytest.mark.asyncio
async def test_serving_validated_pool(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    engine = _engine(FakeLibrary(), tmp_path)
    await engine._attest_all("fp")
    assert engine._attested and not engine._low_metadata

    # Ordinary July morning: daypart context only. The jazz-only library
    # validates exactly the 3 morning jazz variants, so count=4 is 3
    # validated + the one experimental slot.
    result = engine.suggest(4, now=datetime(2026, 7, 6, 9, 0))
    assert result.attested
    assert len(result.suggestions) == 4
    experimental = [s for s in result.suggestions if s.experimental]
    validated = [s for s in result.suggestions if not s.experimental]
    assert len(experimental) == 1  # exactly one serendipity slot
    assert experimental[0] is result.suggestions[-1]
    assert validated  # jazz candidates cleared the threshold
    for s in validated:
        assert s.context == "morning"
        assert s.score is not None and s.score >= engine._cfg.suggest_min_score / 100


@pytest.mark.asyncio
async def test_holiday_context_served_in_window(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)

    class ChristmasJazzLibrary(FakeLibrary):
        async def ai_search(self, query, offset=0, limit=50):
            titles = ["Jingle Bells", "Silent Night", "White Christmas"]
            return _card(
                [
                    _track_item(i, "Jazz", title=titles[i % len(titles)])
                    for i in range(10)
                ]
            )

    engine = _engine(ChristmasJazzLibrary(), tmp_path)
    await engine._attest_all("fp")

    december = engine.suggest(6, now=datetime(2026, 12, 10, 9, 0))
    assert any(s.context == "holiday:christmas" for s in december.suggestions)

    july = engine.suggest(6, now=datetime(2026, 7, 6, 9, 0))
    assert not any(s.context.startswith("holiday:") for s in july.suggestions)


@pytest.mark.asyncio
async def test_unattested_engine_serves_experimental(tmp_path):
    engine = _engine(None, tmp_path)
    result = engine.suggest(4, now=datetime(2026, 7, 6, 20, 0))
    assert not result.attested
    assert len(result.suggestions) == 4
    assert all(s.experimental for s in result.suggestions)
    assert all(s.context == "evening" for s in result.suggestions)


@pytest.mark.asyncio
async def test_no_library_ignores_stale_cache(tmp_path, monkeypatch):
    # Scores persisted while a library module was enabled must not filter
    # the pool after the module is disabled: a Jamendo-only user would get
    # chips suppressed by a library that is no longer searched.
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    enabled = _engine(FakeLibrary(), tmp_path)
    await enabled._attest_all("fp-1")
    assert (tmp_path / "cache.json").exists()

    disabled = _engine(None, tmp_path)
    refreshing = asyncio.create_task(disabled.refresh_loop())
    await asyncio.sleep(0)
    refreshing.cancel()
    assert not disabled._attested and disabled._scores == {}
    result = disabled.suggest(4, now=datetime(2026, 7, 6, 20, 0))
    assert not result.attested
    assert all(s.experimental for s in result.suggestions)


@pytest.mark.asyncio
async def test_cache_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    engine = _engine(FakeLibrary(), tmp_path)
    await engine._attest_all("fp-1")

    fresh = _engine(FakeLibrary(), tmp_path)
    fresh._load_cache()
    assert fresh._attested
    assert fresh._cached_fp == "fp-1"
    assert fresh._scores == engine._scores


def test_cache_version_mismatch_ignored(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text(
        '{"data_version": %d, "fingerprint": "x", "scores": {"q": 1.0}}'
        % (DATA_VERSION + 1)
    )
    engine = SuggestionEngine(lambda: None, SearchConfig(), cache_path=str(path))
    engine._load_cache()
    assert not engine._attested and engine._scores == {}


@pytest.mark.asyncio
async def test_count_one_serves_validated_not_experimental(tmp_path, monkeypatch):
    # The experimental slot must never starve the only slot: count=1 with a
    # validated pool returns a validated pick, and during a holiday window
    # the guaranteed holiday slot still applies.
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)

    class ChristmasJazzLibrary(FakeLibrary):
        async def ai_search(self, query, offset=0, limit=50):
            titles = ["Jingle Bells", "Silent Night", "White Christmas"]
            return _card(
                [
                    _track_item(i, "Jazz", title=titles[i % len(titles)])
                    for i in range(10)
                ]
            )

    engine = _engine(ChristmasJazzLibrary(), tmp_path)
    await engine._attest_all("fp")

    july = engine.suggest(1, now=datetime(2026, 7, 6, 9, 0))
    assert len(july.suggestions) == 1
    assert not july.suggestions[0].experimental

    december = engine.suggest(1, now=datetime(2026, 12, 10, 9, 0))
    assert len(december.suggestions) == 1
    assert not december.suggestions[0].experimental
    assert december.suggestions[0].context == "holiday:christmas"


def test_count_clamped(tmp_path):
    engine = _engine(None, tmp_path)
    assert len(engine.suggest(0, now=datetime(2026, 7, 6, 9, 0)).suggestions) == 1
    assert len(engine.suggest(500, now=datetime(2026, 7, 6, 9, 0)).suggestions) <= 32


@pytest.mark.asyncio
async def test_a_library_that_arrives_later_is_attested(tmp_path, monkeypatch):
    monkeypatch.setattr("kalinka_server.suggestions._ATTEST_GAP_S", 0)
    monkeypatch.setattr("kalinka_server.suggestions._BUSY_RECHECK_S", 0)
    monkeypatch.setattr("kalinka_server.suggestions._STARTUP_DELAY_S", 0)
    library = {"now": None}
    engine = SuggestionEngine(
        lambda: library["now"], SearchConfig(), cache_path=str(tmp_path / "cache.json")
    )
    engine._rng.seed(1234)
    refreshing = asyncio.create_task(engine.refresh_loop())
    await asyncio.sleep(0.01)
    assert not engine._attested

    library["now"] = FakeLibrary()
    for _ in range(200):
        if engine._attested:
            break
        await asyncio.sleep(0.01)
    refreshing.cancel()

    assert engine._attested
