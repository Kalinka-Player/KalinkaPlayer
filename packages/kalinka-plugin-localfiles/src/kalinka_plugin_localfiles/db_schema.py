"""
Centralized database schema initialization.

Creates the complete schema in a single transaction before any subprocess
starts, eliminating race conditions from concurrent ALTER TABLE / CREATE TABLE
calls across indexer, searcher, embedder, and enricher processes.

Called once from module_setup.py in the main server process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import closing

import aiosqlite

from .db_connection import apply_library_pragmas
from .embedding_utils import (
    CLAP_EMBED_FORMAT_VERSION,
    CLAP_ENCODERS_BEFORE_RECORDING,
    VA_HEAD_VERSION,
)
from .replaygain_tags import read_replaygain

logger = logging.getLogger(__name__.split(".")[-1])

_CLAP_DIMS = 512

_VEC_AUDIO_TABLES = [
    ("vec_tracks_clap", "track_id"),
    ("vec_albums_clap", "album_id"),
    ("vec_artists_clap", "artist_id"),
]

_VEC_TEXT_TABLES = [
    ("vec_tracks_clap_text", "track_id"),
    ("vec_albums_clap_text", "album_id"),
    ("vec_artists_clap_text", "artist_id"),
]

# Audio embeddings of tracks gone from the library, kept for the file's return.
EMBEDDING_SNAPSHOT_DDL = """
    CREATE TABLE IF NOT EXISTS embedding_snapshot (
        track_id             TEXT PRIMARY KEY,
        embedding_clap_audio BLOB NOT NULL,
        embedding_version    INTEGER,
        embedded_at          TIMESTAMP,
        file_size            BIGINT,
        modified_time        INTEGER,
        removed_at           INTEGER NOT NULL,
        cue_segment          TEXT
    )
"""

_SNAPSHOT_COLUMNS = (
    "track_id, embedding_clap_audio, embedding_version, embedded_at, "
    "file_size, modified_time"
)

STASH_AUDIO_EMBEDDINGS = f"""
    INSERT OR REPLACE INTO embedding_snapshot ({_SNAPSHOT_COLUMNS}, removed_at, cue_segment)
    SELECT id, embedding_clap_audio, embedding_version, embedded_at,
           file_size, modified_time, CAST(strftime('%s', 'now') AS INTEGER), cue_segment
    FROM tracks
    WHERE embedding_clap_audio IS NOT NULL
"""

STASH_TRACK_AUDIO_EMBEDDING = STASH_AUDIO_EMBEDDINGS + " AND id = ?"

FAVORITES_DDL = """
    CREATE TABLE IF NOT EXISTS favorites (
        kind         TEXT NOT NULL,
        item_id      TEXT NOT NULL,
        marked_at_ms INTEGER NOT NULL,
        PRIMARY KEY (kind, item_id)
    )
"""

#: The tracks a favourite album held when a rebuild kept it, under the ids the
#: rescan gives their files: the rescan may give the album itself another id.
FAVORITE_ALBUM_MEMBERS_DDL = """
    CREATE TABLE IF NOT EXISTS favorite_album_members (
        album_id TEXT NOT NULL,
        track_id TEXT NOT NULL,
        PRIMARY KEY (album_id, track_id)
    )
"""


#: Indexes that answer a listing or a count without its table's rows, which
#: embeddings make too large to read a whole library of.
_LISTING_INDEXES = {
    # Recently Added: every track's file, album and artist.
    "idx_tracks_arrival": "tracks (id, cue_file_id, album_id, artist_id, title)",
    # The library newest first.
    "idx_tracks_updated": "tracks (last_updated, id, album_id, artist_id, title)",
    # Folders: a folder's contents are a range of file_path.
    "idx_tracks_folder": (
        "tracks (file_path, title, album_id, artist_id, duration, image_url)"
    ),
    # Loose tracks in display order, including the fields needed for artist covers.
    "idx_tracks_artist_title": (
        "tracks (artist_id, title COLLATE NOCASE, album_id, image_url)"
    ),
    # Enrichment progress, which clients poll while the library is worked on.
    "idx_tracks_enriched": "tracks (enriched)",
}


async def _build_listing_indexes(cursor: aiosqlite.Cursor) -> None:
    """Create whichever of :data:`_LISTING_INDEXES` the library lacks. Only the
    first start after an upgrade has any to build."""
    await cursor.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    existing = {row[0] for row in await cursor.fetchall()}
    missing = [name for name in _LISTING_INDEXES if name not in existing]
    if missing:
        logger.info("Building %d library index(es)", len(missing))
        started = time.monotonic()
        for name in missing:
            await cursor.execute(f"CREATE INDEX {name} ON {_LISTING_INDEXES[name]}")
        logger.info("Library indexes built in %.1fs", time.monotonic() - started)
    # Each is now the leading column of a listing index.
    await cursor.execute("DROP INDEX IF EXISTS idx_tracks_file_path")
    await cursor.execute("DROP INDEX IF EXISTS idx_tracks_artist_id")


async def init_db(db_path: str) -> None:
    """Create the complete database schema. Safe to call on every startup."""
    db_path = os.path.expanduser(db_path)
    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    async with aiosqlite.connect(db_path) as conn:
        cursor = await conn.cursor()
        await apply_library_pragmas(cursor)

        # ---------------------------------------------------------------
        # Core tables (indexer)
        # ---------------------------------------------------------------

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS artists (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                mbid TEXT,
                image_url TEXT,
                country TEXT,
                area TEXT,
                enriched INTEGER DEFAULT 0,
                match_score INTEGER,
                match_similarity INTEGER,
                last_updated INTEGER,
                embedding_clap BLOB,
                embedding_clap_text BLOB
            )
            """
        )

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS albums (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                artist_id TEXT,
                year INTEGER,
                original_year INTEGER,
                genre TEXT,
                language TEXT,
                image_url TEXT,
                image_generated INTEGER DEFAULT 0,
                mbid TEXT,
                track_count INTEGER DEFAULT 0,
                duration INTEGER DEFAULT 0,
                enriched INTEGER DEFAULT 0,
                match_score INTEGER,
                match_similarity INTEGER,
                last_updated INTEGER,
                embedding_clap BLOB,
                embedding_clap_text BLOB,
                FOREIGN KEY (artist_id) REFERENCES artists (id)
            )
            """
        )

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS tracks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                album_id TEXT,
                artist_id TEXT,
                duration INTEGER,
                track_number INTEGER,
                disc_number INTEGER,
                folder_disc_number INTEGER,
                file_path TEXT NOT NULL,
                format TEXT NOT NULL,
                file_size BIGINT,
                modified_time INTEGER,
                mbid TEXT,
                match_score INTEGER,
                match_similarity INTEGER,
                replaygain_peak REAL,
                replaygain_gain REAL,
                replaygain_album_gain REAL,
                replaygain_album_peak REAL,
                enriched INTEGER DEFAULT 0,
                last_updated INTEGER,
                embedding_clap_audio BLOB,
                embedding_version INTEGER DEFAULT 0,
                embedded_at TIMESTAMP,
                embedding_clap_text BLOB,
                mood_valence REAL,
                mood_arousal REAL,
                image_url TEXT,
                FOREIGN KEY (album_id) REFERENCES albums (id),
                FOREIGN KEY (artist_id) REFERENCES artists (id)
            )
            """
        )

        # Stable per-file identity. current_path is a mutable attribute, so a
        # rename keeps the id. Cue tracks share their image's file_id through
        # tracks.cue_file_id. For whole files it is tracks.id. first_indexed is never
        # rewritten. device/inode corroborate move detection later.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS library_file (
                file_id       TEXT PRIMARY KEY,
                current_path  TEXT NOT NULL UNIQUE,
                size_bytes    INTEGER,
                modified_at   INTEGER,
                device_id     TEXT,
                inode         TEXT,
                content_hash  TEXT,
                first_indexed INTEGER NOT NULL
            )
            """
        )

        # Move detection looks every new file up by its (device, inode).
        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_library_file_inode
                ON library_file(device_id, inode)
            """
        )

        # Verbatim per-file evidence the display tables don't carry (raw tags
        # incl. albumartist/compilation, stream info, art hash, cue,
        # chromaprint). Current snapshot: upserted, not versioned.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS track_evidence (
                track_id       TEXT PRIMARY KEY,
                raw_tags       TEXT,
                stream_info    TEXT,
                art_phash      TEXT,
                art_type       INTEGER,
                art_digest     TEXT,
                tag_gaps       TEXT,
                path_parse     TEXT,
                mb_recording_id     TEXT,
                mb_release_id       TEXT,
                mb_release_group_id TEXT,
                mb_release_track_id TEXT,
                mb_artist_ids       TEXT,
                mb_album_artist_ids TEXT,
                cue_sheet      TEXT,
                cue_tracks     TEXT,
                fingerprint    TEXT,
                fp_computed_at INTEGER,
                fp_duration    REAL,
                import_batch   TEXT,
                updated_at     INTEGER
            )
            """
        )

        # Negative cache for files whose metadata could not be extracted.
        # Keyed by path + (size, mtime) so a still-uploading / partially
        # written file — which changes size or mtime between scans — keeps
        # missing this cache and is retried, while a stably broken file is
        # parked and skipped instead of being re-read on every scan.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS indexer_failures (
                file_path     TEXT PRIMARY KEY,
                file_size     BIGINT,
                modified_time INTEGER,
                error         TEXT,
                attempts      INTEGER NOT NULL DEFAULT 1,
                last_attempt  INTEGER
            )
            """
        )

        # Cover write-offs live in each cover's provenance now.
        await cursor.execute("DROP TABLE IF EXISTS art_source_failures")

        # Per local-album-cluster grouping metadata, keyed 1:1 to an albums
        # row. The folders a cluster occupies are derived from member tracks;
        # primary_folder is the dominant one (display/blocking only).
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS album_cluster (
                album_id       TEXT PRIMARY KEY,
                primary_folder TEXT NOT NULL,
                grouping_conf  REAL NOT NULL DEFAULT 1.0,
                grouping_basis TEXT,
                kind           TEXT,
                generation     INTEGER NOT NULL DEFAULT 0,
                needs_review   INTEGER NOT NULL DEFAULT 0,
                review_reason  TEXT
            )
            """
        )

        # Durable user grouping decisions the reconciler treats as hard
        # constraints (a relationship, not a metadata field).
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS membership_constraint (
                id               TEXT PRIMARY KEY,
                kind             TEXT NOT NULL,
                track_id         TEXT NOT NULL,
                album_id         TEXT,
                related_track_id TEXT,
                created_at       INTEGER NOT NULL
            )
            """
        )

        # Redirects a replaced id (after a cluster split/merge or a track-move)
        # to its current one, so artwork caches, playlists and bookmarks keep
        # resolving. Chains are flattened on write, so resolution is one hop.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS entity_id_alias (
                old_id      TEXT PRIMARY KEY,
                current_id  TEXT NOT NULL,
                entity_type TEXT NOT NULL
            )
            """
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_id_alias_current "
            "ON entity_id_alias(current_id)"
        )

        # Field-level claims (Phase 2c). SPARSE: only rows worth keeping are
        # stored — winning non-local claims (external/inference values that can
        # expire or be rejected), pinned claims, and conflicts. Uncontested
        # purely-local values resolve straight into the entity row and are
        # re-derivable from track_evidence, so they are not stored here; their
        # provenance still lands in resolved_origin.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata_claims (
                entity_type TEXT NOT NULL,
                entity_id   TEXT NOT NULL,
                field       TEXT NOT NULL,
                value       TEXT NOT NULL,
                source      TEXT NOT NULL,
                tier        TEXT NOT NULL,
                created_at  INTEGER,
                PRIMARY KEY (entity_type, entity_id, field, source)
            )
            """
        )

        # Provenance for EVERY resolved field, including uncontested ones. This
        # is what keeps sparse claims compatible with re-derivability: claims
        # record only conflicts, but the winner's origin is always known, so the
        # resolver can tell whether a value must be recomputed when its source's
        # evidence changes or a provider is disabled.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS resolved_origin (
                entity_type  TEXT NOT NULL,
                entity_id    TEXT NOT NULL,
                field        TEXT NOT NULL,
                source       TEXT NOT NULL,
                tier         TEXT NOT NULL,
                evidence_ref TEXT,
                resolved_at  INTEGER,
                PRIMARY KEY (entity_type, entity_id, field)
            )
            """
        )

        # Semantic links between two live entities (same_identity, variant_of,
        # release_group_member, ...) — the propagation channels the library-wide
        # inference pass depends on. Distinct from entity_id_alias, which only
        # redirects a replaced id; a relation asserts a fact ABOUT two entities.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS entity_relation (
                source_type TEXT NOT NULL,
                source_id   TEXT NOT NULL,
                relation    TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id   TEXT NOT NULL,
                status      TEXT NOT NULL,
                source      TEXT NOT NULL,
                created_at  INTEGER NOT NULL,
                PRIMARY KEY (source_type, source_id, relation, target_type, target_id)
            )
            """
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_relation_target "
            "ON entity_relation(target_type, target_id)"
        )

        # Album-level external matching (Phase 3). A local album cluster is
        # scored against candidate provider releases by tracklist alignment;
        # the top few are kept here with their coverage + track_map so an
        # accepted candidate can drive per-track lookups and its resolved
        # values can be invalidated if it is later rejected/expired.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS release_candidates (
                album_id     TEXT NOT NULL,
                provider     TEXT NOT NULL,          -- musicbrainz|qobuz|deezer
                release_id   TEXT NOT NULL,          -- release mbid / catalogue id
                rg_id        TEXT,                   -- release-group mbid
                score        REAL NOT NULL,
                coverage     REAL NOT NULL,          -- fraction of members explained
                track_map    TEXT,                   -- JSON: track_id -> [disc,pos,rec_id]
                status       TEXT NOT NULL DEFAULT 'candidate',  -- candidate|accepted|rejected
                fetched_at   INTEGER,
                PRIMARY KEY (album_id, provider, release_id)
            )
            """
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_release_candidates_album "
            "ON release_candidates(album_id, status)"
        )

        # Per-track recording identity (AcoustID / MB), separate from grouping.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS recording_identity (
                track_id  TEXT NOT NULL,
                provider  TEXT NOT NULL,
                rec_id    TEXT NOT NULL,
                score     REAL NOT NULL,
                PRIMARY KEY (track_id, provider, rec_id)
            )
            """
        )

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS playlists (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                track_count INTEGER DEFAULT 0,
                image_url TEXT,
                duration INTEGER DEFAULT 0,
                created_by TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_updated INTEGER NOT NULL
            )
            """
        )

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                playlist_track_id TEXT PRIMARY KEY,
                playlist_id TEXT,
                track_id TEXT,
                position INTEGER NOT NULL,
                added_at INTEGER NOT NULL,
                FOREIGN KEY (playlist_id) REFERENCES playlists (id) ON DELETE CASCADE,
                FOREIGN KEY (track_id) REFERENCES tracks (id) ON DELETE CASCADE
            )
            """
        )

        # ---------------------------------------------------------------
        # Indexes
        # ---------------------------------------------------------------

        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_playlist_tracks_playlist_id
            ON playlist_tracks (playlist_id, position)
            """
        )

        # Albums by artist — the artist listing counts them per row.
        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_albums_artist_id
            ON albums (artist_id)
            """
        )

        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_album_id ON tracks (album_id)"
        )

        # Substring searches scan names. Keep that scan off the much larger
        # rows containing artwork paths, tags and audio embeddings.
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_search "
            "ON tracks (title, id, album_id, artist_id)"
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_albums_search ON albums (title, id, artist_id)"
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_artists_search ON artists (name, id)"
        )

        # ---------------------------------------------------------------
        # Views
        # ---------------------------------------------------------------

        await cursor.execute(
            """
            CREATE VIEW IF NOT EXISTS recently_added AS
            SELECT * FROM tracks
            ORDER BY last_updated DESC
            """
        )

        # ---------------------------------------------------------------
        # Embedding job queue (shared by searcher + embedder)
        # ---------------------------------------------------------------

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS embedding_jobs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type   TEXT NOT NULL,
                entity_id     TEXT NOT NULL,
                stage         TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'pending',
                model_version INTEGER NOT NULL DEFAULT 1,
                attempts      INTEGER NOT NULL DEFAULT 0,
                error         TEXT,
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(entity_type, entity_id, stage, model_version)
            )
            """
        )

        # A stage's pending jobs oldest first, as they are claimed.
        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_jobs_claim
                ON embedding_jobs(stage) WHERE status = 'pending'
            """
        )
        await cursor.execute("DROP INDEX IF EXISTS idx_jobs_pending")

        # get_embedding_coverage() is polled: its MAX-per-stage subquery is O(n²)
        # without this, and its counts would read every job's row.
        await cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_jobs_coverage
                ON embedding_jobs(stage, model_version, status, entity_id)
            """
        )
        await cursor.execute("DROP INDEX IF EXISTS idx_jobs_stage_version")

        # ---------------------------------------------------------------
        # Model version registry
        # ---------------------------------------------------------------

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS embedding_model_versions (
                model_name TEXT PRIMARY KEY,
                version    INTEGER NOT NULL DEFAULT 1,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        for model_name in ("clap_audio", "clap_text"):
            await cursor.execute(
                "INSERT OR IGNORE INTO embedding_model_versions VALUES (?, 1, CURRENT_TIMESTAMP)",
                (model_name,),
            )

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS embedding_encoders (
                stage  TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL
            )
            """
        )
        await cursor.executemany(
            "INSERT OR IGNORE INTO embedding_encoders (stage, sha256) VALUES (?, ?)",
            CLAP_ENCODERS_BEFORE_RECORDING.items(),
        )

        # ---------------------------------------------------------------
        # Enricher state (key/value)
        # ---------------------------------------------------------------
        # Small grab-bag of enricher-owned scalars. Currently holds the
        # "enrichment fingerprint" — a signature of the active plugin
        # set / versions / match-affecting config — used to decide
        # whether a restart should re-open previously-FAILED rows.

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS enricher_state (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        # Where the library keeps an artist.jpg, by folder, as the last scan
        # found it.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS artist_pictures (
                folder   TEXT PRIMARY KEY,
                path     TEXT NOT NULL,
                size     INTEGER,
                mtime_ns INTEGER
            )
            """
        )

        # Rows that settled while a source never answered, and when each is
        # worth asking again. Keyed by entity id: the id's prefix names its
        # table.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS enrichment_retries (
                entity_id TEXT PRIMARY KEY,
                attempts  INTEGER NOT NULL,
                retry_at  REAL NOT NULL
            )
            """
        )

        # Tracks that settled while AcoustID refused the keys, which are
        # asked about once it takes them.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS acoustid_owed (
                track_id TEXT PRIMARY KEY
            )
            """
        )

        # ---------------------------------------------------------------
        # Indexer state (key/value)
        # ---------------------------------------------------------------
        # Scan progress published by the indexer subprocess (total files
        # discovered by the pre-count walk vs. files processed so far) so
        # get_indexer_status() can report an "indexing" stage while a scan
        # is running.

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS indexer_state (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        # Tracks a cleanup found missing and kept, as their source reported
        # most of its music missing at once; a rebuild accepts the removal.
        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS held_removals (
                file_path TEXT PRIMARY KEY,
                root      TEXT NOT NULL
            )
            """
        )

        await cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS play_history (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                track_id   TEXT NOT NULL,
                played_at  INTEGER NOT NULL,
                listened_s INTEGER NOT NULL,
                completed  INTEGER NOT NULL,
                skipped    INTEGER NOT NULL
            )
            """
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_play_history_played_at"
            " ON play_history (played_at)"
        )

        await cursor.execute(FAVORITES_DDL)
        await cursor.execute(FAVORITE_ALBUM_MEMBERS_DDL)

        # The fts_tracks FTS5 index is retired — BEST MATCH moved to the server
        # (it now uses the input modules' search()). Drop the orphaned table from
        # existing DBs (idempotent; the search_indexed_at column, if present on an
        # old DB, is simply left unused).
        await cursor.execute("DROP TABLE IF EXISTS fts_tracks")

        # ---------------------------------------------------------------
        # Default data
        # ---------------------------------------------------------------

        current_time = int(time.time())
        await cursor.execute(
            "INSERT OR IGNORE INTO artists (id, name, last_updated) VALUES ('unknown_artist', 'Unknown Artist', ?)",
            (current_time,),
        )
        await cursor.execute(
            "INSERT OR IGNORE INTO albums (id, title, artist_id, last_updated) VALUES ('unknown_album', 'Unknown Album', 'unknown_artist', ?)",
            (current_time,),
        )

        # ---------------------------------------------------------------
        # Column migrations for existing DBs (CREATE TABLE IF NOT EXISTS won't
        # add columns). Idempotent; runs in the single-writer startup txn.
        # ---------------------------------------------------------------
        await cursor.execute("PRAGMA table_info(tracks)")
        track_cols = {row[1] for row in await cursor.fetchall()}
        # Only a position supplied by a folder may follow a folder rename.
        # Existing disc numbers remain authoritative.
        if "folder_disc_number" not in track_cols:
            await cursor.execute("ALTER TABLE tracks ADD COLUMN folder_disc_number INTEGER")
        if "enriched" not in track_cols:
            await cursor.execute("ALTER TABLE tracks ADD COLUMN enriched INTEGER DEFAULT 0")
        for col in ("cue_segment", "cue_signature", "cue_file_id"):
            if col not in track_cols:
                await cursor.execute(f"ALTER TABLE tracks ADD COLUMN {col} TEXT")
        # Lets the repair below find cue tracks without reading every row.
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_cue ON tracks (id) WHERE cue_segment IS NOT NULL"
        )
        if {"cue_segment", "track_number", "mbid", "match_score", "match_similarity", "enriched"} <= track_cols:
            # Earlier enrichment could replace a cue position and attach that slot's recording.
            await cursor.execute(
                """
                UPDATE tracks
                SET track_number = json_extract(cue_segment, '$.number'),
                    mbid = NULL, match_score = NULL, match_similarity = NULL, enriched = 0
                WHERE cue_segment IS NOT NULL AND json_valid(cue_segment)
                  AND json_type(cue_segment, '$.number') = 'integer'
                  AND track_number IS NOT json_extract(cue_segment, '$.number')
                """
            )
        album_gain_columns = ("replaygain_album_gain", "replaygain_album_peak")
        for col in album_gain_columns:
            if col not in track_cols:
                await cursor.execute(f"ALTER TABLE tracks ADD COLUMN {col} REAL")
        if any(col not in track_cols for col in album_gain_columns):
            await cursor.execute(
                "SELECT track_id, raw_tags FROM track_evidence WHERE raw_tags IS NOT NULL"
            )
            async for track_id, raw_tags in cursor:
                try:
                    tags = json.loads(raw_tags)
                except (ValueError, TypeError):
                    continue
                if not isinstance(tags, dict):
                    continue
                gains = read_replaygain(tags)
                await conn.execute(
                    "UPDATE tracks SET replaygain_album_gain = ?, replaygain_album_peak = ? WHERE id = ?",
                    (
                        gains.get("replaygain_album_gain"),
                        gains.get("replaygain_album_peak"),
                        track_id,
                    ),
                )
        for col in ("mood_valence", "mood_arousal"):
            if col not in track_cols:
                await cursor.execute(f"ALTER TABLE tracks ADD COLUMN {col} REAL")
                logger.info("Added tracks.%s column", col)
        # Nearest mood scans every analysed track, but needs only these values.
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_mood "
            "ON tracks (mood_valence, mood_arousal, id) WHERE mood_valence IS NOT NULL"
        )
        # Per-field origin/era columns (Phase 2c) — one column, one meaning, so
        # inference can never launder a release fact into a recording fact.
        # recording_year: a track can predate the release it appears on;
        # language: a track can differ from the release's language.
        if "recording_year" not in track_cols:
            await cursor.execute("ALTER TABLE tracks ADD COLUMN recording_year INTEGER")
            logger.info("Added tracks.recording_year column")
        if "language" not in track_cols:
            await cursor.execute("ALTER TABLE tracks ADD COLUMN language TEXT")
            logger.info("Added tracks.language column")
        # Track-level cover for singles: a track on unknown_album has no album
        # row to carry its embedded art.
        if "image_url" not in track_cols:
            await cursor.execute("ALTER TABLE tracks ADD COLUMN image_url TEXT")
            logger.info("Added tracks.image_url column")

        # Origin/era metadata (nationality + language + first-release year) so
        # queries like "italian 80s" resolve on structured facts instead of CLAP,
        # which can't perceive nationality or decade from audio. Best-effort
        # columns — NOT added to *_REQUIRED_FIELDS, so a missing value never
        # marks an entity as failed-enrichment.
        await cursor.execute("PRAGMA table_info(artists)")
        artist_cols = {row[1] for row in await cursor.fetchall()}
        for col in ("country", "area"):
            if col not in artist_cols:
                await cursor.execute(f"ALTER TABLE artists ADD COLUMN {col} TEXT")
                logger.info("Added artists.%s column", col)

        await cursor.execute("PRAGMA table_info(albums)")
        album_cols = {row[1] for row in await cursor.fetchall()}
        if "language" not in album_cols:
            await cursor.execute("ALTER TABLE albums ADD COLUMN language TEXT")
            logger.info("Added albums.language column")
        if "original_year" not in album_cols:
            await cursor.execute("ALTER TABLE albums ADD COLUMN original_year INTEGER")
            logger.info("Added albums.original_year column")
        # Release country (Phase 2c) — distinct from artists.country (origin);
        # a release can be issued in a different country than the artist's.
        if "country" not in album_cols:
            await cursor.execute("ALTER TABLE albums ADD COLUMN country TEXT")
            logger.info("Added albums.country column")
        # Marks covers produced by the procedural artwork generator, so the
        # FAILED-row retry sweep can clear them and give real sources
        # another chance when the enrichment setup changes.
        if "image_generated" not in album_cols:
            await cursor.execute(
                "ALTER TABLE albums ADD COLUMN image_generated INTEGER DEFAULT 0"
            )
            logger.info("Added albums.image_generated column")

        # Parsed cue tracklist (JSON) for single-file CD rips.
        await cursor.execute("PRAGMA table_info(track_evidence)")
        ev_cols = {row[1] for row in await cursor.fetchall()}
        if "cue_tracks" not in ev_cols:
            await cursor.execute("ALTER TABLE track_evidence ADD COLUMN cue_tracks TEXT")
            logger.info("Added track_evidence.cue_tracks column")
        # NULL on rows read before picture types were recorded.
        if "art_type" not in ev_cols:
            await cursor.execute("ALTER TABLE track_evidence ADD COLUMN art_type INTEGER")
            logger.info("Added track_evidence.art_type column")
        # NULL on rows read before pictures were hashed apart from the scan.
        if "art_digest" not in ev_cols:
            await cursor.execute("ALTER TABLE track_evidence ADD COLUMN art_digest TEXT")
            logger.info("Added track_evidence.art_digest column")
        # NULL on fingerprints kept before the length they go with was.
        if "fp_duration" not in ev_cols:
            await cursor.execute("ALTER TABLE track_evidence ADD COLUMN fp_duration REAL")
            logger.info("Added track_evidence.fp_duration column")
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_track_evidence_art_digest "
            "ON track_evidence (art_digest)"
        )
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_track_evidence_unhashed_art "
            "ON track_evidence (art_digest) WHERE art_phash IS NULL"
        )
        # NULL on the rows read before these were kept.
        for column in (
            "tag_gaps",
            "path_parse",
            "mb_recording_id",
            "mb_release_id",
            "mb_release_group_id",
            "mb_release_track_id",
            "mb_artist_ids",
            "mb_album_artist_ids",
        ):
            if column not in ev_cols:
                await cursor.execute(
                    f"ALTER TABLE track_evidence ADD COLUMN {column} TEXT"
                )
                logger.info("Added track_evidence.%s column", column)
        await cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_track_evidence_unfilled_paths "
            "ON track_evidence (track_id) "
            "WHERE tag_gaps IS NOT NULL AND path_parse IS NULL"
        )

        await _build_listing_indexes(cursor)

        # Backfill file identity from existing tracks (path-hash id becomes
        # file_id; last_updated is the best first_indexed for legacy rows).
        # Columns selected conditionally so a pre-size/mtime tracks table still
        # migrates. Idempotent via OR IGNORE. The missing ids are found from the
        # indexes alone: this runs on every start, and the rows are large.
        size_expr = "file_size" if "file_size" in track_cols else "NULL"
        mtime_expr = "modified_time" if "modified_time" in track_cols else "NULL"
        first_expr = (
            "COALESCE(last_updated, ?)" if "last_updated" in track_cols else "?"
        )
        await cursor.execute(
            f"""
            INSERT OR IGNORE INTO library_file
                (file_id, current_path, size_bytes, modified_at, first_indexed)
            SELECT id, file_path, {size_expr}, {mtime_expr}, {first_expr}
            FROM tracks WHERE cue_segment IS NULL AND id IN (
                SELECT t.id FROM tracks t WHERE NOT EXISTS (
                    SELECT 1 FROM library_file lf WHERE lf.file_id = t.id
                )
            )
            """,
            (current_time,),
        )

        # VA (mood) head migration (after the columns above exist). On a head
        # version change, clear stale mood so the backfill recomputes it with the
        # new head — no manual cleanup. (A re-embed clears mood separately.)
        await cursor.execute(
            "SELECT version FROM embedding_model_versions WHERE model_name = 'va_head'"
        )
        row = await cursor.fetchone()
        if (row[0] if row else 0) != VA_HEAD_VERSION:
            await cursor.execute(
                "UPDATE tracks SET mood_valence = NULL, mood_arousal = NULL "
                "WHERE mood_valence IS NOT NULL"
            )
            await cursor.execute(
                "INSERT INTO embedding_model_versions (model_name, version, updated_at) "
                "VALUES ('va_head', ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(model_name) DO UPDATE SET "
                "version = excluded.version, updated_at = CURRENT_TIMESTAMP",
                (VA_HEAD_VERSION,),
            )
            logger.info("VA head v%d: cleared mood (V,A) for recompute", VA_HEAD_VERSION)

        await conn.commit()

    await asyncio.to_thread(_init_embedding_snapshot, db_path)

    # ---------------------------------------------------------------
    # sqlite-vec virtual tables (optional — loaded as extension)
    # ---------------------------------------------------------------

    await _init_vec_tables(db_path)

    logger.info("Database schema initialized: %s", db_path)


def ensure_embedding_snapshot(conn: sqlite3.Connection) -> None:
    """Create ``embedding_snapshot``, carrying over the keyless table an
    earlier version's rebuild left: rows that record the file's size and
    mtime stay restorable, rows that do not are dropped as unverifiable.

    Every step is safe to repeat, so a run cut short is finished by the next.
    The caller commits.
    """
    current = _columns(conn, "embedding_snapshot")
    if current and "removed_at" not in current:
        conn.execute("ALTER TABLE embedding_snapshot RENAME TO embedding_snapshot_legacy")
    conn.execute(EMBEDDING_SNAPSHOT_DDL)
    if "cue_segment" not in _columns(conn, "embedding_snapshot"):
        conn.execute("ALTER TABLE embedding_snapshot ADD COLUMN cue_segment TEXT")
    legacy = _columns(conn, "embedding_snapshot_legacy")
    if not legacy:
        return
    if {"file_size", "modified_time"} <= legacy:
        conn.execute(
            f"""
            INSERT OR REPLACE INTO embedding_snapshot ({_SNAPSHOT_COLUMNS}, removed_at)
            SELECT {_SNAPSHOT_COLUMNS}, CAST(strftime('%s', 'now') AS INTEGER)
            FROM embedding_snapshot_legacy
            WHERE embedding_clap_audio IS NOT NULL
            """
        )
    conn.execute("DROP TABLE embedding_snapshot_legacy")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _init_embedding_snapshot(db_path: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        ensure_embedding_snapshot(conn)
        conn.commit()


async def _init_vec_tables(db_path: str) -> None:
    """Load sqlite-vec and create CLAP vector tables, migrating older formats.

    vec0 columns are typed. Legacy builds stored ``float[512]``; we now store
    ``int8[512]``. On a format mismatch (PRAGMA user_version) we drop the typed
    vec tables and clear the embedding blobs; the bumped
    ``CLAP_MODEL_VERSION`` reschedules the jobs that recompute them.
    Until they refill, a typed-mismatch MATCH raises and the search layer reads
    it as "no vector hits" — KNN search is empty but never crashes.
    """
    try:
        import sqlite_vec
    except Exception as e:
        logger.warning("sqlite-vec not available (%s); KNN search disabled", e)
        return

    try:
        async with aiosqlite.connect(db_path) as conn:
            await apply_library_pragmas(conn)
            await conn.enable_load_extension(True)
            await conn.load_extension(sqlite_vec.loadable_path())
            await conn.enable_load_extension(False)

            cursor = await conn.cursor()
            await cursor.execute("PRAGMA user_version")
            row = await cursor.fetchone()
            fmt = row[0] if row else 0
            if fmt != CLAP_EMBED_FORMAT_VERSION:
                if fmt != 0:
                    logger.warning(
                        "CLAP embedding format v%d -> v%d: dropping vector tables "
                        "and clearing stored embeddings for recompute",
                        fmt,
                        CLAP_EMBED_FORMAT_VERSION,
                    )
                # Drop the typed vec0 tables (DROP needs the loaded extension)
                # so they are recreated below with the new dtype.
                for vec_table, _pk in _VEC_AUDIO_TABLES + _VEC_TEXT_TABLES:
                    await cursor.execute(f"DROP TABLE IF EXISTS {vec_table}")
                # Clear stale embedding blobs so the embedder recomputes them and
                # mean-pooled aggregates never mix old- and new-format vectors.
                await cursor.execute(
                    "UPDATE tracks SET embedding_clap_audio = NULL, "
                    "embedding_clap_text = NULL, embedding_version = 0, "
                    "embedded_at = NULL"
                )
                await cursor.execute(
                    "UPDATE albums SET embedding_clap = NULL, "
                    "embedding_clap_text = NULL"
                )
                await cursor.execute(
                    "UPDATE artists SET embedding_clap = NULL, "
                    "embedding_clap_text = NULL"
                )
                # PRAGMA can't be parameterised; the value is a trusted constant.
                await cursor.execute(
                    f"PRAGMA user_version = {int(CLAP_EMBED_FORMAT_VERSION)}"
                )
                await conn.commit()

            for vec_table, pk_col in _VEC_AUDIO_TABLES + _VEC_TEXT_TABLES:
                await cursor.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS {vec_table}
                    USING vec0({pk_col} TEXT PRIMARY KEY, embedding int8[{_CLAP_DIMS}])
                    """
                )
            await conn.commit()

        logger.info("sqlite-vec extension loaded; CLAP int8 vector tables ready")
    except Exception as e:
        logger.warning("sqlite-vec vec table init failed (%s); KNN search disabled", e)
