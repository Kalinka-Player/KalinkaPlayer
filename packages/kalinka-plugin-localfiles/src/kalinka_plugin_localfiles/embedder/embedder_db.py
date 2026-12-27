"""
Database layer for the CLAP embedding pipeline.

Uses a job queue table (embedding_jobs) for atomic claim/complete/fail
semantics, and sqlite-vec virtual tables for 512-dim KNN search.
"""

import logging
import os
import time
from typing import Optional, Sequence

import aiosqlite

from ..config_model import LocalFilesConfig
from ..db_connection import LibraryConnection, LibraryDb
from ..worker_utils import retry_db_locked, stage_status

logger = logging.getLogger(__name__.split(".")[-1])

# The live embedding stages. Retired stages (``tags``, from the disabled
# AutoTagger) can survive as permanently-pending rows in older databases,
# so every job query filters on this list. Trusted constant — safe to
# interpolate into SQL.
CLAP_STAGES = ("clap_audio", "clap_text")
CLAP_STAGES_SQL = "('clap_audio', 'clap_text')"

# How long a removed file's audio embedding waits for the file to come back.
SNAPSHOT_KEPT_S = 30 * 24 * 3600

# Vec table registry: entity_type → (table_name, pk_column)
_VEC_TABLES = {
    "tracks": ("vec_tracks_clap", "track_id"),
    "albums": ("vec_albums_clap", "album_id"),
    "artists": ("vec_artists_clap", "artist_id"),
}

_VEC_TEXT_TABLES = {
    "tracks": ("vec_tracks_clap_text", "track_id"),
    "albums": ("vec_albums_clap_text", "album_id"),
    "artists": ("vec_artists_clap_text", "artist_id"),
}

@retry_db_locked
class AsyncEmbedderDb(LibraryDb):
    """
    Database manager for the CLAP embedding pipeline.
    All methods are async and open their own short-lived connections.
    """

    def __init__(self, config: LocalFilesConfig):
        self.db_path = os.path.expanduser(config.db_path)
        self._vec_available = False

    async def _check_vec_available(self) -> None:
        """Lazily detect whether sqlite-vec is available."""
        if self._vec_available:
            return
        try:
            import sqlite_vec

            async with self._open() as conn:
                await conn.enable_load_extension(True)
                await conn.load_extension(sqlite_vec.loadable_path())
                await conn.enable_load_extension(False)

            self._vec_available = True
            logger.info("sqlite-vec loaded; vector tables ready")
        except Exception as e:
            logger.warning("sqlite-vec not available (%s); KNN disabled", e)

    async def _load_vec(self, conn):
        """Load sqlite-vec extension into an open connection."""
        import sqlite_vec

        await conn.enable_load_extension(True)
        await conn.load_extension(sqlite_vec.loadable_path())
        await conn.enable_load_extension(False)

    async def _upsert_vec_embedding(
        self,
        conn: LibraryConnection,
        table: str,
        pk_col: str,
        entity_id: str,
        blob: bytes,
    ) -> None:
        """Upsert into a sqlite-vec int8 table via delete-then-insert.

        vec0 int8 columns can't be UPDATEd (sqlite-vec only accepts float32 on
        UPDATE) and INSERT OR REPLACE hits a UNIQUE error on the vec0 PK, so we
        DELETE then INSERT — safe to do non-atomically as the embedder is the
        only writer. ``blob`` is int8 bytes; vec0 requires the ``vec_int8()``
        wrapper (a raw blob is rejected as a type mismatch).
        """
        await conn.execute(f"DELETE FROM {table} WHERE {pk_col} = ?", (entity_id,))
        await conn.execute(
            f"INSERT INTO {table} ({pk_col}, embedding) VALUES (?, vec_int8(?))",
            (entity_id, blob),
        )

    # ------------------------------------------------------------------
    # Job lifecycle
    # ------------------------------------------------------------------

    async def recover_stale_jobs(self, model_version: int) -> int:
        """Retire the jobs of earlier generations and retry interrupted work.

        @return How many jobs of earlier generations were retired.
        """
        async with self._open() as conn:
            # Claims match on stage alone, so an old job would run the new encoder.
            cursor = await conn.execute(
                f"DELETE FROM embedding_jobs WHERE stage IN {CLAP_STAGES_SQL} "
                "AND model_version != ?",
                (model_version,),
            )
            retired = cursor.rowcount
            if retired:
                logger.info(
                    "Retired %d CLAP job(s) of generations before %d",
                    retired,
                    model_version,
                )
            await conn.execute(
                f"""
                UPDATE embedding_jobs
                SET status = 'pending', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'in_progress'
                  AND stage IN {CLAP_STAGES_SQL}
                """
            )
            await conn.commit()
        logger.info("Stale in_progress CLAP jobs reset to pending")
        return retired

    async def retire_jobs_of_replaced_encoders(
        self, digests: dict[str, Optional[str]]
    ) -> list[str]:
        """Retire every job of a stage whose encoder weights changed since
        the last run, so scheduling queues the whole stage again.

        The vectors those jobs wrote stay searchable until their
        replacements land. A changed audio encoder also discards the
        set-aside audio blobs, which ``restore_snapshot`` would otherwise
        bring back for a returning track.

        @param digests SHA-256 of the encoder weights per stage; a None
            value leaves that stage unchecked and its record as it was.
        @return The stages that had jobs to retire.
        """
        replaced = []
        async with self._open() as conn:
            for stage, digest in digests.items():
                if digest is None:
                    continue
                cursor = await conn.execute(
                    "SELECT sha256 FROM embedding_encoders WHERE stage = ?", (stage,)
                )
                row = await cursor.fetchone()
                if row is not None and row[0] == digest:
                    continue
                cursor = await conn.execute(
                    "DELETE FROM embedding_jobs WHERE stage = ?", (stage,)
                )
                if cursor.rowcount:
                    replaced.append(stage)
                if stage == "clap_audio":
                    await conn.execute("DELETE FROM embedding_snapshot")
                await conn.execute(
                    "INSERT INTO embedding_encoders (stage, sha256) VALUES (?, ?) "
                    "ON CONFLICT(stage) DO UPDATE SET sha256 = excluded.sha256",
                    (stage, digest),
                )
            await conn.commit()
        for stage in replaced:
            logger.info("The %s encoder changed; embedding that stage again", stage)
        return replaced

    async def requeue_ambiguous_audio_failures(self, model_version: int) -> int:
        """Requeue audio jobs of live tracks failed as "clap returned None".

        Up to 5.1.1 that text also meant the audio model had never loaded.
        """
        async with self._open() as conn:
            cursor = await conn.execute(
                """
                UPDATE embedding_jobs
                SET status = 'pending', attempts = 0, error = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE stage = 'clap_audio'
                  AND status = 'failed'
                  AND error = 'clap returned None'
                  AND model_version = ?
                  AND entity_id IN (SELECT id FROM tracks)
                """,
                (model_version,),
            )
            requeued = cursor.rowcount
            await conn.commit()
        if requeued:
            logger.info(
                "Requeued %d audio embedding job(s) an earlier build may have "
                "failed without loading the model",
                requeued,
            )
        return requeued

    async def requeue_failures(self, model_version: int, errors: Sequence[str]) -> int:
        """Requeue audio jobs of live tracks that failed with one of ``errors``.
        Only reads while there are none."""
        failed = f"""
            stage = 'clap_audio' AND status = 'failed' AND model_version = ?
            AND error IN ({",".join("?" * len(errors))})
            AND entity_id IN (SELECT id FROM tracks)
        """
        params = (model_version, *errors)
        async with self._open() as conn:
            cursor = await conn.execute(
                f"SELECT EXISTS(SELECT 1 FROM embedding_jobs WHERE {failed})", params
            )
            if not (await cursor.fetchone())[0]:
                return 0
            cursor = await conn.execute(
                "UPDATE embedding_jobs SET status = 'pending', attempts = 0, "
                f"error = NULL, updated_at = CURRENT_TIMESTAMP WHERE {failed}",
                params,
            )
            await conn.commit()
        return cursor.rowcount

    async def restore_snapshot(self, model_version: int) -> int:
        """Re-attach set-aside CLAP audio embeddings to tracks that came back.

        A track leaving the library (``AsyncIndexerDb.delete_track``) and a
        library rebuild (``LocalFilesInputModuleDb.purge_all``) set finished
        audio blobs aside in ``embedding_snapshot``. Track IDs are stable path
        hashes, so once the indexer recreates a track its blob is copied back
        and its clap_audio job recorded done, overriding one queued before
        this pass saw the track, instead of re-running the audio model. Mood
        is left for the backfill to project again from the blob, so a mood
        head updated while the file was away cannot leave stale values. A
        path is not proof of content, so size and mtime must match too: a
        file swapped for another at the same path re-embeds rather than
        inheriting the old audio. Only blobs of the current ``model_version``
        qualify — after a model bump nothing is restored and normal
        scheduling recomputes. Rows are deleted once their track is back,
        restored or not, and after ``SNAPSHOT_KEPT_S`` for a file that stays
        away. Until one of those happens the call only reads, so a quiet
        cycle takes no write lock.

        Only the blob columns and job rows are restored here; the KNN index
        rows are rebuilt by :meth:`backfill_missing_vec_rows`, which the
        caller runs after any restore.
        """
        expired_before = int(time.time()) - SNAPSHOT_KEPT_S
        async with self._open() as conn:
            cursor = await conn.execute(
                """
                SELECT EXISTS(
                           SELECT 1 FROM embedding_snapshot s
                           JOIN tracks t ON t.id = s.track_id
                       )
                    OR EXISTS(
                           SELECT 1 FROM embedding_snapshot WHERE removed_at < ?
                       )
                """,
                (expired_before,),
            )
            if not (await cursor.fetchone())[0]:
                return 0
            cursor = await conn.execute(
                """
                UPDATE tracks
                SET embedding_clap_audio = s.embedding_clap_audio,
                    embedding_version = s.embedding_version,
                    embedded_at = s.embedded_at,
                    mood_valence = NULL,
                    mood_arousal = NULL
                FROM embedding_snapshot s
                WHERE tracks.id = s.track_id
                  AND s.embedding_version = ?
                  AND tracks.embedding_clap_audio IS NULL
                  AND tracks.file_size IS s.file_size
                  AND tracks.modified_time IS s.modified_time
                  AND tracks.cue_segment IS s.cue_segment
                """,
                (model_version,),
            )
            restored = cursor.rowcount
            if restored:
                await conn.execute(
                    """
                    INSERT INTO embedding_jobs
                        (entity_type, entity_id, stage, status, model_version)
                    SELECT 'track', t.id, 'clap_audio', 'done', s.embedding_version
                    FROM tracks t
                    JOIN embedding_snapshot s ON s.track_id = t.id
                    WHERE s.embedding_version = ?
                      AND t.embedding_clap_audio = s.embedding_clap_audio
                    ON CONFLICT (entity_type, entity_id, stage, model_version)
                    DO UPDATE SET status = 'done', attempts = 0, error = NULL,
                                  updated_at = CURRENT_TIMESTAMP
                    """,
                    (model_version,),
                )
            await conn.execute(
                """
                DELETE FROM embedding_snapshot
                WHERE track_id IN (SELECT id FROM tracks) OR removed_at < ?
                """,
                (expired_before,),
            )
            await conn.commit()
        if restored:
            logger.info(
                "Restored %d CLAP audio embedding(s) of returning tracks", restored
            )
        return restored

    async def forget_lost_embedding_jobs(self, model_version: int) -> int:
        """Forget done jobs of tracks that no longer hold the embedding, so
        scheduling queues the work again.

        Up to 5.22 a track that left the library kept its done jobs while its
        embeddings went with the row, so once the file came back nothing
        embedded it again and search could not find it.
        """
        async with self._open() as conn:
            cursor = await conn.execute(
                """
                DELETE FROM embedding_jobs
                WHERE entity_type = 'track'
                  AND status = 'done'
                  AND model_version = ?
                  AND (
                      (stage = 'clap_audio' AND entity_id IN (
                          SELECT id FROM tracks WHERE embedding_clap_audio IS NULL
                      ))
                      OR (stage = 'clap_text' AND entity_id IN (
                          SELECT id FROM tracks WHERE embedding_clap_text IS NULL
                      ))
                  )
                """,
                (model_version,),
            )
            forgotten = cursor.rowcount
            await conn.commit()
        if forgotten:
            logger.info(
                "Forgot %d done embedding job(s) whose track lost its embedding",
                forgotten,
            )
        return forgotten

    async def backfill_missing_vec_rows(self) -> int:
        """Reinsert vec_tracks_clap rows for tracks that have an audio blob
        but no KNN index row.

        The blob column is the source of truth; the vec row can be missing
        after a snapshot restore or a failed upsert (those are warnings, not
        errors). Inserts go row-by-row with the blob bound as a parameter —
        ``vec_int8()`` over a column reference in ``INSERT``...``SELECT``
        loses its subtype and vec0 rejects the value as float32.
        """
        if not self._vec_available:
            return 0
        async with self._open() as conn:
            await self._load_vec(conn)
            cursor = await conn.execute(
                """
                SELECT id, embedding_clap_audio FROM tracks
                WHERE embedding_clap_audio IS NOT NULL
                  AND id NOT IN (SELECT track_id FROM vec_tracks_clap)
                """
            )
            missing = await cursor.fetchall()
            for track_id, blob in missing:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_tracks_clap", "track_id", track_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_tracks_clap backfill failed for %s: %s", track_id, e
                    )
            await conn.commit()
        if missing:
            logger.info(
                "Backfilled %d missing vec_tracks_clap row(s)", len(missing)
            )
        return len(missing)

    async def prune_orphan_vec_rows(self) -> int:
        """Delete KNN index rows whose track, album or artist is gone.

        The indexer removes those rows without sqlite-vec loaded, so it cannot
        reach the index, and a row left behind would keep being found by
        search and recommendations. Never raises: what a failed pass leaves,
        the next one takes.
        """
        if not self._vec_available:
            return 0
        pruned = 0
        try:
            async with self._open() as conn:
                await self._load_vec(conn)
                for entity, (table, key) in [*_VEC_TABLES.items(), *_VEC_TEXT_TABLES.items()]:
                    cursor = await conn.execute(
                        f"DELETE FROM {table} WHERE {key} NOT IN (SELECT id FROM {entity})"
                    )
                    pruned += max(cursor.rowcount, 0)
                await conn.commit()
        except Exception as e:  # noqa: BLE001 — a missed prune must not stop embedding
            logger.warning("Pruning the KNN index failed: %s", e)
            return 0
        if pruned:
            logger.info("Pruned %d KNN index row(s) of removed entries", pruned)
        return pruned

    async def schedule_new_jobs(self, clap_version: int) -> int:
        """
        Queue CLAP jobs.

        clap_audio is scheduled the moment the indexer lands a track: the
        audio embedding depends only on the file, so semantic search covers
        a track long before its metadata settles. clap_text embeds that
        metadata, so it waits for the enricher's verdict (ENRICHED or
        FAILED) — and the aggregate refresh rides on its completion.

        Returns total jobs inserted.
        """
        inserted = 0

        async with self._open() as conn:
            # Every indexed track, however untagged — sentinels are handled
            # downstream (blanked in text, skipped in aggregates). The unique
            # key skips queued jobs; probing them by entity_id is quadratic.
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO embedding_jobs
                    (entity_type, entity_id, stage, model_version)
                SELECT 'track', t.id, 'clap_audio', ?
                FROM tracks t
                """,
                (clap_version,),
            )
            inserted += cursor.rowcount

            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO embedding_jobs
                    (entity_type, entity_id, stage, model_version)
                SELECT 'track', t.id, 'clap_text', ?
                FROM tracks t
                -- Every ruled-on track gets a text embedding. The sentinel
                -- artist/album strings are blanked in
                -- get_track_metadata_for_embedding, so tracks embed as
                -- "Artist - Title", "Title (Album)" or a bare "Title".
                WHERE t.enriched IN (1, 2)
                """,
                (clap_version,),
            )
            inserted += cursor.rowcount

            await conn.commit()
        if inserted:
            logger.info("Scheduled %d new CLAP jobs", inserted)
        return inserted

    async def has_pending_jobs(self, stage: Optional[str] = None) -> bool:
        """Return True if any pending jobs exist in the queue, optionally filtered by stage."""
        query = "SELECT 1 FROM embedding_jobs WHERE status = 'pending'"
        params: tuple = ()
        if stage is not None:
            query += " AND stage = ?"
            params = (stage,)
        query += " LIMIT 1"
        async with self._open() as conn:
            cursor = await conn.execute(query, params)
            return await cursor.fetchone() is not None

    async def claim_batch(self, stage: str, limit: int) -> list[dict]:
        """
        Atomically claim up to *limit* pending jobs for *stage*, oldest first.
        Returns the claimed jobs as dicts.
        """
        async with self._open() as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.cursor()

            # Select candidates
            await cursor.execute(
                """
                SELECT id, entity_type, entity_id, model_version, attempts
                FROM embedding_jobs
                WHERE stage = ?
                  AND status = 'pending'
                ORDER BY id
                LIMIT ?
                """,
                (stage, limit),
            )
            rows = await cursor.fetchall()
            if not rows:
                return []

            ids = [r["id"] for r in rows]
            placeholders = ",".join("?" * len(ids))
            await conn.execute(
                f"""
                UPDATE embedding_jobs
                SET status = 'in_progress',
                    attempts = attempts + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id IN ({placeholders})
                """,
                ids,
            )
            await conn.commit()

        return [dict(r) for r in rows]

    @staticmethod
    async def _finish_track_job(conn, job_id: int, track_id: str, stage: str, version: int) -> bool:
        # A rescan can invalidate the claim while inference is running.
        cursor = await conn.execute(
            "UPDATE embedding_jobs SET status = 'done', error = NULL, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND entity_type = 'track' AND entity_id = ? AND stage = ? "
            "AND model_version = ? AND status = 'in_progress'",
            (job_id, track_id, stage, version),
        )
        return cursor.rowcount == 1

    async def complete_clap_job(
        self, job_id: int, track_id: str, blob: bytes, version: int
    ) -> bool:
        """Mark CLAP job done and write blob to tracks + vec table.

        Clears mood (V,A) on (re)write so the backfill recomputes it — mood is a
        projection of the embedding and must not outlive it across a re-embed.
        """
        async with self._open() as conn:
            if self._vec_available:
                try:
                    await self._load_vec(conn)
                except Exception:
                    pass

            if not await self._finish_track_job(conn, job_id, track_id, "clap_audio", version):
                return False

            await conn.execute(
                """
                UPDATE tracks
                SET embedding_clap_audio = ?,
                    embedding_version = ?,
                    embedded_at = CURRENT_TIMESTAMP,
                    mood_valence = NULL,
                    mood_arousal = NULL
                WHERE id = ?
                """,
                (blob, version, track_id),
            )

            if self._vec_available:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_tracks_clap", "track_id", track_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_tracks_clap upsert failed for %s: %s", track_id, e
                    )

            await conn.commit()
            return True

    async def defer_jobs(self, job_ids: list[int]) -> None:
        """Set claimed jobs aside until :meth:`resume_deferred_jobs`, as
        though they had not been tried.

        For work that could not be attempted at all — the file's storage did
        not answer — which must neither spend the attempts that decide when a
        job is given up on for good, nor be claimed again straight away: the
        claim takes the oldest jobs first, and a share's jobs handed back as
        pending would head every batch while it is down, holding up the rest
        of the library behind them.
        """
        if not job_ids:
            return
        placeholders = ",".join("?" * len(job_ids))
        async with self._open() as conn:
            await conn.execute(
                f"""
                UPDATE embedding_jobs
                SET status = 'deferred',
                    attempts = MAX(attempts - 1, 0),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id IN ({placeholders}) AND status = 'in_progress'
                """,
                job_ids,
            )
            await conn.commit()

    async def resume_deferred_jobs(self) -> None:
        """Make every deferred job claimable again."""
        async with self._open() as conn:
            await conn.execute(
                """
                UPDATE embedding_jobs
                SET status = 'pending', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'deferred'
                """
            )
            await conn.commit()

    async def fail_job(self, job_id: int, error: str, max_attempts: int) -> None:
        """Mark job 'failed' if at/above max_attempts, otherwise reset to 'pending' for retry."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT attempts, stage, entity_id FROM embedding_jobs WHERE id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            attempts = row[0] if row else max_attempts
            new_status = "failed" if attempts >= max_attempts else "pending"
            await conn.execute(
                """
                UPDATE embedding_jobs
                SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (new_status, error[:500], job_id),
            )
            await conn.commit()
        if row and new_status == "failed":
            logger.warning(
                "Gave up on %s for track %s after %d attempt(s): %s",
                row[1],
                row[2],
                attempts,
                error,
            )

    # ------------------------------------------------------------------
    # Aggregate embeddings
    # ------------------------------------------------------------------

    async def get_track_embeddings_for_album(self, album_id: str) -> list[bytes]:
        """Return all non-null CLAP blobs for tracks in the album."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT embedding_clap_audio FROM tracks WHERE album_id = ? AND embedding_clap_audio IS NOT NULL",
                (album_id,),
            )
            rows = await cursor.fetchall()
        return [r[0] for r in rows]

    async def get_track_embeddings_for_artist(self, artist_id: str) -> list[bytes]:
        """Return all non-null CLAP blobs for tracks by the artist."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT embedding_clap_audio FROM tracks WHERE artist_id = ? AND embedding_clap_audio IS NOT NULL",
                (artist_id,),
            )
            rows = await cursor.fetchall()
        return [r[0] for r in rows]

    async def update_album_embedding(self, album_id: str, blob: bytes) -> None:
        async with self._open() as conn:
            if self._vec_available:
                try:
                    await self._load_vec(conn)
                except Exception:
                    pass

            await conn.execute(
                "UPDATE albums SET embedding_clap = ? WHERE id = ?",
                (blob, album_id),
            )
            if self._vec_available:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_albums_clap", "album_id", album_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_albums_clap upsert failed for %s: %s", album_id, e
                    )
            await conn.commit()

    async def update_artist_embedding(self, artist_id: str, blob: bytes) -> None:
        async with self._open() as conn:
            if self._vec_available:
                try:
                    await self._load_vec(conn)
                except Exception:
                    pass

            await conn.execute(
                "UPDATE artists SET embedding_clap = ? WHERE id = ?",
                (blob, artist_id),
            )
            if self._vec_available:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_artists_clap", "artist_id", artist_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_artists_clap upsert failed for %s: %s", artist_id, e
                    )
            await conn.commit()

    # ------------------------------------------------------------------
    # CLAP text (metadata) embeddings
    # ------------------------------------------------------------------

    async def get_track_metadata_for_embedding(self, track_id: str) -> dict | None:
        """Return title, artist_name, album_title for a track via JOINs.

        The ``unknown_artist`` / ``unknown_album`` sentinel rows resolve through
        the JOIN to the literal display strings ``"Unknown Artist"`` /
        ``"Unknown Album"``.  Both are returned empty so the placeholder text is
        never baked into the CLAP text vector as a noise token: tracks embed as
        ``"Artist - Title"``, ``"Title (Album)"`` or a bare ``"Title"`` depending
        on which metadata is known.
        """
        async with self._open() as conn:
            cursor = await conn.execute(
                """
                SELECT t.title,
                       CASE WHEN t.artist_id = 'unknown_artist' THEN ''
                            ELSE ar.name END AS artist_name,
                       CASE WHEN t.album_id = 'unknown_album' THEN ''
                            ELSE al.title END AS album_title
                FROM tracks t
                LEFT JOIN artists ar ON t.artist_id = ar.id
                LEFT JOIN albums  al ON t.album_id  = al.id
                WHERE t.id = ?
                """,
                (track_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "title": row[0] or "",
            "artist_name": row[1] or "",
            "album_title": row[2] or "",
        }

    async def complete_clap_text_job(
        self, job_id: int, track_id: str, blob: bytes, version: int
    ) -> bool:
        """Mark clap_text job done and write text-embedding blob to tracks + vec table."""
        async with self._open() as conn:
            if self._vec_available:
                try:
                    await self._load_vec(conn)
                except Exception:
                    pass

            if not await self._finish_track_job(conn, job_id, track_id, "clap_text", version):
                return False

            await conn.execute(
                """
                UPDATE tracks
                SET embedding_clap_text = ?
                WHERE id = ?
                """,
                (blob, track_id),
            )

            if self._vec_available:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_tracks_clap_text", "track_id", track_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_tracks_clap_text upsert failed for %s: %s", track_id, e
                    )

            await conn.commit()
            return True

    async def get_album_metadata_for_text_embedding(self, album_id: str) -> dict | None:
        """Return album title and artist name for text embedding."""
        async with self._open() as conn:
            cursor = await conn.execute(
                """
                SELECT al.title, ar.name
                FROM albums al
                LEFT JOIN artists ar ON al.artist_id = ar.id
                WHERE al.id = ?
                """,
                (album_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return {"title": row[0] or "", "artist_name": row[1] or ""}

    async def get_artist_name(self, artist_id: str) -> str | None:
        """Return artist name."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT name FROM artists WHERE id = ?", (artist_id,)
            )
            row = await cursor.fetchone()
        return row[0] if row else None

    async def update_album_text_embedding(self, album_id: str, blob: bytes) -> None:
        """Write CLAP text embedding for an album."""
        async with self._open() as conn:
            if self._vec_available:
                try:
                    await self._load_vec(conn)
                except Exception:
                    pass

            await conn.execute(
                "UPDATE albums SET embedding_clap_text = ? WHERE id = ?",
                (blob, album_id),
            )
            if self._vec_available:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_albums_clap_text", "album_id", album_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_albums_clap_text upsert failed for %s: %s", album_id, e
                    )
            await conn.commit()

    async def update_artist_text_embedding(self, artist_id: str, blob: bytes) -> None:
        """Write CLAP text embedding for an artist."""
        async with self._open() as conn:
            if self._vec_available:
                try:
                    await self._load_vec(conn)
                except Exception:
                    pass

            await conn.execute(
                "UPDATE artists SET embedding_clap_text = ? WHERE id = ?",
                (blob, artist_id),
            )
            if self._vec_available:
                try:
                    await self._upsert_vec_embedding(
                        conn, "vec_artists_clap_text", "artist_id", artist_id, blob
                    )
                except Exception as e:
                    logger.warning(
                        "vec_artists_clap_text upsert failed for %s: %s", artist_id, e
                    )
            await conn.commit()

    async def get_audio_source(self, track_id: str) -> tuple[str, str | None] | None:
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT file_path, cue_segment FROM tracks WHERE id = ?", (track_id,)
            )
            row = await cursor.fetchone()
        return tuple(row) if row else None

    async def get_duration(self, track_id: str) -> float:
        """A track's length in seconds, 0 when it is not known."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT duration FROM tracks WHERE id = ?", (track_id,)
            )
            row = await cursor.fetchone()
        return float(row[0] or 0) if row else 0.0

    async def get_tracks_needing_va(self, limit: int) -> list[tuple[str, bytes]]:
        """Tracks with a CLAP audio embedding but no mood (V,A) yet, as
        [(track_id, int8_blob)]."""
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT id, embedding_clap_audio FROM tracks "
                "WHERE embedding_clap_audio IS NOT NULL AND mood_valence IS NULL "
                "LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
        return [(row[0], row[1]) for row in rows]

    async def store_mood_va(
        self, updates: list[tuple[str, float, float]]
    ) -> None:
        """Write (valence, arousal) for a batch of tracks."""
        async with self._open() as conn:
            await conn.executemany(
                "UPDATE tracks SET mood_valence = ?, mood_arousal = ? WHERE id = ?",
                [(v, a, tid) for (tid, v, a) in updates],
            )
            await conn.commit()

    async def filter_enriched_tracks(self, track_ids: list[str]) -> list[str]:
        """The subset of ``track_ids`` the enricher has ruled on (ENRICHED or
        FAILED). Aggregates pool only these: until the verdict, clustering
        may still re-point a track's album or artist."""
        if not track_ids:
            return []
        placeholders = ",".join("?" * len(track_ids))
        async with self._open() as conn:
            cursor = await conn.execute(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) "
                "AND enriched IN (1, 2)",
                track_ids,
            )
            rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def get_album_id_for_track(self, track_id: str) -> str | None:
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT album_id FROM tracks WHERE id = ?", (track_id,)
            )
            row = await cursor.fetchone()
        return row[0] if row else None

    async def get_artist_id_for_track(self, track_id: str) -> str | None:
        async with self._open() as conn:
            cursor = await conn.execute(
                "SELECT artist_id FROM tracks WHERE id = ?", (track_id,)
            )
            row = await cursor.fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------
    # KNN search
    # ------------------------------------------------------------------

    async def knn_search(self, table: str, blob: bytes, limit: int) -> list[dict]:
        """
        Run KNN search on a vec table. table must be one of the _VEC_TABLES
        or _VEC_TEXT_TABLES values.
        Returns [{"id": str, "distance": float}] sorted ascending.
        """
        # Resolve table → pk_col
        pk_col = None
        for vec_table, _pk_col in (*_VEC_TABLES.values(), *_VEC_TEXT_TABLES.values()):
            if vec_table == table:
                pk_col = _pk_col
                break
        if pk_col is None:
            logger.warning("knn_search: unknown table %s", table)
            return []

        try:
            async with self._open() as conn:
                await self._load_vec(conn)

                t0 = time.monotonic()
                cursor = await conn.cursor()
                await cursor.execute(
                    f"SELECT {pk_col}, distance FROM {table}"
                    f" WHERE embedding MATCH vec_int8(?) ORDER BY distance LIMIT ?",
                    (blob, limit),
                )
                rows = await cursor.fetchall()
                results = [{"id": row[0], "distance": row[1]} for row in rows]
                logger.info(
                    "KNN search %s: %d results in %.3fs",
                    table,
                    len(results),
                    time.monotonic() - t0,
                )
                return results
        except Exception as e:
            logger.debug("knn_search failed for %s: %s", table, e)
            return []

    # ------------------------------------------------------------------
    # Status / observability
    # ------------------------------------------------------------------

    async def get_embedding_coverage(self) -> dict:
        """Return job counts and coverage percentages.

        Every enriched track is now scheduled — including the unknown-artist /
        unknown-album sentinels — so all jobs can reach `done` and no sentinel
        filter is needed. The JOIN to tracks remains so jobs left behind by
        deleted tracks are not counted.

        Only the latest ``model_version`` per stage is counted. Before the embedder
        has recovered the queue, superseded jobs may still exist, and
        summing across versions would double the totals; counting just the
        current version reports one row per track and shows true progress while
        a recompute is still draining.

        Only the stages in ``CLAP_STAGES`` are reported: retired stages
        (``tags``, from the disabled AutoTagger) can survive as
        permanently-pending rows in older databases and would read as a
        never-finishing pipeline.
        """
        async with self._open() as conn:
            cursor = await conn.execute(
                f"""
                SELECT j.stage, j.status, COUNT(*) AS cnt
                FROM embedding_jobs j
                JOIN tracks t ON t.id = j.entity_id
                WHERE j.stage IN {CLAP_STAGES_SQL}
                  AND j.model_version = (
                    SELECT MAX(j2.model_version)
                    FROM embedding_jobs j2
                    WHERE j2.stage = j.stage
                )
                GROUP BY j.stage, j.status
                """
            )
            rows = await cursor.fetchall()

        stats: dict = {}
        for stage, status, cnt in rows:
            stats.setdefault(stage, {})[status] = cnt

        return {
            stage: stage_status(
                total=sum(counts.values()),
                done=counts.get("done", 0),
                failed=counts.get("failed", 0),
                in_progress=counts.get("in_progress", 0),
            )
            for stage, counts in stats.items()
        }
