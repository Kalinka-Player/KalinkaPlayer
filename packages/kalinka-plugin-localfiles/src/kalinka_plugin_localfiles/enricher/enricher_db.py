import os
import json
from pathlib import Path
import aiosqlite
import logging
import time
from typing import List, Dict, Optional, Any, Tuple

from ..album_stats_db import AlbumStatsDb
from ..config_model import LocalFilesConfig
from ..resolution.provenance_db import ProvenanceDb
from ..resolution.resolver import FILENAME, GUESSED, OBSERVED, TAG_CONSENSUS
from ..worker_utils import retry_db_locked, stage_status
from .acoustid_keys import STATE_KEY as ACOUSTID_REFUSAL_KEY
from .acoustid_keys import AcoustIdRefusal, refusal_on_record
from .mb_copy_state import STATE_KEY as MUSICBRAINZ_COPY_KEY
from .mb_copy_state import CopyStatus

logger = logging.getLogger(__name__.split(".")[-1])

# Key under which the enrichment fingerprint is stored in ``enricher_state``.
ENRICHMENT_FINGERPRINT_KEY = "enrichment_fingerprint"

#: When a row that settled without a source's answer is asked again: an hour
#: after the first time, doubling while the source stays silent, up to a week.
RETRY_FIRST_DELAY = 3600.0
RETRY_MAX_DELAY = 7 * 24 * 3600.0

#: The table an entity id's prefix names.
_RETRY_TABLES = {"artist": "artists", "album": "albums", "track": "tracks"}


#: Ids per statement, well under SQLite's oldest bound-variable limit.
_ID_CHUNK = 500


def _retry_table(entity_id: str) -> Optional[str]:
    return _RETRY_TABLES.get(entity_id.split("_", 1)[0])


def _chunks(ids: List[str]):
    for start in range(0, len(ids), _ID_CHUNK):
        part = ids[start:start + _ID_CHUNK]
        yield part, ",".join("?" * len(part))


def _has_local_artist(raw_tags, cue_tracks) -> Optional[bool]:
    """Unknown evidence is not proof that the file was untagged."""
    if raw_tags is None:
        return None
    try:
        tags = json.loads(raw_tags)
        cue = json.loads(cue_tracks) if cue_tracks else {}
        return bool(tags.get("artist") or tags.get("TPE1") or cue.get("artist"))
    except (ValueError, TypeError, AttributeError):
        return None


#: The MusicBrainz id the tracks carrying one agree on: the most common,
#: when at least two in three of them carry it. A library tagged in parts,
#: or by two taggers that disagree, names no one.
_TAG_CONSENSUS = """(
    SELECT {value} FROM tracks t JOIN track_evidence e ON e.track_id = t.id
    WHERE {carriers}
    GROUP BY 1
    HAVING COUNT(*) * 3 >= 2 * (
        SELECT COUNT(*) FROM tracks t JOIN track_evidence e ON e.track_id = t.id
        WHERE {carriers}
    )
    ORDER BY COUNT(*) DESC
    LIMIT 1
)"""


@retry_db_locked
class AsyncEnricherDb(ProvenanceDb, AlbumStatsDb):
    """
    Asynchronous database manager specifically for the metadata enricher.
    Handles operations required for enrichment of music metadata.
    """

    def __init__(self, config: LocalFilesConfig):
        self.db_path = Path(config.db_path).expanduser().resolve()
        self.artwork_path = Path(config.artwork_path).expanduser().resolve()
        self._columns_cache: Dict[str, set] = {}

        # Ensure directories exist
        db_dir = os.path.dirname(self.db_path)
        if db_dir:  # Only create directory if path is not empty
            os.makedirs(db_dir, exist_ok=True)
        os.makedirs(self.artwork_path, exist_ok=True)
        os.makedirs(os.path.join(self.artwork_path, "album"), exist_ok=True)
        os.makedirs(os.path.join(self.artwork_path, "artist"), exist_ok=True)

    async def save_fingerprint(
        self, track_id: str, fingerprint: str, duration: float, read_at: float
    ) -> None:
        """Keep a track's chromaprint for :meth:`get_fingerprint`, whether or
        not the track has evidence on record yet.

        @param duration The length in seconds it is looked up with.
        @param read_at When reading the file began, as a Unix time.
        """
        async with self._open() as conn:
            await conn.execute(
                """
                INSERT INTO track_evidence
                    (track_id, fingerprint, fp_duration, fp_computed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(track_id) DO UPDATE SET
                    fingerprint    = excluded.fingerprint,
                    fp_duration    = excluded.fp_duration,
                    fp_computed_at = excluded.fp_computed_at
                """,
                (track_id, fingerprint, duration, int(read_at)),
            )
            await conn.commit()

    async def get_fingerprint(self, track_id: str) -> Optional[Tuple[str, float]]:
        """The track's stored fingerprint and the length it goes with, or
        None when it has none or its file was indexed again after it was
        read."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT fingerprint, fp_duration FROM track_evidence "
                "WHERE track_id = ? AND fingerprint != '' AND fp_duration > 0 "
                "AND fp_computed_at > updated_at",
                (track_id,),
            )
            row = await cursor.fetchone()
        return (row[0], row[1]) if row else None

    async def set_acoustid_refusal(self, refusal: Optional[AcoustIdRefusal]) -> None:
        """Record why AcoustID refuses the keys, or that it serves them again.

        Kept in the library so the settings page, which runs in another
        process, can say so.
        """
        async with self._open() as conn:
            if refusal is None:
                await conn.execute(
                    "DELETE FROM enricher_state WHERE key = ?",
                    (ACOUSTID_REFUSAL_KEY,),
                )
            else:
                await conn.execute(
                    "INSERT INTO enricher_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (ACOUSTID_REFUSAL_KEY, refusal.value),
                )
            await conn.commit()

    async def reopen_owed_lookups(self, limit: int) -> int:
        """Reopen up to ``limit`` of the tracks that settled without the lookup
        they needed, the longest waiting first; returns how many.

        One still on its way through a pass stays remembered, as it may yet
        settle without its lookup.
        """
        async with self._open() as conn:
            await conn.execute(
                "DELETE FROM acoustid_owed "
                "WHERE track_id NOT IN (SELECT id FROM tracks)"
            )
            cursor = await conn.execute(
                "SELECT o.track_id FROM acoustid_owed o "
                "JOIN tracks t ON t.id = o.track_id WHERE t.enriched != 0 "
                "ORDER BY o.rowid LIMIT ?",
                (limit,),
            )
            settled = [row[0] for row in await cursor.fetchall()]
            for part, marks in _chunks(settled):
                await conn.execute(
                    f"UPDATE tracks SET enriched = 0 WHERE id IN ({marks})", part
                )
                await conn.execute(
                    f"DELETE FROM acoustid_owed WHERE track_id IN ({marks})", part
                )
            await conn.commit()
        return len(settled)

    async def set_musicbrainz_copy(self, status: Optional[CopyStatus]) -> None:
        """Record how the local copy of MusicBrainz stands, for the settings
        page; None when it has no use."""
        async with self._open() as conn:
            if status is None:
                await conn.execute(
                    "DELETE FROM enricher_state WHERE key = ?", (MUSICBRAINZ_COPY_KEY,)
                )
            else:
                await conn.execute(
                    "INSERT INTO enricher_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (MUSICBRAINZ_COPY_KEY, status.to_record()),
                )
            await conn.commit()

    async def owe_acoustid_lookup(self, track_id: str) -> None:
        """Note a track that settles without the fingerprint lookup it needed."""
        async with self._open() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO acoustid_owed (track_id) VALUES (?)",
                (track_id,),
            )
            await conn.commit()

    async def get_acoustid_refusal(self) -> Optional[AcoustIdRefusal]:
        """Why AcoustID refused the keys when it was last asked, if it did."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT value FROM enricher_state WHERE key = ?",
                (ACOUSTID_REFUSAL_KEY,),
            )
            row = await cursor.fetchone()
        return refusal_on_record(row[0] if row else None)

    async def get_stored_fingerprint(self) -> Optional[Tuple[str, int]]:
        """Some track's fingerprint and duration, enough to put a lookup to
        AcoustID without reading a file.

        Another track's each time, as far as chance has it: one that AcoustID
        cannot make sense of must not be the only one it is ever asked about.
        """
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT e.fingerprint, t.duration FROM track_evidence e "
                "JOIN tracks t ON t.id = e.track_id "
                "WHERE e.fingerprint != '' AND t.duration > 0 "
                "ORDER BY RANDOM() LIMIT 1"
            )
            row = await cursor.fetchone()
        return (row[0], row[1]) if row else None

    async def get_track_artist_origin(self, track_id: str) -> Optional[Dict]:
        """The evidence assigning this file to an artist, not naming that artist.

        A text search can identify a shared artist row called "Track" without
        proving that an untagged file belongs to that artist. Old databases
        lack the relationship origin; their captured tags supply the fallback.
        """
        origin = await self.get_resolved_origin("track", track_id, "artist_id")
        if origin:
            return origin
        async with self._open() as conn:
            row = await (await conn.execute(
                "SELECT e.raw_tags, e.cue_tracks, ar.tier FROM tracks t "
                "JOIN track_evidence e ON e.track_id=t.id "
                "LEFT JOIN resolved_origin ar ON ar.entity_type='artist' "
                "AND ar.entity_id=t.artist_id AND ar.field='name' WHERE t.id=?",
                (track_id,),
            )).fetchone()
        if row:
            tagged = _has_local_artist(row[0], row[1])
            if tagged:
                return {"source": TAG_CONSENSUS, "tier": OBSERVED}
            if tagged is False and row[2] in (GUESSED, "inferred"):
                return {"source": FILENAME, "tier": GUESSED}
        return None

    async def get_track_by_id(self, track_id: str) -> Optional[Dict]:
        """Get track information by ID"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                """
                SELECT t.*, a.title as album_title, ar.name as artist_name 
                FROM tracks t
                LEFT JOIN albums a ON t.album_id = a.id
                LEFT JOIN artists ar ON t.artist_id = ar.id
                WHERE t.id = ?
            """,
                (track_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_tracks_by_ids(self, track_ids: List[str]) -> List[Dict]:
        """Get track information by IDs"""
        if not track_ids:
            return []

        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            placeholders = ", ".join("?" for _ in track_ids)
            await cursor.execute(
                f"""
                SELECT t.*, a.title as album_title, ar.name as artist_name 
                FROM tracks t
                LEFT JOIN albums a ON t.album_id = a.id
                LEFT JOIN artists ar ON t.artist_id = ar.id
                WHERE t.id IN ({placeholders})
            """,
                track_ids,
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_artist_by_id(self, artist_id: str) -> Optional[Dict]:
        """Get artist information by ID"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute("SELECT * FROM artists WHERE id = ?", (artist_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_artist_by_mbid(self, mbid: str) -> Optional[Dict]:
        """Get artist information by MusicBrainz ID"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT * FROM artists WHERE mbid = ? LIMIT 1", (mbid,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_album_by_id(self, album_id: str) -> Optional[Dict]:
        """Get album information by ID"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                """
                SELECT a.*, ar.name as artist_name
                FROM albums a
                LEFT JOIN artists ar ON a.artist_id = ar.id
                WHERE a.id = ?
            """,
                (album_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_album_by_mbid(self, mbid: str) -> Optional[Dict]:
        """Get album information by MusicBrainz ID"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                """
                SELECT a.*, ar.name as artist_name
                FROM albums a
                LEFT JOIN artists ar ON a.artist_id = ar.id
                WHERE a.mbid = ? LIMIT 1
                """,
                (mbid,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    @staticmethod
    async def _reset_failed_rows(cursor) -> Dict[str, int]:
        """Re-open every row that a changed enrichment setup deserves another
        attempt at, flipping it back to ``enriched=0`` (no commit). Returns
        per-entity row counts.

        Two populations qualify:

        * ``enriched=2`` (FAILED) — a required local field never resolved.
        * ``enriched=1`` with **no external identity** (``mbid`` empty) — a row
          that is ENRICHED *local-only* (Phase 2e): local resolution succeeded
          but no external match was found. Since 2e these are no longer FAILED,
          so without this they would never be re-matched when a matcher
          improves — restoring the pre-2e "retry the unmatched on a matcher
          change" behaviour for artists/tracks (albums were partly covered via
          the generated-art sweep below).

        Matched tracks whose fingerprint supplied a title but left a guessed
        artist association are retried too. Tagged, pinned and verified artist
        associations are left alone.

        Albums carrying *generated* artwork are re-opened too, with the cover
        cleared: a changed setup may now find a real cover the generated one
        would mask (art plugins skip albums whose ``image_url`` is set). If
        nothing better turns up, the generator re-derives the identical cover.

        """
        counts: Dict[str, int] = {"artists": 0, "albums": 0, "tracks": 0}
        await cursor.execute(
            "UPDATE albums SET enriched = 0, image_url = NULL, "
            "image_generated = 0 WHERE image_generated = 1"
        )
        counts["albums"] = cursor.rowcount or 0
        for table in ("artists", "albums", "tracks"):
            await cursor.execute(
                f"UPDATE {table} SET enriched = 0 WHERE enriched = 2 "
                f"OR (enriched = 1 AND (mbid IS NULL OR mbid = ''))"
            )
            counts[table] += cursor.rowcount or 0

        # Earlier AcoustID passes accepted the recording but kept a guessed
        # artist after a text search promoted the shared artist's name. Retry
        # only those untagged associations, preserving tags and verified ones.
        await cursor.execute(
            "SELECT t.id, e.raw_tags, e.cue_tracks FROM tracks t "
            "JOIN track_evidence e ON e.track_id=t.id "
            "JOIN resolved_origin title ON title.entity_type='track' "
            "AND title.entity_id=t.id AND title.field='title' "
            "JOIN resolved_origin artist ON artist.entity_type='artist' "
            "AND artist.entity_id=t.artist_id AND artist.field='name' "
            "LEFT JOIN resolved_origin relation ON relation.entity_type='track' "
            "AND relation.entity_id=t.id AND relation.field='artist_id' "
            "WHERE t.enriched != 0 AND title.source LIKE 'acoustid:%' "
            "AND artist.tier IN ('guessed','inferred') "
            "AND (relation.tier IS NULL OR relation.tier='guessed')"
        )
        retry = [
            (row[0],) for row in await cursor.fetchall()
            if _has_local_artist(row[1], row[2]) is False
        ]
        if retry:
            await cursor.executemany("UPDATE tracks SET enriched=0 WHERE id=?", retry)
            counts["tracks"] += len(retry)
        return counts

    async def reset_failed_to_retry(self) -> Dict[str, int]:
        """Flip every ``enriched=2`` (FAILED) row back to ``enriched=0`` so
        the next enrichment pass picks it up. Unconditional — see
        :meth:`reset_failed_for_fingerprint` for the gated variant the
        enricher actually uses at startup.

        Returns row counts per entity for logging.
        """
        async with self._open() as conn:
            cursor = await conn.cursor()
            counts = await self._reset_failed_rows(cursor)
            await conn.commit()
        return counts

    async def get_enrichment_fingerprint(self) -> Optional[str]:
        """Return the enrichment fingerprint stored on the previous run,
        or ``None`` if none has been recorded yet."""
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT value FROM enricher_state WHERE key = ?",
                (ENRICHMENT_FINGERPRINT_KEY,),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def schedule_retries(self, entity_ids, now: Optional[float] = None) -> None:
        """Ask again later about rows that settled without a source's answer.

        A row settling for what did answer is right while a source is down,
        but without this nothing ever asks that source again: the row is
        closed, and only a change of setup reopens it.
        """
        ids = [i for i in entity_ids if _retry_table(i)]
        if not ids:
            return
        now = time.time() if now is None else now
        async with self._open() as conn:
            cursor = await conn.cursor()
            attempts = {}
            for part, marks in _chunks(ids):
                await cursor.execute(
                    f"SELECT entity_id, attempts FROM enrichment_retries "
                    f"WHERE entity_id IN ({marks})",
                    part,
                )
                attempts.update({row[0]: row[1] for row in await cursor.fetchall()})
            rows = []
            for entity_id in ids:
                tried = attempts.get(entity_id, 0)
                delay = min(RETRY_FIRST_DELAY * 2**tried, RETRY_MAX_DELAY)
                rows.append((entity_id, tried + 1, now + delay))
            await cursor.executemany(
                "INSERT INTO enrichment_retries (entity_id, attempts, retry_at) "
                "VALUES (?, ?, ?) ON CONFLICT(entity_id) DO UPDATE SET "
                "attempts = excluded.attempts, retry_at = excluded.retry_at",
                rows,
            )
            await conn.commit()

    async def reopen_due_retries(self, now: Optional[float] = None) -> List[str]:
        """Reopen the rows whose retry is due; returns their ids.

        Entries stay until the row settles without a source keeping it
        waiting, so a row that settles for an outage again waits longer next
        time.
        """
        now = time.time() if now is None else now
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT entity_id FROM enrichment_retries WHERE retry_at <= ?",
                (now,),
            )
            due = [row[0] for row in await cursor.fetchall()]
            gone = set()
            for table in set(_RETRY_TABLES.values()):
                ids = [i for i in due if _retry_table(i) == table]
                for part, marks in _chunks(ids):
                    await cursor.execute(
                        f"SELECT id FROM {table} WHERE id IN ({marks})", part
                    )
                    present = {row[0] for row in await cursor.fetchall()}
                    gone.update(set(part) - present)
                    await cursor.execute(
                        f"UPDATE {table} SET enriched = 0 "
                        f"WHERE enriched != 0 AND id IN ({marks})",
                        part,
                    )
            # A row the pass never reaches must not stay due, or the enricher
            # would wake for it at once, again and again.
            for part, marks in _chunks(due):
                await cursor.execute(
                    f"UPDATE enrichment_retries SET retry_at = ? "
                    f"WHERE entity_id IN ({marks})",
                    [now + RETRY_FIRST_DELAY, *part],
                )
            for part, marks in _chunks(sorted(gone)):
                await cursor.execute(
                    f"DELETE FROM enrichment_retries WHERE entity_id IN ({marks})",
                    part,
                )
            await conn.commit()
        return [i for i in due if i not in gone]

    async def forget_settled_retries(self, entity_ids) -> List[str]:
        """End the schedules of those of ``entity_ids`` whose rows are no
        longer pending; returns their ids."""
        settled = []
        async with self._open() as conn:
            cursor = await conn.cursor()
            for table in set(_RETRY_TABLES.values()):
                ids = sorted(i for i in entity_ids if _retry_table(i) == table)
                for part, marks in _chunks(ids):
                    await cursor.execute(
                        f"SELECT id FROM {table} "
                        f"WHERE enriched != 0 AND id IN ({marks})",
                        part,
                    )
                    settled.extend(row[0] for row in await cursor.fetchall())
            for part, marks in _chunks(settled):
                await cursor.execute(
                    f"DELETE FROM enrichment_retries WHERE entity_id IN ({marks})",
                    part,
                )
            await conn.commit()
        return settled

    async def next_retry_at(self) -> Optional[float]:
        """When the soonest scheduled retry is due, as a Unix time."""
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute("SELECT MIN(retry_at) FROM enrichment_retries")
            row = await cursor.fetchone()
            return row[0] if row and row[0] is not None else None

    async def record_source_removal(self, previous: str, current: str) -> None:
        """Remember a disconnect without reopening rows or masking another change."""
        async with self._open() as conn:
            await conn.execute(
                "UPDATE enricher_state SET value = ? WHERE key = ? AND value = ?",
                (current, ENRICHMENT_FINGERPRINT_KEY, previous),
            )
            await conn.commit()

    async def reset_failed_for_fingerprint(
        self, fingerprint: str
    ) -> Optional[Dict[str, int]]:
        """Gated FAILED-row reset, run once at enricher-process startup.

        Reset previously-FAILED rows back to NOT_ENRICHED *only* when
        ``fingerprint`` differs from the one recorded on the last run
        (or none is recorded yet — first run after this feature ships,
        or a fresh DB), then persist ``fingerprint``. The fingerprint
        encodes the active plugin set, each plugin's
        ``ENRICHER_VERSION``, and its match-affecting config (see
        ``MetadataEnricher.compute_fingerprint``), so a reset happens
        exactly when the enrichment setup changed in a way that could
        flip a FAILED row to enriched — not on every restart.

        Read, reset and store run in a single transaction so a crash
        can't leave the fingerprint advanced while the rows stay FAILED.

        Artists that ended up with no picture are re-opened here too, and
        only here. An artist MusicBrainz identified is ENRICHED and carries
        an mbid, so none of the shared rules reaches it — which made a
        broken image source permanent, closing every artist it was asked
        about for good. Unlike a generated album cover, there is nothing to
        clear that would stop the rule matching again, so it belongs on the
        one path that fires once per change of setup rather than on the
        unconditional sweep.

        Returns the per-entity reset counts when a reset happened, or
        ``None`` when the fingerprint was unchanged and FAILED rows were
        left intact.
        """
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT value FROM enricher_state WHERE key = ?",
                (ENRICHMENT_FINGERPRINT_KEY,),
            )
            row = await cursor.fetchone()
            stored = row[0] if row else None
            if stored == fingerprint:
                return None

            counts = await self._reset_failed_rows(cursor)
            await cursor.execute(
                "UPDATE artists SET enriched = 0 WHERE enriched != 0 "
                "AND (image_url IS NULL OR image_url = '') "
                "AND id != 'unknown_artist'"
            )
            counts["artists"] += cursor.rowcount or 0
            await cursor.execute(
                "INSERT INTO enricher_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (ENRICHMENT_FINGERPRINT_KEY, fingerprint),
            )
            await conn.commit()
        return counts

    async def get_album_track_titles(self, album_id: str) -> List[str]:
        """Titles of an album's tracks in disc/track order.

        Feeds the procedural artwork generator's fallback album-family
        signature, so the ordering must be deterministic.
        """
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                """
                SELECT title FROM tracks
                WHERE album_id = ?
                ORDER BY disc_number, track_number, title
                """,
                (album_id,),
            )
            rows = await cursor.fetchall()
            return [row[0] for row in rows if row[0]]

    async def get_album_track_paths(self, album_id: str) -> List[str]:
        """Every file path on an album, so its naming can be judged as a set."""
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT file_path FROM tracks WHERE album_id = ?", (album_id,)
            )
            return [row[0] for row in await cursor.fetchall() if row[0]]

    async def get_artist_album_paths(self, artist_id: str) -> List[str]:
        """The files of an artist's own albums, in path order. A compilation
        or a loose track's folder is not the artist's."""
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT t.file_path FROM tracks t JOIN albums a ON a.id = t.album_id "
                "WHERE a.artist_id = ? AND a.id != 'unknown_album' "
                "ORDER BY t.file_path",
                (artist_id,),
            )
            return [row[0] for row in await cursor.fetchall() if row[0]]

    async def get_artist_pictures(self, folders: List[str]) -> Dict[str, str]:
        """The artist picture the last scan recorded in each of ``folders``
        that has one, by folder."""
        pictures: Dict[str, str] = {}
        async with self._open() as conn:
            cursor = await conn.cursor()
            for part, marks in _chunks(list(dict.fromkeys(folders))):
                await cursor.execute(
                    f"SELECT folder, path FROM artist_pictures WHERE folder IN ({marks})",
                    part,
                )
                pictures.update({row[0]: row[1] for row in await cursor.fetchall()})
        return pictures

    async def forget_artist_picture(self, folder: str) -> None:
        """Drop a recorded picture that is no longer there."""
        async with self._open() as conn:
            await conn.execute("DELETE FROM artist_pictures WHERE folder = ?", (folder,))
            await conn.commit()

    async def get_artist_titles(self, artist_id: str, limit: int = 200) -> List[str]:
        """The album and track titles an artist has in the library, albums
        first: what a namesake in another catalogue can be told apart by."""
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT title FROM albums WHERE artist_id = ? "
                "AND id != 'unknown_album' ORDER BY title",
                (artist_id,),
            )
            albums = [row[0] for row in await cursor.fetchall() if row[0]]
            await cursor.execute(
                "SELECT DISTINCT title FROM tracks WHERE artist_id = ? "
                "ORDER BY title LIMIT ?",
                (artist_id, limit),
            )
            tracks = [row[0] for row in await cursor.fetchall() if row[0]]
        return list(dict.fromkeys(albums + tracks))

    async def get_album_track_tags(self, album_id: str) -> List[Dict]:
        """Decoded ``raw_tags`` for each of an album's tracks — the evidence
        tag-consensus (§6.5) reads to derive the album's origin/era fields.
        Skips tracks with no or unparseable tags."""
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT e.raw_tags FROM tracks t "
                "JOIN track_evidence e ON e.track_id = t.id "
                "WHERE t.album_id = ? AND e.raw_tags IS NOT NULL",
                (album_id,),
            )
            out: List[Dict] = []
            for (raw,) in await cursor.fetchall():
                try:
                    tags = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(tags, dict):
                    out.append(tags)
            return out

    async def get_album_tracks_for_alignment(self, album_id: str) -> List[Dict]:
        """An album's tracks in play order — the local side of the tracklist
        alignment (Phase 3), so the order must match the release's."""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT id, title, duration FROM tracks WHERE album_id = ? "
                "ORDER BY disc_number, track_number, title",
                (album_id,),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def save_release_candidates(
        self, album_id: str, provider: str, candidates: List[Dict]
    ) -> None:
        """Upsert the scored release candidates for an album (Phase 3).

        Each candidate carries release_id, rg_id, score, coverage, track_map
        (dict, stored as JSON) and status. Recorded even when not accepted, so a
        later pass or review can see what was considered and why.
        """
        if not candidates:
            return
        async with self._open() as conn:
            await conn.executemany(
                """
                INSERT INTO release_candidates
                    (album_id, provider, release_id, rg_id, score, coverage,
                     track_map, status, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(album_id, provider, release_id) DO UPDATE SET
                    rg_id = excluded.rg_id,
                    score = excluded.score,
                    coverage = excluded.coverage,
                    track_map = excluded.track_map,
                    status = excluded.status,
                    fetched_at = excluded.fetched_at
                """,
                [
                    (
                        album_id, provider, c["release_id"], c.get("rg_id"),
                        float(c.get("score") or 0.0), float(c.get("coverage") or 0.0),
                        json.dumps(c.get("track_map") or {}),
                        c.get("status", "candidate"), int(time.time()),
                    )
                    for c in candidates
                ],
            )
            await conn.commit()

    async def get_release_group_for_release(self, release_id: str) -> Optional[str]:
        """The release-group mbid recorded for a release, or None.

        Keyed on the release rather than the album's accepted candidate: a
        candidate is only marked accepted at ``TRACKLIST_ACCEPT_COVERAGE``,
        while the album's ``mbid`` is committed regardless — so an album can
        carry a release id that no accepted row mentions.
        """
        async with self._open() as conn:
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT rg_id FROM release_candidates "
                "WHERE release_id = ? AND rg_id IS NOT NULL LIMIT 1",
                (release_id,),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def get_accepted_release_candidate(self, album_id: str) -> Optional[Dict]:
        """The album's accepted release candidate with its ``track_map`` decoded,
        or None if none was accepted (Phase 3). An unparseable map degrades to
        empty rather than raising — callers fall back to per-track matching."""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                "SELECT release_id, rg_id, score, coverage, track_map "
                "FROM release_candidates "
                "WHERE album_id = ? AND status = 'accepted' "
                "ORDER BY score DESC LIMIT 1",
                (album_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            out = dict(row)
            try:
                out["track_map"] = json.loads(out["track_map"] or "{}")
            except (ValueError, TypeError):
                out["track_map"] = {}
            return out

    async def get_non_enriched_artists(self, limit: int = 50) -> List[Dict]:
        """Artists that haven't been enriched yet, each with the
        ``tag_artist_id`` its tracks' own tags agree on, if any (see
        :data:`_TAG_CONSENSUS`)."""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                f"""
                SELECT ar.*, {_TAG_CONSENSUS.format(
                    value="json_extract(e.mb_artist_ids, '$[0]')",
                    carriers="t.artist_id = ar.id "
                    "AND json_array_length(e.mb_artist_ids) = 1",
                )} AS tag_artist_id
                FROM artists ar
                WHERE ar.enriched = 0
                  AND ar.id != 'unknown_artist'
                LIMIT ?
            """,
                (limit,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_non_enriched_albums(self, limit: int = 50) -> List[Dict]:
        """Get albums that haven't been enriched yet"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                f"""
                SELECT a.*, ar.name as artist_name, {_TAG_CONSENSUS.format(
                    value="e.mb_release_id",
                    carriers="t.album_id = a.id AND e.mb_release_id IS NOT NULL",
                )} AS tag_release_id
                FROM albums a
                JOIN artists ar ON a.artist_id = ar.id
                WHERE a.enriched = 0 AND a.id != 'unknown_album'
                LIMIT ?
            """,
                (limit,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_non_enriched_tracks(self, limit: int = 50) -> List[Dict]:
        """Get tracks that haven't been enriched yet"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            await cursor.execute(
                """
                SELECT t.*, a.title as album_title, ar.name as artist_name,
                       e.mb_recording_id as tag_recording_id
                FROM tracks t
                LEFT JOIN albums a ON t.album_id = a.id
                LEFT JOIN artists ar ON t.artist_id = ar.id
                LEFT JOIN track_evidence e ON e.track_id = t.id
                WHERE t.enriched = 0
                LIMIT ?
            """,
                (limit,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_enrichment_coverage(self) -> Dict:
        """Aggregate enrichment progress across artists + albums + tracks,
        in the same shape as the embedder's per-stage coverage
        (``enriched`` values per EnrichmentStatus: 1 = done, 2 = failed,
        0 = pending; the enricher pulls one item at a time, so there is no
        separate in-progress state).

        Each count mirrors the WHERE clause of the matching
        ``get_non_enriched_*`` picker above — anything the picker can never
        select (sentinel rows, albums with a dangling artist_id) must not be
        counted, or the stage would read as pending forever."""
        queries = (
            ("SELECT COUNT(*), SUM(enriched = 1), SUM(enriched = 2) "
             "FROM artists WHERE id != ?", ("unknown_artist",)),
            ("SELECT COUNT(*), SUM(a.enriched = 1), SUM(a.enriched = 2) "
             "FROM albums a JOIN artists ar ON a.artist_id = ar.id "
             "WHERE a.id != ?", ("unknown_album",)),
            ("SELECT COUNT(*), SUM(enriched = 1), SUM(enriched = 2) "
             "FROM tracks", ()),
        )
        total = done = failed = 0
        async with self._open() as conn:
            cursor = await conn.cursor()
            for sql, params in queries:
                await cursor.execute(sql, params)
                row = await cursor.fetchone()
                total += row[0]
                done += row[1] or 0
                failed += row[2] or 0
        return stage_status(total, done, failed=failed)

    async def search_artists(
        self, query: str, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Search artists by query"""
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()
            search_term = f"%{query}%"

            # Get total count
            await cursor.execute(
                "SELECT COUNT(*) as count FROM artists WHERE name LIKE ?",
                (search_term,),
            )
            row = await cursor.fetchone()
            total = row["count"] if row else 0

            # Get results
            await cursor.execute(
                """
                SELECT * FROM artists
                WHERE name LIKE ?
                ORDER BY name
                LIMIT ?
            """,
                (search_term, limit),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows], total

    async def _table_columns(self, conn, table: str) -> set:
        """Return the column names for *table*, cached (schema is static)."""
        cached = self._columns_cache.get(table)
        if cached is not None:
            return cached
        cursor = await conn.execute(f"PRAGMA table_info({table})")
        columns = {row[1] for row in await cursor.fetchall()}  # name at index 1
        self._columns_cache[table] = columns
        return columns

    async def _update(self, table: str, entity_id: str, data: Dict[str, Any]) -> None:
        """Update a row by id, ignoring keys that aren't real columns."""
        async with self._open() as conn:
            valid_columns = await self._table_columns(conn, table)
            filtered_data = {k: v for k, v in data.items() if k in valid_columns}
            if not filtered_data:
                logger.debug(f"No valid columns to update for {table} {entity_id}")
                return

            fields = [f"{key} = ?" for key in filtered_data]
            values = list(filtered_data.values()) + [entity_id]
            query = f"UPDATE {table} SET {', '.join(fields)} WHERE id = ?"
            await conn.execute(query, values)
            await conn.commit()

            filtered_out = set(data) - valid_columns
            if filtered_out:
                logger.debug(
                    f"Filtered out non-existent columns for {table} {entity_id}: "
                    f"{', '.join(filtered_out)}"
                )

    async def update_artist(self, artist_id: str, data: Dict[str, Any]) -> None:
        """Update artist information"""
        await self._update("artists", artist_id, data)

    async def set_album_image(self, album_id: str, generated: bool) -> None:
        """Point an album at the cover a source just stored for it."""
        async with self._open() as conn:
            await conn.execute(
                "UPDATE albums SET image_url = ?, image_generated = ? WHERE id = ?",
                (album_id, int(generated), album_id),
            )
            await conn.commit()

    async def update_album(self, album_id: str, data: Dict[str, Any]) -> None:
        """Update album information"""
        await self._update("albums", album_id, data)

    async def update_track(self, track_id: str, data: Dict[str, Any]) -> None:
        """Update track information"""
        await self._update("tracks", track_id, data)

    async def insert_artist(self, data: Dict[str, Any]) -> None:
        """Insert a new artist"""
        async with self._open() as conn:
            cursor = await conn.cursor()

            # Build the query
            fields = ", ".join(data.keys())
            placeholders = ", ".join("?" for _ in data)
            values = list(data.values())

            query = f"INSERT OR REPLACE INTO artists ({fields}) VALUES ({placeholders})"
            await cursor.execute(query, values)
            await conn.commit()

    async def insert_album(self, data: Dict[str, Any]) -> None:
        """Insert a new album"""
        async with self._open() as conn:
            cursor = await conn.cursor()

            # Build the query
            fields = ", ".join(data.keys())
            placeholders = ", ".join("?" for _ in data)
            values = list(data.values())

            query = f"INSERT OR REPLACE INTO albums ({fields}) VALUES ({placeholders})"
            await cursor.execute(query, values)
            await conn.commit()

    async def insert_track(self, data: Dict[str, Any]) -> None:
        """Insert a new track"""
        async with self._open() as conn:
            cursor = await conn.cursor()

            # Build the query
            fields = ", ".join(data.keys())
            placeholders = ", ".join("?" for _ in data)
            values = list(data.values())

            query = f"INSERT OR REPLACE INTO tracks ({fields}) VALUES ({placeholders})"
            await cursor.execute(query, values)
            await conn.commit()
