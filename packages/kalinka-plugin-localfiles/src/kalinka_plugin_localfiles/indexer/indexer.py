#!/usr/bin/env python3
import os
import sys
import json
import time
import logging
import asyncio
import collections
import contextlib
import functools
import itertools
import multiprocessing
import signal
from dataclasses import dataclass, replace
from typing import (
    AbstractSet,
    Any,
    AsyncIterator,
    Awaitable,
    BinaryIO,
    Callable,
    ContextManager,
    Deque,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from pathlib import Path

import mutagen
from mutagen.mp3 import MP3
from mutagen.flac import FLAC
from mutagen.oggvorbis import OggVorbis
from mutagen.id3 import ID3
from mutagen.dsf import DSF
from mutagen.dsdiff import DSDIFF
from mutagen.musepack import Musepack

from ..replaygain_tags import read_musepack_replaygain, read_replaygain
from kalinka_plugin_sdk.media.adts import AdtsFile
from kalinka_plugin_sdk.media.formats import is_supported_audio_file
from kalinka_plugin_sdk.media.dsd import native_dsdiff_tags
from kalinka_plugin_sdk.media.folder_art import is_cover_image_name
from ..utils.artist_pictures import artist_picture_in, is_artist_picture_name
from kalinka_plugin_sdk.media.mp4 import Mp4Audio
from kalinka_plugin_sdk.media.musepack import ape_comments
from kalinka_plugin_sdk.media.tags import TAG_READERS, EmbeddedCover, TagReader
from kalinka_plugin_sdk.media.unplayable import READERS_VERSION, UnplayableFile
from ..cue_audio import CueSegment
from ..config_model import LocalFilesConfig
from ..db_connection import in_one_transaction, shared_connection
from ..scan_control import IndexerBusy, ScanControl
from .rescan_schedule import DailyRescan
from ..filename_model import get_parser, names_a_vinyl_side, parse_music_path
from ..filename_model.assembler import ASSEMBLER_VERSION, PathMetadata
from kalinka_plugin_sdk.files import in_housekeeping, is_housekeeping_dir
from ..resolution.resolver import (
    FILENAME,
    FOLDER_NAME,
    GUESSED,
    LOCALLY_DERIVED,
    OBSERVED,
    TAG_CONSENSUS,
)
from ..utils.artwork_store import (
    dhash_bytes,
    picture_digest,
    sweep_artwork,
)
from ..utils.watched_file import WatchedFile
from ..utils.years import year_from_date
from ..worker_utils import background_workers, map_bounded, nudge
from ..storage import (
    PROBE_TIMEOUT_S,
    ChangeKind,
    ChangeWatcher,
    DirEntry,
    FileStat,
    FileStorage,
    RootStatus,
    StorageResolver,
    build_resolver,
    is_within,
    library_roots,
    media_type_of,
    storage_failure,
)
from ..utils.name_utils import (
    album_folder_for_path,
    clean_display_name,
    repair_tag_text,
)
from .cue import CueSheetRefused, CueSheets
from .id_generator import (
    generate_artist_id,
    generate_album_id,
    generate_track_id,
)
from .artwork_resolver import ArtworkResolver, Listings
from .indexer_db import AsyncIndexerDb, IndexedKeys
from .source_retries import SourceRetries
from .startup_walk import StartupWalk
from .tag_ids import TAG_IDS_VERSION, disc_tags, tag_ids_from_raw
from .write_pacer import WritePacer


# V/A-compilation classification (thresholds, folder heuristics, title
# helpers) lives in clustering.classify so the planner and this pass share it.
from ..clustering.classify import (  # noqa: E402
    GENERIC_FOLDER_RE as _GENERIC_FOLDER_RE,
    VA_MIN_ARTIST_UNIQUENESS,
    VA_MIN_DISTINCT_ARTISTS,
    VARIOUS_ARTISTS_ID,
    compilation_title as _compilation_title,
    strip_artist_prefix as _strip_artist_prefix,
)


# Base64 images, kept out of the evidence as APIC frames are for ID3.
_PICTURE_COMMENTS = ("metadata_block_picture", "coverart")


def _comment_lists(comments) -> Dict[str, List[str]]:
    """Each key's values, read in one pass: mutagen's Vorbis comments, a
    list of (key, value) pairs, look every key up by walking all of them."""
    if isinstance(comments, mutagen.FileType):
        comments = comments.tags or []
    if isinstance(comments, list):
        lists: Dict[str, List[str]] = {}
        for key, value in comments:
            lists.setdefault(key.lower(), []).append(value)
        return lists
    return {key: list(comments[key]) for key in comments.keys()}


#: Bumped whenever the embedded-cover readers start choosing differently, so
#: the covers of files already indexed are read once more. 1: ID3 pictures
#: are chosen by their type rather than their description.
COVER_READERS_VERSION = 1

#: The formats whose cover sits in an ID3 tag, which version 1 re-reads.
_ID3_COVER_TYPES = frozenset(
    ("audio/mpeg", "audio/wav", "audio/aac", "audio/x-dsf", "audio/x-dff")
)

#: What a tag read fetches at a time. A tag reader looks at the start of a
#: file and at its end, a share sends this much for each, and a header
#: rarely needs more.
TAG_READ_AHEAD_BYTES = 64 * 1024


@dataclass(frozen=True)
class _TagFormat:
    """How one kind of audio file is indexed: the SDK's reader for its tags
    and cover, and this module's extraction of everything it records."""

    reader: TagReader
    #: Fills metadata from the indexer, the parsed file, the open file and
    #: the metadata so far.
    extract: Callable[["FileIndexer", Any, BinaryIO, Dict], Dict]

    @property
    def read(self) -> Callable[[BinaryIO], Any]:
        return self.reader.read

    @property
    def cover(self) -> Callable[[Any], Optional[EmbeddedCover]]:
        return self.reader.cover

    @property
    def read_tags(self) -> Optional[Callable[[BinaryIO], Any]]:
        return self.reader.read_tags

    @property
    def read_ahead_bytes(self) -> int:
        ahead = self.reader.read_ahead_bytes
        return TAG_READ_AHEAD_BYTES if ahead is None else ahead


# How often the file watcher checks whether a lost root came back.
REARM_CHECK_INTERVAL_S = 15.0

# How long a watcher blocks for a batch of changes. Long enough that the
# wait sits in the kernel rather than spinning, short enough that a stop
# signal is noticed promptly.
WATCH_POLL_INTERVAL_S = 1.0

def rearm_needs_rescan(
    unmount_seen: bool,
    status: RootStatus,
    stored_signature: Optional[str],
) -> bool:
    """Whether a re-armed root owes a rescan, or was just an autofs bounce.

    An unmounted root that returns with the mount identity the library was
    indexed from is the same filesystem — remote changes are invisible to
    inotify regardless, so rescans cover them and a
    bounce-triggered rescan adds nothing. ``unmount_seen`` is False when a
    rescan is owed unconditionally (startup deferral, deleted root).

    The folder ID is not compared: FAT numbers folders afresh on every
    mount, which would make every bounce a rescan. The purge guard settles
    a changed folder ID itself (:meth:`FileIndexer._vouched_for`).
    """
    if not unmount_seen:
        return True
    return not (stored_signature and status.identity and status.matches(stored_signature))


# Configure logger for watchfiles.main only to WARNING level
watchfiles_logger = logging.getLogger("watchfiles.main")
watchfiles_logger.setLevel(logging.WARNING)
aiosqlite_logger = logging.getLogger("aiosqlite")
aiosqlite_logger.setLevel(logging.WARNING)

logger = logging.getLogger("indexer")


# Global variables to manage indexer state
_indexer_task: Optional[asyncio.Task] = None
_indexer_queue: asyncio.Queue = asyncio.Queue()
_file_watcher_task: Optional[asyncio.Task] = None
_file_watcher_stop_event: asyncio.Event = asyncio.Event()
_shutdown_event = asyncio.Event()
# In-process handoff to the enricher worker (both run in the librarian
# process). Set by librarian.async_main; None only in unit tests that
# exercise FileIndexer without a running enricher.
_enricher_queue: Optional[asyncio.Queue] = None
# Set while folders are watched: the first scan then waits for the watches.
_startup_walk: Optional[StartupWalk] = None
_embedder_nudge_queue: Optional[multiprocessing.Queue] = None


async def trigger_enricher_update(data):
    """Trigger the enricher update with the given data"""
    if not data:
        logger.warning("No data provided to trigger enricher update")
        return

    logger.debug(f"Triggering enricher update with data: {data}")

    # Even with the enricher off: the audio is embedded once the files are organized.
    nudge(_embedder_nudge_queue)

    if _enricher_queue is None:
        logger.debug("Enricher queue not initialized; skipping enrich trigger")
        return

    await _enricher_queue.put(data)


#: Rows many files contribute to, where a guess must not displace a tag.
_SHARED_ENTITIES = ("artist", "album")
#: The library-wide rows that stand in for "nobody named this".
_PLACEHOLDER_IDS = ("unknown_artist", "unknown_album")
# Paths parsed per trip off the event loop, and tracks written per transaction.
_PATHS_PER_FILL = 64
# Stored tags read per transaction when a library's MusicBrainz ids are kept.
_TAGS_PER_BACKFILL = 500
# Fewer files cost less looked up one by one than every key the library holds loaded.
_FILES_WORTH_LOADING_KEYS = 64
_READ_AHEAD_CHUNK = 24
_READ_AHEAD_WORKERS = 4
# Enough to keep the workers reading through a batch write; a few MB of tags.
_READ_AHEAD_FILES = 2048
# Longer than any healthy chunk takes, even off a disk spinning up.
_READ_AHEAD_PATIENCE_S = 30.0


#: The track columns a path can supply, by the tag gap each one fills.
_PATH_COLUMNS = {
    "title": "title",
    "artist": "artist_id",
    "track_number": "track_number",
    "disc_number": "disc_number",
}


def _tag_gaps(metadata: Dict, file_path: str) -> List[str]:
    """What the file's own tags left out that its path could still supply.

    Asked before parsing rather than after, because a fully tagged file would
    have every path-derived value discarded anyway. A missing disc number
    counts only where a path can actually name one: inside a disc
    subdirectory, or on a file whose own name opens on a vinyl side. Most
    single-disc rips are neither and carry no DISCNUMBER at all.

    A side-lettered rip is otherwise invisible here — it tags artist, title,
    year and a track number that restarts at 1 on every side, so without this
    the four sides interleave and nothing ever asks the path why.
    """
    gaps = [field for field in ("artist", "title") if not metadata.get(field)]
    gaps += [
        field for field in ("track_number", "year") if metadata.get(field) is None
    ]
    if metadata.get("disc_number") is None and (
        album_folder_for_path(file_path) != os.path.dirname(file_path)
        or names_a_vinyl_side(file_path)
    ):
        gaps.append("disc_number")
    return gaps


def _awaiting_fill(track_id: str, file_path: str, gaps: List[str]) -> Dict[str, Any]:
    """A track just read, as :meth:`AsyncIndexerDb.get_tracks_awaiting_path_fill`
    would list it."""
    return {"id": track_id, "file_path": file_path, "tag_gaps": gaps, "path_parse": None}


def _filename_model_identity() -> str:
    """Which filename model and assembler a path was read with."""
    return json.dumps(
        {**get_parser().identity(), "assembler_version": ASSEMBLER_VERSION},
        sort_keys=True,
    )


def _settled(stat: FileStat, quiescence_seconds: float) -> bool:
    """Whether a file has gone unchanged long enough to be read. A negative
    age is a clock ahead of ours, which says nothing either way."""
    if quiescence_seconds <= 0:
        return True
    age = time.time() - stat.mtime_ns / 1_000_000_000
    return not 0 <= age < quiescence_seconds


def _measure_and_read(
    indexer: "FileIndexer",
    file_path: str,
    read: bool,
    identities: FrozenSet[Tuple[str, str]],
) -> Tuple[Optional[FileStat], Optional[Tuple[Optional[Dict], Optional[FileStat]]]]:
    """Measure a file and, when ``read`` and it has settled and is no file
    of the library's moved here, read it in the same go: its stat, and its
    metadata with its stat once read. A stat of None is a file gone."""
    storage = indexer.storage.for_path(file_path)
    try:
        stat = storage.stat(file_path)
    except FileNotFoundError:
        return None, None
    if (
        read
        and _settled(stat, indexer.config.quiescence_seconds)
        and (
            stat.identity is None
            or (stat.identity.device, stat.identity.inode) not in identities
        )
    ):
        return stat, _read_then_measure(indexer, storage, file_path)
    return stat, None


def _read_then_measure(
    indexer: "FileIndexer", storage: FileStorage, file_path: str
) -> Tuple[Optional[Dict], Optional[FileStat]]:
    metadata = indexer._extract_metadata(storage, file_path)
    # A batch holds rows until written, so the digest stands in for the picture.
    if metadata:
        metadata.pop("album_art", None)
    # A writer can resume after the quiescence check, including during parsing.
    try:
        return metadata, storage.stat(file_path)
    except FileNotFoundError:
        return metadata, None


#: The indexer whose files forked workers read ahead, and the identities
#: of the library's files; set before they fork, so no task carries them.
_reading_ahead_for: Optional[Tuple["FileIndexer", FrozenSet[Tuple[str, str]]]] = None


def _start_reading_ahead() -> None:
    """In a new worker: leave the server's signals to the server. Through
    the handlers and wakeup descriptor it inherits, a signal sent to the
    worker would reach the server's event loop."""
    with contextlib.suppress(ValueError):
        signal.set_wakeup_fd(-1)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _read_ahead(paths: List[str]) -> List:
    """In a worker: :func:`_measure_and_read` of each of ``paths``, or None
    for one that failed, which the scan then reads itself."""
    indexer, identities = _reading_ahead_for
    results = []
    for path in paths:
        try:
            results.append(_measure_and_read(indexer, path, True, identities))
        except Exception:  # noqa: BLE001 - the scan's own read reports it
            results.append(None)
    return results


FileChanges = Dict[str, str | Set[str] | None]


def _collect_changes(items: Dict[str, Set[str]], changes: FileChanges) -> None:
    for key, ids in changes.items():
        if isinstance(ids, set):
            items[key].update(ids)
        elif ids:
            items[key].add(ids)


def _indexed_as(
    track: Optional[Dict[str, Any]], size: int, mtime: int, cue_signature: Optional[str],
) -> bool:
    """Whether the library's row for a file records this size and mtime."""
    return (
        track is not None
        and track["file_size"] == size
        and track["modified_time"] == mtime
        and track.get("cue_signature") == cue_signature
    )


#: Fewest missing tracks of one source that can make a cleanup hold back.
HELD_REMOVAL_MIN_TRACKS = 20

#: Tracks of a source asked about, spread across it, to judge the rest of it.
SPOT_CHECKED_TRACKS = 8


def _too_much_to_lose(gone: int, expected: int) -> bool:
    """Whether a source that reports ``gone`` of the ``expected`` tracks it
    should hold missing at once more likely has storage trouble than a
    deleted library.

    A share whose drive drops out under its server can go on answering for
    the share while reporting every file in it missing, which no check of
    the root can tell from a library emptied on purpose. Rebuilding the
    library is how someone who did empty it says so.
    """
    return gone >= HELD_REMOVAL_MIN_TRACKS and gone * 2 > expected


def _spread(paths: Iterable[str]) -> List[str]:
    """Up to :data:`SPOT_CHECKED_TRACKS` of ``paths``, evenly spaced in path
    order and so across the folders they fill."""
    ordered = sorted(paths)
    step = max(1, len(ordered) // SPOT_CHECKED_TRACKS)
    return ordered[::step][:SPOT_CHECKED_TRACKS]


@dataclass(frozen=True)
class _IndexedFrom:
    """The storage and folder a music root was last found holding music on,
    as the purge guard compares them."""

    signature: Optional[str]
    folder: Optional[str]


@dataclass(frozen=True)
class _ParentRow:
    """The artist or album row a file belongs to, as found before any of the
    file's rows are written."""

    id: str
    #: The row to insert if the library still has none once the file's
    #: transaction begins; None for an album found already.
    new_row: Optional[Dict[str, Any]] = None


class _WrittenTogether:
    """What the files one transaction writes have already seen to, so the
    rest of them need not: the artists and albums looked up or created,
    the artist origins recorded, and the albums whose statistics are
    brought up to date once all of them are written."""

    __slots__ = ("artists", "artist_origins", "albums", "stale_albums")

    def __init__(self) -> None:
        self.artists: Set[str] = set()
        self.artist_origins: Set[Tuple[str, bool]] = set()
        self.albums: Set[str] = set()
        self.stale_albums: Set[str] = set()


class ReadAhead:
    """Files read by forked worker processes ahead of a scan, a chunk of
    them per task, each handed to the scan as it comes to it.

    Reading a file's tags is Python through and through, so one process
    reads one file at a time whatever the cores; the scan itself still
    writes every row. A worker gives back what :func:`_measure_and_read`
    would have, or None for a file the scan should read itself.

    At most ``_READ_AHEAD_FILES`` files are out at once, so what is read
    but not yet written stays small however large the scan. A chunk not back
    within ``_READ_AHEAD_PATIENCE_S`` of the scan coming to it is read by
    the scan instead: a worker forked while another thread held a lock it
    needs waits forever. Closing ends the workers, stuck or not.

    @note Made, used and closed by one scan on the event loop's thread,
        while :data:`_reading_ahead_for` is set.
    """

    def __init__(self, paths: Iterable[str], workers: int):
        self._paths = iter(paths)
        self._window = max(1, _READ_AHEAD_FILES // _READ_AHEAD_CHUNK)
        self._loop = asyncio.get_running_loop()
        self._pool = multiprocessing.get_context("fork").Pool(
            workers, initializer=_start_reading_ahead
        )
        self._chunks: Deque[Tuple[asyncio.Future, List[str]]] = collections.deque()
        self._waiting: Dict[str, Tuple[asyncio.Future, int]] = {}
        self._fill()

    def _fill(self) -> None:
        while len(self._chunks) < self._window:
            chunk = list(itertools.islice(self._paths, _READ_AHEAD_CHUNK))
            if not chunk:
                return
            future = self._loop.create_future()
            self._pool.apply_async(
                _read_ahead,
                (chunk,),
                callback=functools.partial(self._settle, future),
                error_callback=functools.partial(self._settle_unread, future),
            )
            self._chunks.append((future, chunk))
            for n, path in enumerate(chunk):
                self._waiting[path] = (future, n)

    def _settle(self, future: asyncio.Future, results: Optional[List]) -> None:
        """In the pool's thread: hand a chunk's results to the scan."""
        with contextlib.suppress(RuntimeError):  # the loop has closed
            self._loop.call_soon_threadsafe(_settle_once, future, results)

    def _settle_unread(self, future: asyncio.Future, _error: BaseException) -> None:
        self._settle(future, None)

    def _passed(self, future: asyncio.Future, n: int) -> None:
        """The scan has come to the ``n``-th file of ``future``'s chunk, so
        it is done with every chunk before it, and with this one at its
        last file."""
        while self._chunks:
            head, paths = self._chunks[0]
            if head is future and n + 1 < len(paths):
                return
            self._chunks.popleft()
            for path in paths:
                self._waiting.pop(path, None)
            if head is future:
                return

    async def take(self, path: str) -> Optional[Tuple]:
        """What a worker read of ``path``, or None if none was asked to or
        it could not."""
        waiting = self._waiting.pop(path, None)
        if waiting is None:
            return None
        future, n = waiting
        self._passed(future, n)
        self._fill()
        if not future.done():
            try:
                await asyncio.wait_for(asyncio.shield(future), _READ_AHEAD_PATIENCE_S)
            except asyncio.TimeoutError:
                logger.warning(
                    "A worker reading ahead has not answered in %.0f s; the "
                    "scan reads its files itself",
                    _READ_AHEAD_PATIENCE_S,
                )
                _settle_once(future, None)
        results = future.result()
        return None if results is None else results[n]

    def close(self) -> None:
        self._pool.terminate()


def _settle_once(future: asyncio.Future, results: Optional[List]) -> None:
    if not future.done():
        future.set_result(results)


class _PathFill(NamedTuple):
    """What one pass of :meth:`FileIndexer._fill_from_paths` did."""

    #: Tracks given at least one value by their path.
    tracks: Set[str]
    #: Artists their paths named that the library did not have.
    artists: Set[str]
    #: Whether a track was left because its folder could not be reached.
    unreached: bool


class FileIndexer:
    #: The cue sheets of the files being indexed, while a batch of them is.
    _cue_sheets: Optional[CueSheets] = None

    def __init__(
        self,
        config: LocalFilesConfig,
        db_manager: AsyncIndexerDb,
        storage: Optional[StorageResolver] = None,
        busy: Optional[IndexerBusy] = None,
    ):
        self.config = config
        self.db_manager = db_manager
        self._busy = busy
        # Every file this class reads goes through the resolver, so a music
        # folder may be a path on this machine or a share it talks to
        # itself. Injectable so a test can drive the indexer over storage
        # that is neither.
        self.storage = storage or build_resolver(config)
        # Canonical form of each music folder and source. This is the access
        # boundary: only files under one of these are indexed, and
        # cleanup_stale_tracks purges anything that falls outside them.
        self.music_folders = library_roots(config, self.storage)
        self.artwork_path = Path(config.artwork_path).expanduser().resolve()
        self.artwork_resolver = ArtworkResolver(
            db_manager,
            self.storage,
            self.artwork_path,
            self.music_folders,
            self._embedded_art,
        )
        self.running = False
        self.lock = asyncio.Lock()
        self._deferred_files: Dict[str, float] = {}
        self._source_retries = SourceRetries()
        # Listed by a walk but not there when processed, e.g. a dangling link.
        self._vanished: Set[str] = set()
        # A scan or watched batch parses its files' paths together, once all are read.
        self._batch_fills_paths = False
        # Scan progress (full scans only): total from the pre-count walk,
        # processed incremented per file. Published to the indexer_state
        # table in batches so /indexer/status can show an "indexing" stage.
        # _scan_active gates publishing — scan_folder also runs for inotify
        # dir-added batches, where there is no meaningful total.
        self._scan_active = False
        self._scan_total = 0
        self._scan_processed = 0
        self._scan_changed = 0
        # [total, done] of what a full scan does once every file is read.
        self._organizing = [0, 0]
        self._last_scan_at: Optional[float] = None
        self._scan_progress_written_at = 0.0

    async def start(self) -> bool:
        """Run a full scan; whether it completed, which one that failed or
        found another already running did not."""
        async with self.lock:
            if self.running:
                logger.warning("Indexer already running, skipping")
                return False
            self.running = True

        try:
            await self.run_scan()
            logger.debug("Indexer scan completed")
            return True
        except Exception as e:
            logger.exception(f"Error running indexer scan: {str(e)}")
            return False
        finally:
            async with self.lock:
                self.running = False

    async def run_scan(self):
        """Check every configured root, retaining the last completed check.

        The whole check shares one database connection.
        """
        async with shared_connection(self.config.db_path):
            previous = await self.db_manager.get_scan_progress()
            self._last_scan_at = (previous or {}).get("last_scan_at")
            self._scan_total = self._scan_processed = self._scan_changed = 0
            self._organizing = [0, 0]
            self._scan_active = self._batch_fills_paths = True
            await self._publish_scan_progress(force=True)
            try:
                await self._run_scan()
                self._last_scan_at = time.time()
            finally:
                self._scan_active = self._batch_fills_paths = False
                self._organizing = [0, 0]
                await self._publish_scan_progress(force=True)

    def _working(self) -> ContextManager[None]:
        return self._busy.hold() if self._busy else contextlib.nullcontext()

    async def _run_scan(self):
        logger.debug(f"Starting music file scan in folders: {self.music_folders}")

        changed_items: Dict[str, Set[str]] = {
            "artists": set(),
            "albums": set(),
            "tracks": set(),
        }

        # An unavailable root must be skipped, not scanned as an empty tree.
        root_status = await self._probe_music_roots()
        available_folders = [
            folder
            for folder in self.music_folders
            if root_status[folder].available
        ]
        for folder in available_folders:
            if folder in self._source_retries:
                # This full scan already fulfils the recovery scan. Preserve
                # forced writes for the retry scheduler, including edits
                # whose size and timestamp were restored by the writer.
                for kind, path in self._source_retries.recovered(folder):
                    if kind == ChangeKind.FILE_WRITTEN:
                        self._deferred_files[path] = time.monotonic()
        for folder in self.music_folders:
            if folder not in available_folders:
                logger.warning(
                    f"Music folder is not available, skipping scan: "
                    f"{folder} ({root_status[folder].reason})"
                )

        # Listed once and kept, not counted and listed again: every listing
        # is a round trip on a share, and the count is what the per-file loop
        # below reports progress against.
        listings: Dict[str, List[DirEntry]] = {}
        if _startup_walk is not None:
            _startup_walk.walk_begins(available_folders)
        files_by_folder = await self._audio_files_by_folder(
            available_folders, listings
        )
        self._scan_total = sum(len(files) for files in files_by_folder.values())
        await self._publish_scan_progress(force=True)

        # Record the identity only where music was found, so a bare
        # mountpoint never overwrites the mark the purge guard trusts.
        for folder in available_folders:
            status = root_status[folder]
            if files_by_folder.get(folder) and status.identity:
                await self.db_manager.set_root_signature(
                    folder, status.identity, status.folder_id
                )

        # Probing and listing wait on storage; reading and organizing take the cores.
        with self._working():
            await self._read_and_organize(
                available_folders, files_by_folder, listings, changed_items
            )

        await self._record_artist_pictures(listings)

        if any(changed_items.values()):
            logger.info(
                f"Scan completed with changes: Artists={len(changed_items['artists'])}, "
                f"Albums={len(changed_items['albums'])}, Tracks={len(changed_items['tracks'])}"
            )
        else:
            logger.debug("Scan completed with no changes")

        await trigger_enricher_update("enrich")

    async def _read_and_organize(
        self,
        available_folders: List[str],
        files_by_folder: Dict[str, List[DirEntry]],
        listings: Dict[str, List[DirEntry]],
        changed_items: Dict[str, Set[str]],
    ) -> None:
        forgotten = await self.db_manager.forget_failures_of_older_readers(
            READERS_VERSION
        )
        if forgotten:
            logger.info(
                "The readers have learned new formats; retrying %d file(s) "
                "they refused before",
                forgotten,
            )
        reread = await self._reread_covers_of_older_readers(available_folders)
        if reread:
            logger.info("Re-read the embedded cover of %d file(s)", reread)

        self._vanished.clear()
        for folder in available_folders:
            logger.debug(f"Scanning folder: {folder}")
            await self._index_files(files_by_folder[folder], changed_items, listings)
        if _startup_walk is not None:
            _startup_walk.indexed(available_folders)

        # Delete stale entries after scanning but before enrichment
        cleanup_results = await self.cleanup_stale_tracks(
            {
                entry.path
                for entries in files_by_folder.values()
                for entry in entries
            }
            - self._vanished
        )

        # If we removed any tracks, ensure we don't trigger enrichment for them
        if cleanup_results["tracks"] > 0:
            logger.info(
                "Removed stale tracks from database, proceeding with enrichment for valid tracks only"
            )

        await self._begin_organizing(available_folders)
        await self._fill_from_paths(available_folders)
        await self._backfill_tag_ids()
        reparsed = await self._reparse_paths_on_model_change(
            available_folders, changed_items
        )
        if reparsed:
            logger.info(
                "Filename model changed; re-derived what the path says for "
                "%d track(s) nothing else had named",
                reparsed,
            )
        await self._hash_new_covers(available_folders)
        await self._group_albums()
        await self._organized(1)

        await self._decide_covers(available_folders, listings=listings)
        await self._sweep_artwork()
        await self._organized(1)

    async def _group_albums(self) -> None:
        # Group tracks into albums. Folder-first clustering (when enabled)
        # supersedes the V/A-only coalesce pass — it does V/A folding plus
        # tag-variance merging, untagged-rip titling and multi-album splits.
        # Both run after stale-track cleanup and before the enricher nudge.
        if getattr(self.config, "folder_first_clustering", False):
            res = await self.recluster()
            if res.get("reassigned"):
                logger.info(
                    "Clustering: %d album(s), %d track(s) re-pointed, "
                    "%d alias(es), %d orphan album(s) deleted",
                    res["clusters"], res["reassigned"],
                    res["aliases"], res["orphans"],
                )
        else:
            va_results = await self.orphan_va_folder_tracks()
            if va_results["folders"]:
                logger.info(
                    f"V/A coalesce: {va_results['folders']} folder(s), "
                    f"{va_results['tracks']} track(s) re-pointed, "
                    f"{va_results['orphans']} orphan album(s) deleted"
                )

    async def handle_incremental_changes(self, changes: Set[Tuple[str, str]]):
        """Process filesystem changes detected by a storage watcher, the
        batch sharing one database connection."""
        with self._working():
            async with shared_connection(self.config.db_path):
                self._batch_fills_paths = True
                try:
                    await self._apply_changes(changes)
                finally:
                    self._batch_fills_paths = False

    async def _apply_changes(self, changes: Set[Tuple[str, str]]):
        changed_items: Dict[str, Set[str]] = {
            "artists": set(),
            "albums": set(),
            "tracks": set(),
        }

        processed_dirs = set()
        processed_files = set()
        art_dirs: Set[str] = set()
        picture_dirs: Set[str] = set()
        gone_dirs: Set[str] = set()
        accepted_changes = set()

        # A batch can contain both a rename and a write for the same file.
        # Apply writes first so the weaker rename cannot suppress a retag.
        for change_type, file_path in sorted(
            changes, key=lambda change: (change[0] != ChangeKind.FILE_WRITTEN, len(change[1]))
        ):
            root = self._source_root(file_path)
            if root is not None and self._source_retries.defer(
                root, (change_type, file_path)
            ):
                continue
            if change_type in (ChangeKind.FILE_WRITTEN, ChangeKind.FILE_MOVED_IN):
                # One timer owns an unsettled file. Chunk notifications must
                # neither restart its wait nor cause an early read/cleanup.
                if file_path in self._deferred_files:
                    continue
            accepted_changes.add((change_type, file_path))
            logger.debug(f"Change detected: {change_type} - {file_path}")
            if change_type in (ChangeKind.DIR_REMOVED, ChangeKind.PATH_REMOVED):
                gone_dirs.add(file_path)
            elif change_type == ChangeKind.DIR_ADDED:
                picture_dirs.add(file_path)
            elif is_artist_picture_name(os.path.basename(file_path)):
                picture_dirs.add(os.path.dirname(file_path))
            if change_type in (
                ChangeKind.DIR_ADDED, ChangeKind.DIR_REMOVED, ChangeKind.PATH_REMOVED
            ):
                art_dirs.update((file_path, os.path.dirname(file_path)))
            elif is_cover_image_name(os.path.basename(file_path)):
                art_dirs.add(os.path.dirname(file_path))
                continue

            if file_path.lower().endswith(".cue") and change_type not in (
                ChangeKind.DIR_ADDED, ChangeKind.DIR_REMOVED
            ):
                directory = os.path.dirname(file_path)
                if self.storage.within_roots(directory, self.music_folders):
                    storage = self.storage.for_path(directory)
                    try:
                        entries = await asyncio.to_thread(storage.listdir, directory)
                    except FileNotFoundError:
                        continue  # The containing folder was removed in the same batch.
                    except OSError:
                        status = await self._root_status_of(directory)
                        if status is not None and not status.available:
                            self._suspend_source(status)
                        logger.warning("Could not list %s after a cue change", directory)
                        continue
                    await self._index_files(
                        [e for e in entries if not e.is_dir and self._is_supported_audio_file(e.name)],
                        changed_items, {directory: entries},
                    )
                continue

            if change_type == "dir_added":
                if any(is_within(file_path, directory) for directory in processed_dirs):
                    continue
                logger.info(f"New directory detected: {file_path}")
                try:
                    await self.scan_folder(file_path, changed_items)
                    processed_dirs.add(file_path)
                    continue
                except Exception as e:
                    logger.exception(
                        f"Error scanning new directory {file_path}: {str(e)}"
                    )
                    continue

            if change_type in (ChangeKind.PATH_REMOVED, ChangeKind.DIR_REMOVED):
                # No per-path work: the cleanup_stale_tracks() pass at the
                # end of this batch drops database rows for files that are
                # no longer there.
                logger.info(f"Path removed, cleanup scheduled: {file_path}")
                continue

            if file_path in processed_files:
                continue

            parent_processed = False
            for processed_dir in processed_dirs:
                if file_path.startswith(processed_dir + os.sep):
                    logger.debug(
                        f"Skipping file in already processed directory: {file_path}"
                    )
                    parent_processed = True
                    break
            if parent_processed and change_type != ChangeKind.FILE_WRITTEN:
                continue

            if not self._is_supported_audio_file(file_path):
                continue

            if change_type in ("file_closed", "file_moved"):
                # SMB writes can arrive before close; process_file checks
                # stability and defers files that are still being uploaded.
                try:
                    logger.debug(f"Processing changed file: {file_path}")
                    # A notification is evidence of a write even if a tagger
                    # preserved the size and second-resolution timestamp.
                    result_changes = await self.process_file(
                        file_path, force=change_type == ChangeKind.FILE_WRITTEN
                    )
                    processed_files.add(file_path)
                    if result_changes:
                        _collect_changes(changed_items, result_changes)
                except OSError as e:
                    status = await self._root_status_of(file_path)
                    if status is not None and not status.available:
                        self._suspend_source(status)
                        self._source_retries.defer(status.root, (change_type, file_path))
                        continue
                    logger.warning(
                        "Could not read changed file %s (%s); retrying after it settles",
                        file_path,
                        e,
                    )
                    self._deferred_files[file_path] = (
                        time.monotonic() + max(5.0, self.config.quiescence_seconds)
                    )
                except Exception as e:
                    logger.exception(
                        f"Error processing changed file {file_path}: {str(e)}"
                    )

        # A failed source is reconciled after recovery. In particular, do
        # not let cleanup or cover lookup immediately probe it again.
        active_changes = {
            change for change in accepted_changes
            if self._source_root(change[1]) not in self._source_retries
        }
        only_images = all(
            kind not in (ChangeKind.DIR_ADDED, ChangeKind.DIR_REMOVED)
            and is_cover_image_name(os.path.basename(path))
            for kind, path in active_changes
        )
        removed = {} if only_images else await self.cleanup_stale_tracks(
            affected_paths={path for _, path in active_changes}
        )

        if any(changed_items.values()) or any(removed.values()):
            reachable = [
                root for root in self.music_folders
                if root not in self._source_retries
            ]
            await self._fill_from_paths(reachable)
            await self._hash_new_covers(reachable)
            await self._group_albums()
        covers_changed = 0
        if any(changed_items.values()) or any(removed.values()) or art_dirs:
            roots = {
                self._source_root(path)
                for _, path in active_changes
            }
            covers_changed = await self._decide_covers(
                [
                    root for root in self.music_folders
                    if root in roots and root not in self._source_retries
                ],
                dirty_dirs=art_dirs,
            )

        pictures_changed = await self._refresh_artist_pictures(
            {
                d for d in picture_dirs
                if self._source_root(d) not in self._source_retries
            },
            gone_dirs,
        )

        if any(changed_items.values()):
            logger.info(
                f"File changes detected: Artists={len(changed_items['artists'])}, "
                f"Albums={len(changed_items['albums'])}, Tracks={len(changed_items['tracks'])}"
            )
        if any(changed_items.values()) or covers_changed or pictures_changed:
            await trigger_enricher_update("enrich")

    async def _record_artist_pictures(
        self, listings: Mapping[str, Sequence[DirEntry]]
    ) -> int:
        """Record the artist pictures a full walk found, and reopen the
        artists of every folder whose picture appeared, changed or went;
        returns how many were reopened."""
        found = {}
        listed = set(listings)
        for folder, entries in listings.items():
            entry = artist_picture_in(entries)
            if entry is None:
                continue
            picture = await self._measured_picture(entry)
            if picture is None:
                listed.discard(folder)
            else:
                found[folder] = picture
        changed = await self.db_manager.sync_artist_pictures(found, listed)
        return await self._reopen_artists_of(changed)

    async def _refresh_artist_pictures(
        self, folders: AbstractSet[str], gone: AbstractSet[str]
    ) -> int:
        """:meth:`_record_artist_pictures` for the folders a change named."""
        changed = set()
        for folder in sorted(gone):
            changed |= await self.db_manager.forget_artist_pictures_under(folder)
        found, listed = {}, set()
        for folder in sorted(folders - gone):
            if not self.storage.within_roots(folder, self.music_folders):
                continue
            try:
                entries = await asyncio.to_thread(
                    self.storage.for_path(folder).listdir, folder
                )
            except FileNotFoundError:
                changed |= await self.db_manager.forget_artist_pictures_under(folder)
                continue
            except OSError as e:
                logger.debug("Could not list %s for an artist picture: %s", folder, e)
                continue
            entry = artist_picture_in(entries)
            picture = None if entry is None else await self._measured_picture(entry)
            if entry is not None and picture is None:
                continue
            listed.add(folder)
            if picture is not None:
                found[folder] = picture
        changed |= await self.db_manager.sync_artist_pictures(found, listed)
        return await self._reopen_artists_of(changed)

    async def _measured_picture(
        self, entry: DirEntry
    ) -> Optional[Tuple[str, Optional[int], Optional[int]]]:
        """``(path, size, mtime_ns)`` of a listed picture, measuring it when
        the listing did not say; None when it cannot be measured."""
        if entry.size is not None and entry.mtime_ns is not None:
            return entry.path, entry.size, entry.mtime_ns
        try:
            stat = await asyncio.to_thread(
                self.storage.for_path(entry.path).stat, entry.path
            )
        except OSError:
            return None
        return entry.path, stat.size, stat.mtime_ns

    async def _reopen_artists_of(self, folders: AbstractSet[str]) -> int:
        if not folders:
            return 0
        reopened = await self.db_manager.reopen_artists_under(folders)
        if reopened:
            logger.info(
                "Artist picture changed in %d folder(s); reading %d artist(s) "
                "again",
                len(folders), reopened,
            )
        return reopened

    def _suspend_source(self, status: RootStatus) -> None:
        """Stand down the source, keeping short upload retries off its files."""
        first_failure = status.root not in self._source_retries
        delay = self._source_retries.unavailable(status.root)
        for path in list(self._deferred_files):
            if self._source_root(path) == status.root:
                self._source_retries.defer(status.root, (ChangeKind.FILE_WRITTEN, path))
                self._deferred_files.pop(path)
        log = logger.warning if first_failure else logger.debug
        log(
            "Music source %s is unavailable (%s); pausing file retries, "
            "checking again in %.0f seconds. A full source rescan is owed on recovery",
            status.root, status.reason, delay,
        )

    def deferred_retry_in(self) -> float:
        """Seconds until an upload retry or an unavailable source probe is due."""
        delays = []
        if self._deferred_files:
            delays.append(max(0.0, min(self._deferred_files.values()) - time.monotonic()))
        source_delay = self._source_retries.next_retry_in()
        if source_delay is not None:
            delays.append(source_delay)
        return min(delays) if delays else 30.0

    async def retry_deferred_files(self) -> None:
        roots = self._source_retries.due()
        statuses = await asyncio.gather(
            *(self.storage.for_path(root).probe_root(root) for root in roots)
        )
        recovered = set()
        for status in statuses:
            if not status.available:
                self._suspend_source(status)
                continue
            recovered.update(self._source_retries.recovered(status.root))
            logger.info("Music source %s is available again; scheduling full source rescan", status.root)
        due = {
            ("file_closed", path)
            for path, deadline in self._deferred_files.items()
            if deadline <= time.monotonic()
        }
        if due or recovered:
            for _, path in due:
                self._deferred_files.pop(path, None)
            await self.handle_incremental_changes(due | recovered)

    async def _iter_audio_files(
        self, folder: str, listings: Optional[Dict[str, List[DirEntry]]] = None
    ) -> AsyncIterator[DirEntry]:
        """Supported audio files under ``folder``, depth first, as their
        directory listings reported them. ``listings`` keeps each listing
        for the cover pass, which would otherwise list album folders again.

        One directory listing at a time and each off the event loop, because
        a listing is a round trip on a share and never returns at all on a
        hung mount. Symbolic links to directories are not descended, which
        is what ``os.walk`` does by default and what keeps a link loop from
        walking forever. Housekeeping folders — a NAS's recycle bin and
        snapshots, trash, thumbnail caches — are not walked at all.
        """
        if self._in_housekeeping(folder, is_dir=True):
            return
        storage = self.storage.for_path(folder)
        pending = [folder]
        while pending:
            directory = pending.pop()
            try:
                entries = await asyncio.to_thread(storage.listdir, directory)
            except OSError as e:
                status = await self._root_status_of(directory)
                if status is not None and not status.available:
                    self._suspend_source(status)
                    return
                logger.warning(f"Could not list {directory}: {e}")
                continue
            if listings is not None:
                listings[directory] = list(entries)
            for entry in entries:
                if entry.is_dir:
                    if not is_housekeeping_dir(entry.name):
                        pending.append(entry.path)
                elif self._is_supported_audio_file(entry.name):
                    yield entry

    async def scan_folder(self, folder: str, changed_items: Dict[str, Set[str]]):
        """Recursively scan a folder for music files"""
        await self._index_files(
            [entry async for entry in self._iter_audio_files(folder)], changed_items
        )

    async def _index_files(
        self, files: List[DirEntry], changed_items: Dict[str, Set[str]],
        listings: Optional[Dict[str, List[DirEntry]]] = None,
    ):
        """Index files a walk has already listed, reporting progress as they
        go.

        The files are read one after another, and what they read is written
        a batch at a time, each batch one transaction (see
        :class:`WritePacer`).

        A file that cannot be read is tried again on the next scan, and said
        once per call rather than once per file: a folder the service cannot
        read would otherwise fill the log every scan. If its folder has
        stopped answering altogether, so have the files after it: they wait
        for the next scan too, rather than each paying for a connection that
        will not come.
        """
        self._cue_sheets = CueSheets(self.music_folders)
        if listings:
            for directory in {os.path.dirname(entry.path) for entry in files}:
                if directory in listings:
                    self._cue_sheets.listed(directory, listings[directory])
        try:
            await self._index_listed(files, changed_items)
        finally:
            self._cue_sheets = None

    async def _index_listed(
        self, files: List[DirEntry], changed_items: Dict[str, Set[str]]
    ) -> None:
        indexed = (
            await self.db_manager.get_indexed_keys()
            if len(files) > _FILES_WORTH_LOADING_KEYS
            else None
        )
        with self._reading_ahead(files, indexed) as ahead:
            await self._index_each(files, changed_items, indexed, ahead)

    @contextlib.contextmanager
    def _reading_ahead(
        self, files: List[DirEntry], indexed: Optional[IndexedKeys]
    ) -> Iterator[Optional[ReadAhead]]:
        """Workers reading the new local files of a large batch while the
        scan goes through them, on a machine with cores to spare. Only files
        inside the music folders, outside housekeeping and not waited for
        are handed to them; a share's files never are, since its connection
        cannot be forked."""
        # The scan's own loop keeps one of the library's cores busy.
        workers = min(background_workers() - 1, _READ_AHEAD_WORKERS)
        if indexed is None or workers < 2:
            yield None
            return
        unseen = [
            entry.path
            for entry in files
            if entry.path not in indexed.track_paths
            and entry.path not in indexed.failed_paths
        ]
        if len(unseen) <= _FILES_WORTH_LOADING_KEYS:
            yield None
            return
        paths = (
            path
            for path in unseen
            if path not in self._deferred_files
            and not self.storage.for_path(path).is_network
            and not self._in_housekeeping(path)
            and self.storage.within_roots(path, self.music_folders)
        )
        global _reading_ahead_for
        _reading_ahead_for = (self, indexed.identities)
        try:
            ahead = ReadAhead(paths, workers)
            try:
                yield ahead
            finally:
                ahead.close()
        finally:
            _reading_ahead_for = None

    async def _index_each(
        self,
        files: List[DirEntry],
        changed_items: Dict[str, Set[str]],
        indexed: Optional[IndexedKeys],
        ahead: Optional[ReadAhead],
    ) -> None:
        unreadable: List[Tuple[str, OSError]] = []
        pacer = WritePacer()
        read: List[Tuple[str, Callable[..., Awaitable[Dict]]]] = []
        for position, listed in enumerate(files):
            file_path = listed.path
            try:
                write = await self._read_file(
                    file_path, listed=listed, indexed=indexed, ahead=ahead
                )
                if write is not None:
                    read.append((file_path, write))
                    pacer.queued()
            except OSError as e:
                status = await self._root_status_of(file_path)
                if status is not None and not status.available:
                    self._suspend_source(status)
                    logger.warning(
                        "%s stopped answering during the scan (%s); %d "
                        "file(s) wait for the next scan",
                        status.root,
                        status.reason,
                        len(files) - position,
                    )
                    break
                logger.debug("Could not read %s: %s", file_path, e)
                unreadable.append((file_path, e))
            except Exception as e:
                logger.exception(f"Error processing file {file_path}: {str(e)}")
            if pacer.waiting_too_long():
                await self._write_read_files(read, changed_items, pacer)
                read = []
            if self._scan_active:
                self._scan_processed += 1
                await self._publish_scan_progress()
        if read:
            await self._write_read_files(read, changed_items, pacer)
        if unreadable:
            first, error = unreadable[0]
            logger.warning(
                "Could not read %d file(s), which are tried again on the next "
                "scan; the first is %s (%s)",
                len(unreadable),
                first,
                error,
            )

    async def _write_read_files(
        self,
        read: List[Tuple[str, Callable[..., Awaitable[Dict]]]],
        changed_items: Dict[str, Set[str]],
        pacer: WritePacer,
    ) -> None:
        """Write the rows of files read, as one transaction. When that fails,
        each file's are written on its own, so one file cannot lose the
        rows of the others."""
        started = time.monotonic()

        async def write_all() -> List[Optional[Dict]]:
            together = _WrittenTogether()
            outcomes = [await write(together) for _, write in read]
            await self._wrote_together(together)
            return outcomes

        try:
            async with shared_connection(self.config.db_path):
                outcomes = await in_one_transaction(self.config.db_path, write_all)
        except Exception as e:
            logger.debug(
                "Writing %d file(s) together failed (%s); writing each alone",
                len(read),
                e,
            )
            outcomes = [await self._write_read_file(path, write) for path, write in read]
        pacer.written(time.monotonic() - started)
        for changes in outcomes:
            if changes:
                self._scan_changed += 1
                _collect_changes(changed_items, changes)

    async def _wrote_together(self, together: _WrittenTogether) -> None:
        """Finish what the files written together left until all were."""
        for album_id in together.stale_albums:
            await self.db_manager.update_album_stats(album_id)

    async def _write_read_file(
        self, file_path: str, write: Callable[..., Awaitable[Dict]]
    ) -> Optional[Dict]:
        """One file's rows on their own; None when they could not be written."""
        try:
            async with shared_connection(self.config.db_path):
                return await in_one_transaction(self.config.db_path, write)
        except Exception as e:
            logger.exception(f"Error processing file {file_path}: {str(e)}")
            return None

    def _source_root(self, path: str) -> Optional[str]:
        """Use the innermost source, matching credential and cleanup routing."""
        return self.storage.root_of(
            path, sorted(self.music_folders, key=len, reverse=True)
        )

    async def _root_status_of(self, path: str) -> Optional[RootStatus]:
        """Whether the configured folder holding ``path`` answers right now,
        or None for a path outside every one."""
        root = self._source_root(path)
        if root is None:
            return None
        return await self.storage.for_path(root).probe_root(root)

    def _in_housekeeping(self, path: str, is_dir: bool = False) -> bool:
        """Whether ``path`` lies in a folder a NAS, desktop or filesystem keeps
        for itself (see :mod:`.housekeeping`)."""
        root = self.storage.root_of(path, self.music_folders)
        return root is not None and in_housekeeping(path, root, is_dir)

    async def _audio_files_by_folder(
        self,
        folders: List[str],
        listings: Optional[Dict[str, List[DirEntry]]] = None,
    ) -> Dict[str, List[DirEntry]]:
        """The supported audio files under each folder, as listed.

        Directory listings only — no per-file measurement — so the cost is
        one round trip per directory and nothing per file. Walks only the
        folders given: touching an unavailable root here would re-trigger a
        failed automount or hang on a dead mount.
        """
        found: Dict[str, List[DirEntry]] = {}
        for folder in folders:
            found[folder] = [
                entry async for entry in self._iter_audio_files(folder, listings)
            ]
        return found

    async def _begin_organizing(self, available_folders: List[str]) -> None:
        """Count what a full scan has left once every file is read: each
        track under ``available_folders`` its path fills in, the ones an
        older filename model filled too if the model has changed, each
        picture to decode, the grouping and the covers."""
        model = _filename_model_identity()
        changed = await self.db_manager.get_filename_model_identity() != model

        def reachable(path: str) -> bool:
            return self.storage.root_of(path, available_folders) is not None

        paths = sum(
            1
            for row in await self.db_manager.get_tracks_awaiting_path_fill(
                model if changed else None
            )
            if reachable(row["file_path"])
        )
        pictures = {
            digest
            for digest, path, known in await self.db_manager.get_unhashed_covers()
            if known is None and reachable(path)
        }
        self._organizing = [paths + len(pictures) + 2, 0]
        await self._publish_scan_progress(force=True)

    async def _organized(self, units: int) -> None:
        """Count ``units`` of that as done, in a full scan only."""
        if self._organizing[0]:
            self._organizing[1] = min(
                self._organizing[1] + units, self._organizing[0]
            )
            await self._publish_scan_progress()

    async def _publish_scan_progress(self, force: bool = False):
        """Write scan progress to the database, throttled to one write per
        couple of seconds unless forced (scan start/end)."""
        now = time.monotonic()
        if not force and now - self._scan_progress_written_at < 2.0:
            return
        self._scan_progress_written_at = now
        try:
            await self.db_manager.set_scan_progress(
                self._scan_total,
                self._scan_processed,
                self._scan_active,
                changed=self._scan_changed,
                last_scan_at=self._last_scan_at,
                organizing=tuple(self._organizing),
            )
        except Exception as e:
            logger.debug(f"Failed to publish scan progress: {e}")

    def _is_supported_audio_file(self, filename: str) -> bool:
        """Check if the file is a supported audio format."""
        return filename.lower().endswith(".bin") or is_supported_audio_file(filename)

    async def _path_gone(self, path: str) -> bool:
        """Whether one path is certainly gone, asked off the event loop."""
        storage = self.storage.for_path(path)
        return await asyncio.to_thread(storage.is_gone, path)

    async def _file_id_for(self, path: str) -> str:
        """The id of the file recorded at ``path``; for one not recorded yet,
        the first of the path's ids that no file still in place has."""
        recorded = await self.db_manager.file_id_at_path(path)
        if recorded:
            return recorded
        for nth in itertools.count():
            file_id = generate_track_id(path, nth)
            holder = await self.db_manager.path_of_file(file_id)
            if holder is None or await self._path_gone(holder):
                return file_id

    async def _missing_elsewhere(self, paths: List[str]) -> int:
        """About how many of ``paths``, a source's tracks an incremental
        cleanup was not asked about, are gone as well: as large a share of
        them as of a few spread across them (:func:`_spread`).

        An outage a server reports folder by folder is otherwise purged one
        batch at a time, each too small to hold back. Estimated rather than
        counted, since a count costs a check a track, which a source of tens
        of thousands would pay on every notification.
        """
        sample = _spread(paths)
        if not sample:
            return 0
        return len(paths) * len(await self._missing_paths(sample)) // len(sample)

    async def _too_much_missing(
        self, root: str, gone: int, expected: int, elsewhere: List[str]
    ) -> bool:
        """Whether a source whose cleanup found ``gone`` of the ``expected``
        tracks it should hold missing, and did not ask about ``elsewhere``,
        reports most of its music missing at once (:func:`_too_much_to_lose`).

        Tracks held back before are in neither count: they weighed once, and
        would otherwise hold every later removal back with them.
        """
        if not gone:
            return False
        lost = gone
        if not _too_much_to_lose(lost, expected) and _too_much_to_lose(
            lost + len(elsewhere), expected
        ):
            lost += await self._missing_elsewhere(elsewhere)
        if not _too_much_to_lose(lost, expected):
            return False
        logger.warning(
            f"Music folder {root} reports about {lost} of its {expected} "
            f"track(s) missing at once; keeping the {gone} found missing, as "
            "storage trouble is likelier than a deleted library. If they were "
            "removed on purpose, switch on Rebuild library"
        )
        return True

    async def _any_there(self, paths: List[str]) -> bool:
        """Whether storage answers that one of ``paths`` is there. One it
        cannot answer for is not."""
        def found() -> bool:
            return any(self.storage.for_path(path).is_file(path) for path in paths)

        return await asyncio.to_thread(found)

    async def _missing_paths(
        self, paths: Iterable[str], listed: AbstractSet[str] = frozenset()
    ) -> Set[str]:
        """Which of ``paths`` are certainly gone. One the storage cannot
        answer for right now is not among them, and nor is one in ``listed``,
        which this scan's walk found without asking about each file.

        Grouped into one call per storage rather than one per path: the
        cleanup sweep asks about every row in the library, and a thread hop
        each would cost more than the checks themselves.
        """
        grouped: Dict[FileStorage, List[str]] = {}
        for path in paths:
            if path not in listed:
                grouped.setdefault(self.storage.for_path(path), []).append(path)

        def absent(storage: FileStorage, batch: List[str]) -> Set[str]:
            return {path for path in batch if storage.is_gone(path)}

        missing: Set[str] = set()
        for storage, batch in grouped.items():
            missing |= await asyncio.to_thread(absent, storage, batch)
        return missing

    async def _cue_signature(self, storage, path):
        """None for a refused sheet too: :meth:`_read_file` decides what that means."""
        sheets = self._cue_sheets or CueSheets(self.music_folders)
        if sheets.has_no_candidates(path):
            return None
        try:
            return await asyncio.to_thread(sheets.signature, storage, path)
        except CueSheetRefused:
            return None

    async def process_file(
        self,
        file_path: str,
        force: bool = False,
        listed: Optional[DirEntry] = None,
    ) -> Optional[FileChanges]:
        """Process a music file and update the database. Returns changed items IDs.

        Everything the file's rows need is read first (:meth:`_read_file`).
        The rows are then written in one transaction, which holds the write
        lock for the writes alone and leaves all of them or none after a
        crash.
        """
        write = await self._read_file(file_path, force=force, listed=listed)
        if write is None:
            return None
        async with shared_connection(self.config.db_path):
            changes = await in_one_transaction(self.config.db_path, write)
        logger.debug(f"Processed file: {file_path}")
        return changes

    async def _read_file(
        self,
        file_path: str,
        force: bool = False,
        listed: Optional[DirEntry] = None,
        indexed: Optional[IndexedKeys] = None,
        ahead: Optional[ReadAhead] = None,
    ) -> Optional[Callable[..., Awaitable[FileChanges]]]:
        """Read everything a music file's rows need, and give back what
        writes them, inside a transaction the caller begins; None when there
        is nothing to write. Its picture is named, not decoded.

        @param listed What a directory listing reported about the file. When
            it already shows the size and mtime the library holds, the file
            is not measured again: on a share, a scan of an unchanged
            library then costs a round trip per folder rather than per file.
        @param indexed What the library held when the scan began; a file it
            has no rows for is then not looked up.
        @param ahead Files workers are reading ahead of the scan.
        """
        # Access boundary: never index a file whose canonical path escapes the
        # configured music folders — e.g. a symlink sitting under a watched
        # folder that resolves elsewhere. Enforced here, using the same
        # symlink-resolving check as cleanup_stale_tracks, so the scan and the
        # cleanup agree on what is in scope; otherwise such a file would be
        # indexed on every scan and purged again, churning the database.
        if not self.storage.within_roots(file_path, self.music_folders):
            logger.debug(f"Skipping file outside configured folders: {file_path}")
            return None
        if self._in_housekeeping(file_path):
            logger.debug(f"Skipping file in a housekeeping folder: {file_path}")
            return None

        # A directory scan can encounter the same pending upload as a file
        # event. Only the retry scheduler claims and removes that deadline.
        if file_path in self._deferred_files:
            return None
        storage = self.storage.for_path(file_path)
        known_path = indexed is None or file_path in indexed.track_paths
        existing_track = (
            await self.db_manager.get_track_by_path(file_path) if known_path else None
        )
        signature_checked = False
        cue_signature = None
        if not force and existing_track and listed and listed.size is not None and listed.mtime is not None:
            cue_signature = await self._cue_signature(storage, file_path)
            signature_checked = True
            if _indexed_as(existing_track, listed.size, listed.mtime, cue_signature):
                return None

        quiescence_seconds = self.config.quiescence_seconds
        # One trip off the loop measures and reads a file the library cannot have yet.
        unseen = (
            indexed is not None
            and not known_path
            and file_path not in indexed.failed_paths
        )
        # A file that is gone is nothing to index. Any other failure to
        # measure it is the storage's, and the caller decides what that means.
        measured = await ahead.take(file_path) if ahead else None
        if measured is None:
            measured = await asyncio.to_thread(
                _measure_and_read,
                self,
                file_path,
                unseen,
                indexed.identities if indexed else frozenset(),
            )
        stat, read_already = measured
        if stat is None:
            logger.debug(f"File disappeared before processing: {file_path}")
            self._vanished.add(file_path)
            return None

        # Quiescence guard: skip files that may still be in mid-upload.
        # POSIX has no "upload complete" signal, so we infer it from mtime/size
        # stability over a short window. If the file is still changing, defer —
        # retry it ourselves: copying tools can restore the original timestamp
        # after CLOSE_WRITE, without sending another content event.
        # A negative age means the mtime came from a clock ahead of ours, as an
        # unsynchronised NAS reports; waiting out the skew would stall the scan
        # for hours per file, and the heuristic cannot say anything either way.
        # Exact mtime: whole seconds would make a file up to a second older.
        if not _settled(stat, quiescence_seconds):
            age = time.time() - stat.mtime_ns / 1_000_000_000
            await asyncio.sleep(quiescence_seconds - age)
            try:
                stat_after = await asyncio.to_thread(storage.stat, file_path)
            except FileNotFoundError:
                logger.debug(
                    f"File disappeared during quiescence wait: {file_path}"
                )
                self._vanished.add(file_path)
                return None
            if (
                stat_after.size != stat.size
                or stat_after.mtime_ns != stat.mtime_ns
            ):
                logger.debug(
                    f"File still being written, deferring: {file_path} "
                    f"(size {stat.size}->{stat_after.size}, "
                    f"mtime {stat.mtime}->{stat_after.mtime})"
                )
                self._deferred_files[file_path] = (
                    time.monotonic() + max(1.0, quiescence_seconds)
                )
                return None
            stat = stat_after

        file_size = stat.size
        modified_time = stat.mtime
        identity = stat.identity
        device_id = identity.device if identity else None
        inode = identity.inode if identity else None
        # Nanosecond mtime for the failure-cache key. With second resolution a
        # broken file that gets fixed within the same integer second and keeps
        # the same size would collide on the key and never be retried. The
        # tracks table stays on second-resolution modified_time.
        mtime_ns = stat.mtime_ns

        # Storage that will not identify a file cannot have a move detected
        # on it; such a rename reads as a new file plus a stale row.
        if (
            existing_track is None
            and identity is not None
            and (indexed is None or (device_id, inode) in indexed.identities)
        ):
            # Move/rename detection: an unknown path whose (device, inode)
            # matches a known file — with the same size and the old path gone —
            # is that file after a rename, not a new one. Re-point the paths
            # and keep the identity (id, first_indexed, evidence, enrichment).
            # A copy (old path still present) or a cross-device move (new
            # inode) legitimately mints a new identity. Works for both inotify
            # moves and rescans, because stale-row cleanup runs after this.
            known = await self.db_manager.get_library_file_by_inode(
                device_id, inode, file_path
            )
            if (
                known
                and known["current_path"] != file_path
                and known["size_bytes"] == file_size
                and await self._path_gone(known["current_path"])
            ):
                logger.info(
                    f"File moved: {known['current_path']} -> {file_path}"
                )
                await self.db_manager.move_track(known["file_id"], file_path)
                known_path = True
                existing_track = await self.db_manager.get_track_by_path(
                    file_path
                )
        if existing_track and not force and not signature_checked:
            cue_signature = await self._cue_signature(storage, file_path)
        if not force and _indexed_as(existing_track, file_size, modified_time, cue_signature):
            # Unchanged content (incl. a pure rename — the paths were just
            # re-pointed above; regrouping for a folder move happens in the
            # clustering pass at the end of this scan).
            logger.debug(f"File unchanged, skipping: {file_path}")
            return None

        # Negative cache: if this exact file (same size + mtime) already
        # failed extraction, don't re-read it on every scan. A file that is
        # still being uploaded changes size/mtime between scans, so it keeps
        # a different key here and is retried until it stabilizes — only a
        # genuinely broken, unchanging file stays parked.
        failure = (
            await self.db_manager.get_failure(file_path)
            if indexed is None or file_path in indexed.failed_paths
            else None
        )
        if (
            failure
            and failure["modified_time"] == mtime_ns
            and failure["file_size"] == file_size
        ):
            logger.debug(
                f"Skipping previously failed file (unchanged, "
                f"{failure['attempts']} attempt(s)): {file_path}"
            )
            return None

        metadata, after_read = read_already or await asyncio.to_thread(
            _read_then_measure, self, storage, file_path
        )
        if after_read is None:
            self._vanished.add(file_path)
            return None
        if (
            after_read.size != stat.size
            or after_read.mtime_ns != stat.mtime_ns
            or after_read.identity != stat.identity
        ):
            logger.debug("File changed while reading, deferring: %s", file_path)
            self._deferred_files[file_path] = (
                time.monotonic() + max(1.0, quiescence_seconds)
            )
            return None
        refusal = metadata.pop("cue_refused", None) if metadata else None
        if refusal is not None:
            if existing_track and existing_track.get("cue_signature"):
                # What a readable sheet wrote stays until the sheet can be read again.
                raise CueSheetRefused(refusal)
            logger.warning("Cannot read the cue sheet for %s: %s", file_path, refusal)
        if file_path.lower().endswith(".bin") and metadata is not None and not metadata.get("segments"):
            if existing_track:
                async def remove_unplayable(together=None):
                    ids = await self.db_manager.track_ids_at_path(file_path)
                    for tid in ids:
                        await self.db_manager.delete_track(tid)
                    await self.db_manager.update_album_stats(existing_track["album_id"])
                    return {"tracks": ids}
                return remove_unplayable
            return None
        if not metadata:
            attempts = await self.db_manager.record_failure(
                file_path, file_size, mtime_ns, "metadata extraction failed"
            )
            logger.warning(
                f"Failed to extract metadata from {file_path} "
                f"(attempt {attempts}); will retry only if the file changes"
            )
            return None

        metadata["file_path"] = file_path
        metadata["file_size"] = file_size
        metadata["modified_time"] = modified_time
        metadata["last_updated"] = int(time.time())

        if existing_track:
            file_id = existing_track["cue_file_id"] or existing_track["id"]
        else:
            file_id = generate_track_id(file_path)
            if (
                known_path
                or file_path in indexed.trackless_paths
                or file_id in indexed.renamed_ids
            ):
                file_id = await self._file_id_for(file_path)
        old_ids = {existing_track["id"]} if existing_track else set()
        prior_segments = {}
        image_changed = False
        if existing_track and existing_track.get("cue_segment"):
            prior_segments = await self.db_manager.cue_tracks_at_path(file_path)
            old_ids = set(prior_segments)
            image_changed = (force or existing_track["file_size"] != file_size
                             or existing_track["modified_time"] != modified_time)
        writers = {}
        for segment, tags in metadata.pop("segments", []) or [(None, {})]:
            track_id = file_id
            if segment:
                track_id = segment.track_id(file_id)
            writers[track_id] = self._prepare_track(
                {**metadata, **tags}, file_path, track_id, track_id in old_ids,
                file_id, segment, prior_segments.get(track_id), image_changed,
            )

        async def write_file(together=None):
            alone = together is None
            together = together or _WrittenTogether()
            for stale_id in old_ids - writers.keys():
                await self.db_manager.delete_track(stale_id)
            if existing_track:
                together.stale_albums.add(existing_track["album_id"])
            changes = [await writer(together) for writer in writers.values()]
            await self.db_manager.upsert_library_file(
                file_id, file_path, file_size, modified_time, device_id, inode
            )
            if indexed is None or file_path in indexed.failed_paths:
                await self.db_manager.clear_failure(file_path)
            if alone:
                await self._wrote_together(together)
            if len(changes) == 1:
                return changes[0]
            return {key: {row[key] for row in changes if row[key]} for key in changes[0]}

        return write_file

    def _prepare_track(
        self, metadata: Dict, file_path: str, track_id: str, exists: bool,
        file_id: str, segment: Optional[CueSegment], prior_segment: Optional[dict], image_changed: bool,
    ):
        """Prepare one logical track outside the file's write transaction."""
        # A scan parses paths once every file is read; a lone file's is parsed here.
        gaps = _tag_gaps(metadata, file_path)
        said = (
            self._path_fields(
                parse_music_path(
                    file_path, self.storage.root_of(file_path, self.music_folders)
                ),
                file_path,
            )
            if gaps and not self._batch_fills_paths
            else None
        )
        artist = self._artist_for(metadata, None)
        album = self._album_for(metadata, file_path, artist.id)
        track_number = metadata.get("track_number")
        disc_number = metadata.get("disc_number")
        tagged_title = metadata.get("title")
        title = (
            self._repair_tag_text(tagged_title)
            if tagged_title
            else self._path_fields(None, file_path)["title"]
        )

        track_data: Dict[str, Any] = {
            "id": track_id,
            "title": title,
            "album_id": album.id,
            "artist_id": artist.id,
            "duration": metadata.get("duration", 0),
            "track_number": track_number,
            "disc_number": disc_number,
            "folder_disc_number": None,
            "file_path": file_path,
            "format": metadata.get("format", "unknown"),
            "file_size": metadata["file_size"],
            "modified_time": metadata["modified_time"],
            "cue_signature": metadata.get("cue_signature"),
            "cue_file_id": file_id if segment else None,
            "cue_segment": segment.encode() if segment else None,
            "replaygain_peak": metadata.get("replaygain_peak"),
            "replaygain_gain": metadata.get("replaygain_gain"),
            "replaygain_album_gain": metadata.get("replaygain_album_gain"),
            "replaygain_album_peak": metadata.get("replaygain_album_peak"),
            "enriched": 0,
            "last_updated": int(time.time()),
        }
        art_digest = metadata.get("album_art_digest")
        evidence = {
            "raw_tags": metadata.get("raw_tags"),
            "stream_info": metadata.get("stream_info"),
            "art_digest": art_digest,
            "art_type": metadata.get("album_art_type") if art_digest else None,
            "tag_gaps": gaps,
            "tag_ids": tag_ids_from_raw(metadata.get("raw_tags")),
            "cue_sheet": metadata.get("cue_sheet"),
            "cue_tracks": metadata.get("cue_tracks"),
        }

        # Database calls only: every other writer waits for the transaction.
        async def write_rows(together: _WrittenTogether) -> Dict[str, Optional[str]]:
            artist_created = await self._write_artist(artist, metadata, together)
            album_created = await self._write_album(album, metadata, together)
            if prior_segment:
                audio_changed = image_changed or prior_segment["cue_segment"] != track_data["cue_segment"]
                text_changed = any(prior_segment[k] != track_data[k] for k in ("title", "artist_id", "album_id"))
                if audio_changed or text_changed:
                    await self.db_manager.invalidate_cue_embeddings(track_id, audio=audio_changed, text=text_changed)
            if not exists:
                await self.db_manager.insert_track(track_data)
            else:
                # Surgical update, not INSERT OR REPLACE: track_data carries only
                # indexer-owned columns, so mbid/embeddings/mood survive. enriched
                # resets to 0, so a changed file re-enriches but reuses embeddings.
                await self.db_manager.update_track(track_id, track_data)
            await self._record_origin(
                "track", track_id, "title",
                from_tag=bool(tagged_title), path_source=FILENAME,
            )
            await self._record_origin(
                "track", track_id, "artist_id",
                from_tag=bool(metadata.get("artist")), path_source=FILENAME,
            )
            await self.db_manager.upsert_track_evidence(track_id, evidence)
            if said is not None:
                await self._write_path_fills(
                    [(_awaiting_fill(track_id, file_path, gaps), said)],
                    _filename_model_identity(),
                    filled,
                )
            together.stale_albums.add(album.id)
            created = next(iter(filled.artists), None)
            return {
                "artists": artist.id if artist_created else created,
                "albums": album.id if album_created else None,
                "tracks": track_id,
            }

        filled = _PathFill(set(), set(), False)
        return write_rows

    def _artist_for(self, metadata: Dict, from_path) -> _ParentRow:
        """The artist row this file belongs to.

        A tag names the artist; failing that, a directory in the path does;
        failing both, the file joins the ``unknown_artist`` sentinel. The
        name is repaired and cleaned first, so two spellings of one artist
        still collapse to one row.
        """
        tagged = metadata.get("artist")
        raw = self._repair_tag_text(
            tagged or (from_path.artist if from_path else None) or "Unknown Artist"
        )
        name = clean_display_name(raw) or "Unknown Artist"
        artist_id = generate_artist_id(name)

        return _ParentRow(
            artist_id,
            {
                "id": artist_id,
                "name": name,
                "enriched": 0,
                "last_updated": int(time.time()),
            },
        )

    async def _write_artist(
        self,
        artist: _ParentRow,
        metadata: Dict,
        together: Optional[_WrittenTogether] = None,
    ) -> bool:
        """Whether the artist row was created."""
        together = together or _WrittenTogether()
        created = False
        if artist.id not in together.artists:
            # Checked in the transaction, or INSERT OR REPLACE wipes a newer row.
            created = await self.db_manager.get_artist_by_id(artist.id) is None
            if created:
                await self.db_manager.insert_artist(artist.new_row)
            together.artists.add(artist.id)
        from_tag = bool(metadata.get("artist"))
        if (artist.id, from_tag) not in together.artist_origins:
            await self._record_origin(
                "artist", artist.id, "name",
                from_tag=from_tag, path_source=FOLDER_NAME,
            )
            together.artist_origins.add((artist.id, from_tag))
        return created

    def _album_for(
        self, metadata: Dict, file_path: str, artist_id: str
    ) -> _ParentRow:
        """The album row this file belongs to, as it is created should the
        library not have it yet; the transaction writing the file's rows
        looks. Its cover is the cover pass's to store, once the clustering
        pass has settled the album.

        Only a tag titles an album here. A folder name is one folder's worth
        of evidence and the clustering pass at the end of the scan is what
        weighs it, so an untagged file joins ``unknown_album`` until then. A
        year read off the path is filled in by :meth:`_fill_from_paths`,
        since nothing later supplies one for a release no source could
        identify.
        """
        raw = self._repair_tag_text(metadata.get("album", "Unknown Album"))
        title = clean_display_name(raw) or "Unknown Album"
        album_id = generate_album_id(title, album_folder_for_path(file_path))
        album_data: Dict[str, Any] = {
            "id": album_id,
            "title": title,
            "artist_id": artist_id,
            "enriched": 0,
            "last_updated": int(time.time()),
        }
        year = metadata.get("year")
        if year is not None:
            album_data["year"] = year
        if "genre" in metadata:
            album_data["genre"] = metadata["genre"]
        return _ParentRow(album_id, album_data)

    async def _write_album(
        self, album: _ParentRow, metadata: Dict, together: _WrittenTogether
    ) -> bool:
        """Whether the album row was created."""
        if album.id in together.albums:
            return False
        together.albums.add(album.id)
        # Checked in the transaction, as for the artist.
        if await self.db_manager.get_album_by_id(album.id) is not None:
            return False
        await self.db_manager.insert_album(album.new_row)
        if "year" in album.new_row:
            await self._record_origin(
                "album", album.id, "year",
                from_tag=metadata.get("year") is not None,
                path_source=FOLDER_NAME,
            )
        return True

    async def _sweep_artwork(self) -> None:
        """Delete the cover files no album or track points at any more."""
        keys = await self.db_manager.get_image_keys()
        removed = 0
        for kind, keep in keys.items():
            removed += await asyncio.to_thread(
                sweep_artwork, self.artwork_path, kind, keep
            )
        await self.db_manager.forget_track_cover_origins(keys["track"])
        if removed:
            logger.info("Removed %d cover file(s) nothing uses any more", removed)

    async def _reparse_paths_on_model_change(
        self, available_folders: List[str], changed_items: Dict[str, Set[str]]
    ) -> int:
        """Bring what the paths say up to the current filename model, and say
        how many tracks that changed.

        A scan skips a file whose size and mtime are unchanged, so new model
        weights would otherwise never reach a library that is already
        indexed. A track whose tags' gaps were recorded is filled again from
        its path alone, opening no file; one read before they were is read
        again, once. Either way only values nothing but the path supplied
        are touched: rows a tag or an external match resolved never are.
        """
        identity = _filename_model_identity()
        if await self.db_manager.get_filename_model_identity() == identity:
            return 0

        tracks = await self.db_manager.get_tracks_named_by_their_path(FILENAME)
        reread = 0
        unreached = False
        for track in tracks:
            path = track.get("file_path")
            if not path:
                continue
            if self.storage.root_of(path, available_folders) is None:
                unreached = True
                continue
            try:
                result = await self.process_file(path, force=True)
            except Exception as e:
                logger.exception(f"Error re-reading {path}: {e}")
                continue
            reread += 1
            _collect_changes(changed_items, result or {})
        refilled = await self._fill_from_paths(available_folders, stale=True)
        changed_items["tracks"] |= refilled.tracks
        changed_items["artists"] |= refilled.artists

        if reread or refilled.tracks:
            # A re-derived track may leave its old artist or album empty.
            await self.db_manager.delete_orphaned_albums_and_artists()
        # Recording it now would close the door on the tracks whose root was
        # not mounted; they are brought up to date once a scan can reach them.
        if not unreached and not refilled.unreached:
            await self.db_manager.set_filename_model_identity(identity)
        return reread + len(refilled.tracks)

    async def _backfill_tag_ids(self) -> int:
        """Keep the MusicBrainz ids the tags of tracks indexed before they
        were kept carry, once for a library, from the tags as stored; say
        how many tracks were read."""
        if await self.db_manager.get_indexer_state("tag_ids") == str(TAG_IDS_VERSION):
            return 0
        after, read = "", 0
        while page := await self.db_manager.get_evidence_tags(after, _TAGS_PER_BACKFILL):
            ids = await asyncio.to_thread(
                lambda: [
                    (track_id, tag_ids_from_raw(json.loads(raw) if raw else None))
                    for track_id, raw in page
                ]
            )
            await self.db_manager.set_tag_ids(ids)
            read += len(page)
            after = page[-1][0]
        await self.db_manager.set_indexer_state("tag_ids", str(TAG_IDS_VERSION))
        return read

    def _path_fields(self, parse: Optional[PathMetadata], file_path: str) -> Dict:
        """What a path says for each value a tag gap leaves to it, as the
        track and album rows hold it. With no parse, the values a file read
        without one gets: its file name for a title, and nothing else."""
        artist = self._artist_for({}, parse)
        return {
            "title": self._repair_tag_text(parse.title)
            if parse
            else os.path.basename(file_path),
            "artist_id": artist.id,
            "artist_name": artist.new_row["name"],
            "track_number": parse.track_number if parse else None,
            "disc_number": parse.disc_number if parse else None,
            "year": parse.year if parse else None,
            "album": parse.album if parse else None,
        }

    async def _fill_from_paths(
        self,
        available_folders: List[str],
        track_ids: Optional[Iterable[str]] = None,
        stale: bool = False,
    ) -> _PathFill:
        """Fill in from their paths what the tags of tracks read since the
        last pass left out.

        Paths are parsed a batch at a time off the event loop, and a batch
        is written as one transaction. A value is replaced only while it is
        what the read, or the last fill, left: one a tag, the enricher or a
        user set since stands.

        @param track_ids Only these tracks.
        @param stale Also tracks filled by any filename model but this one.
        """
        identity = _filename_model_identity()
        pending = await self.db_manager.get_tracks_awaiting_path_fill(
            identity if stale else None, track_ids
        )
        reachable: List[Tuple[Dict[str, Any], str]] = []
        unreached = False
        for row in pending:
            root = self.storage.root_of(row["file_path"], available_folders)
            if root is None:
                unreached = True
            else:
                reachable.append((row, root))

        filled = _PathFill(set(), set(), unreached)
        for start in range(0, len(reachable), _PATHS_PER_FILL):
            batch = reachable[start:start + _PATHS_PER_FILL]
            parses = await asyncio.to_thread(
                lambda: [parse_music_path(row["file_path"], root) for row, root in batch]
            )
            fills = [
                (row, self._path_fields(parse, row["file_path"]))
                for (row, _), parse in zip(batch, parses)
            ]

            async def write_batch() -> None:
                await self._write_path_fills(fills, identity, filled)

            async with shared_connection(self.config.db_path):
                await in_one_transaction(self.config.db_path, write_batch)
            await self._organized(len(batch))
        if filled.tracks:
            logger.info("Filled in %d track(s) from their paths", len(filled.tracks))
        return filled

    async def _write_path_fills(
        self,
        fills: List[Tuple[Dict[str, Any], Dict[str, Any]]],
        identity: str,
        filled: _PathFill,
    ) -> None:
        """Database calls only, inside the transaction that writes them."""
        current = await self.db_manager.get_path_fields(row["id"] for row, _ in fills)
        for row, said in fills:
            track = current.get(row["id"])
            if track is None:
                continue
            gaps = row["tag_gaps"]
            left = row["path_parse"] or self._path_fields(None, row["file_path"])
            fields = {
                column: said[column]
                for gap, column in _PATH_COLUMNS.items()
                if gap in gaps
                and track[column] == left[column]
                and said[column] != track[column]
            }
            if "artist_id" in fields and await self._write_artist(
                _ParentRow(
                    said["artist_id"],
                    {
                        "id": said["artist_id"],
                        "name": said["artist_name"],
                        "enriched": 0,
                        "last_updated": int(time.time()),
                    },
                ),
                {},
            ):
                filled.artists.add(said["artist_id"])
            if "artist_id" in fields and track["album_id"] not in _PLACEHOLDER_IDS:
                await self.db_manager.fill_album_artist(
                    track["album_id"], said["artist_id"]
                )
            for column in fields.keys() & {"title", "artist_id"}:
                await self._record_origin(
                    "track", row["id"], column, from_tag=False, path_source=FILENAME
                )
            if (
                "year" in gaps
                and said["year"] is not None
                and track["album_id"] not in _PLACEHOLDER_IDS
                and await self.db_manager.fill_album_year(track["album_id"], said["year"])
            ):
                await self._record_origin(
                    "album", track["album_id"], "year",
                    from_tag=False, path_source=FOLDER_NAME,
                )
            await self.db_manager.write_path_fill(
                row["id"], fields, json.dumps({"model": identity, **said})
            )
            if fields:
                filled.tracks.add(row["id"])

    async def _record_origin(
        self,
        entity_type: str,
        entity_id: str,
        field: str,
        *,
        from_tag: bool,
        path_source: str,
    ) -> None:
        """Say whether this scan read the value from a tag or off the path.

        A guess is not allowed to displace a stronger origin on a row more
        than one file contributes to, or the order a folder happened to be
        walked in would decide its provenance. A track row is one file's, so
        it always records what this scan just derived.
        """
        if entity_id in _PLACEHOLDER_IDS:
            return
        await self.db_manager.record_resolved_origin(
            entity_type,
            entity_id,
            field,
            TAG_CONSENSUS if from_tag else path_source,
            OBSERVED if from_tag else GUESSED,
            keep_stronger=not from_tag and entity_type in _SHARED_ENTITIES,
        )

    async def _title_is_ours_to_derive(self, album_id: str) -> bool:
        """Whether this album's title is still locally derived.

        False once an external source has resolved it — see the caller.
        An album with no recorded origin predates provenance and is treated
        as locally derived, which is what it was.
        """
        origin = await self.db_manager.get_resolved_origin(
            "album", album_id, "title"
        )
        return origin is None or origin["source"] in LOCALLY_DERIVED

    def _album_facts_from_path(self, folder_rows: List) -> Dict[str, Any]:
        """What the filename model reads about the album of one folder.

        Parsed from a member file rather than per track: every file in the
        folder shares the directory the album name comes from, so the first
        one that names an album answers for all of them. A member's path the
        current model has already been asked about is not asked again.
        """
        identity = _filename_model_identity()
        for track, evidence in folder_rows:
            said = json.loads(evidence.get("path_parse") or "null")
            if said is None or said.get("model") != identity:
                path = track.get("file_path")
                if not path:
                    continue
                parsed = parse_music_path(
                    path, self.storage.root_of(path, self.music_folders)
                )
                said = {"album": parsed.album, "year": parsed.year} if parsed else {}
            if said.get("album"):
                return {
                    "path_album_title": said["album"],
                    "path_album_year": said["year"],
                }
        return {}

    def _repair_tag_text(self, text: str) -> str:
        """Mojibake, web-entity and dotted-abbreviation repair for one tag
        string ("Â.Öîé" / "&amp;" / "В.Цой" all read right afterwards)."""
        return repair_tag_text(text, self.config.legacy_tag_encoding)

    def _tag_format_of(self, file_path: str) -> Tuple[str, Optional[_TagFormat]]:
        """The media type a file is recorded with, and how it is read, or
        None for a type this module cannot read."""
        mime_type = media_type_of(file_path) or "application/octet-stream"
        return mime_type, self._TAG_FORMATS.get(mime_type)

    def _extract_metadata(
        self, storage: FileStorage, file_path: str
    ) -> Optional[Dict]:
        """Extract metadata from a music file, or None when it cannot be
        parsed.

        @raise OSError If the bytes could not be read, which says nothing
            about the file: a share that dropped mid-read must not park a
            track until the file itself changes.
        """
        try:
            if file_path.lower().endswith(".bin"):
                metadata = {"format": "audio/wav"}
                self._augment_with_cue(storage, file_path, metadata)
                return metadata
            mime_type, tag_format = self._tag_format_of(file_path)
            if tag_format is None:
                logger.warning(
                    f"Unsupported file format: {file_path}, format: {mime_type}"
                )
                return None
            with storage.open(
                file_path, read_ahead_bytes=tag_format.read_ahead_bytes
            ) as audio:
                parsed = tag_format.read(audio)
                metadata = tag_format.extract(
                    self, parsed, audio, {"format": mime_type}
                )
                cover = tag_format.cover(parsed)
            if cover is not None:
                metadata["album_art"] = cover.data
                metadata["album_art_type"] = cover.picture_type
                metadata["album_art_digest"] = picture_digest(cover.data)
            self._augment_with_cue(storage, file_path, metadata)
            return metadata
        except UnplayableFile as e:
            logger.warning("Not indexing %s: %s", file_path, e)
            return None
        except Exception as e:
            failure = storage_failure(e)
            if failure is not None:
                raise failure
            logger.exception(f"Error extracting metadata from {file_path}: {str(e)}")
            return None

    def _augment_with_cue(
        self, storage: FileStorage, file_path: str, metadata: Dict
    ) -> None:
        """Fill blank fields from a sibling .cue (embedded tags still win) and
        stash the tracklist as evidence. Untagged single-file rips carry their
        real metadata in the .cue, not the folder name."""
        sheets = self._cue_sheets or CueSheets(self.music_folders)
        try:
            cue_path = sheets.find_for(storage, file_path)
            sheet = sheets.parse(storage, cue_path) if cue_path else None
        except CueSheetRefused as refusal:
            metadata["cue_refused"] = str(refusal)
            return
        if sheet is None:
            return

        cue_file = sheet.file_for(os.path.basename(file_path))
        if cue_file is None:
            return
        my_tracks = cue_file.tracks
        metadata["cue_signature"] = sheet.signature(cue_path)
        metadata["cue_sheet"] = cue_path
        # Disc header stored too, so clustering can prefer the cue album title.
        metadata["cue_tracks"] = {
            "album": sheet.title,
            "artist": sheet.performer,
            "tracks": [
                {
                    "number": t.number,
                    "title": t.title,
                    "performer": t.performer,
                    "start_seconds": t.start_seconds,
                }
                for t in my_tracks
            ],
        }

        # One-file-per-track rips can take missing tags directly from the sheet.
        one = my_tracks[0] if len(my_tracks) == 1 else None

        performer = (one.performer if one else None) or sheet.performer
        if not metadata.get("artist") and performer:
            metadata["artist"] = performer
        if not metadata.get("album") and sheet.title:
            metadata["album"] = sheet.title
        if not metadata.get("title"):
            if one and one.title:
                metadata["title"] = one.title
            elif sheet.title:
                metadata["title"] = sheet.title
        if one and one.number and not metadata.get("track_number"):
            metadata["track_number"] = one.number
        if not metadata.get("genre") and sheet.genre:
            metadata["genre"] = sheet.genre
        if not metadata.get("year") and (year := year_from_date(sheet.date)):
            metadata["year"] = year

        if sheet.disc_number and not metadata.get("disc_number"):
            metadata["disc_number"] = sheet.disc_number
        try:
            windows = cue_file.segments(storage, file_path)
        except (RuntimeError, ValueError) as error:
            logger.warning("Cannot split cue image %s: %s", file_path, error)
            return
        if not windows:
            return
        if not metadata.get("album"):
            metadata["album"] = Path(cue_path).stem
            metadata["cue_tracks"]["album"] = metadata["album"]
        if metadata.get("raw_tags"):
            metadata["raw_tags"] = disc_tags(metadata["raw_tags"])
        metadata.pop("replaygain_gain", None)
        metadata.pop("replaygain_peak", None)
        segments = []
        for ordinal, (track, segment) in enumerate(windows, 1):
            number = track.number or ordinal
            tags = {
                "title": track.title or f"Track {number:02d}",
                "artist": track.performer or sheet.performer or metadata.get("artist"),
                "track_number": number,
                "duration": (segment.end - segment.start) // segment.rate,
            }
            segments.append((segment, tags))
        if file_path.lower().endswith(".bin"):
            metadata["stream_info"] = {
                "codec": "pcm", "sample_rate": 44100, "channels": 2, "bits_per_sample": 16,
            }
        metadata["segments"] = segments

    def _extract_mp3_metadata(self, mp3: MP3, audio: BinaryIO, metadata: Dict) -> Dict:
        return self._extract_id3_metadata(mp3, metadata, "mp3")

    def _extract_adts_metadata(
        self, aac: AdtsFile, audio: BinaryIO, metadata: Dict
    ) -> Dict:
        metadata = self._extract_id3_metadata(aac, metadata, "aac")
        # mutagen averages ADTS frame sizes as floats.
        metadata["stream_info"]["bitrate"] = int(aac.info.bitrate)
        return metadata

    def _extract_dsf_metadata(self, dsf: DSF, audio: BinaryIO, metadata: Dict) -> Dict:
        return self._extract_dsd_metadata(dsf, metadata, "dsf")

    def _extract_wav_metadata(self, wav, audio: BinaryIO, metadata: Dict) -> Dict:
        codec = "pcm_float" if wav.info.audio_format == 3 else "pcm"
        metadata = self._extract_id3_metadata(wav, metadata, codec)
        metadata["stream_info"].update(
            bits_per_sample=wav.info.bits_per_sample,
            container="wav",
        )
        return metadata

    def _extract_dsdiff_metadata(
        self, dsdiff: DSDIFF, audio: BinaryIO, metadata: Dict
    ) -> Dict:
        """DSDIFF's own artist and title fill what its ID3 tag leaves out."""
        metadata = self._extract_dsd_metadata(dsdiff, metadata, "dsdiff")
        native_tags = native_dsdiff_tags(audio)
        metadata["raw_tags"].update(native_tags)
        for tag, field in (("DIAR", "artist"), ("DITI", "title")):
            if native_tags.get(tag) and not metadata.get(field):
                metadata[field] = native_tags[tag]
        return metadata

    def _extract_dsd_metadata(self, dsd, metadata: Dict, container: str) -> Dict:
        metadata = self._extract_id3_metadata(dsd, metadata, "dsd")
        # DSF's bits_per_sample field means bit order (1 or 8),
        # not audio precision. DSD always has one-bit samples.
        metadata["stream_info"].update(
            bits_per_sample=1,
            bitrate=dsd.info.sample_rate * dsd.info.channels,
            container=container,
            compression=getattr(dsd.info, "compression", "DSD"),
        )
        return metadata

    def _extract_id3_metadata(self, audio_file, metadata: Dict, codec: str) -> Dict:
        # Use tags the container reader already parsed, including on shares.
        # Untagged MP3/DSF/DSDIFF files use the normal filename fallback.
        id3 = audio_file.tags if audio_file.tags is not None else ID3()
        metadata["duration"] = int(audio_file.info.length)
        if "TIT2" in id3:
            metadata["title"] = str(id3["TIT2"])
        if "TPE1" in id3:
            metadata["artist"] = str(id3["TPE1"])
        if "TALB" in id3:
            metadata["album"] = str(id3["TALB"])
        if "TRCK" in id3:
            track_str = str(id3["TRCK"])
            if "/" in track_str:
                track_str = track_str.split("/")[0]
            try:
                metadata["track_number"] = int(track_str)
            except ValueError:
                pass
        if "TPOS" in id3:
            disc_str = str(id3["TPOS"])
            if "/" in disc_str:
                disc_str = disc_str.split("/")[0]
            try:
                metadata["disc_number"] = int(disc_str)
            except ValueError:
                pass
        if "TDRC" in id3 and (year := year_from_date(id3["TDRC"])):
            metadata["year"] = year
        if "TCON" in id3:
            metadata["genre"] = str(id3["TCON"])
        # Verbatim text frames (incl. TPE2 album-artist, TCMP compilation) +
        # stream info for the clusterer. Binary frames (APIC) skipped.
        metadata["raw_tags"] = {
            key: str(frame)
            for key, frame in id3.items()
            if not key.startswith("APIC")
        }
        metadata.update(read_replaygain(metadata["raw_tags"]))
        metadata["stream_info"] = {
            "sample_rate": getattr(audio_file.info, "sample_rate", None),
            "channels": getattr(audio_file.info, "channels", None),
            "bitrate": getattr(audio_file.info, "bitrate", None),
            "codec": codec,
            "encoder": str(id3["TSSE"])
            if "TSSE" in id3
            else (str(id3["TENC"]) if "TENC" in id3 else None),
        }
        return metadata

    def _extract_flac_metadata(
        self, flac: FLAC, audio: BinaryIO, metadata: Dict
    ) -> Dict:
        return self._extract_vorbis_comment_metadata(flac, flac.info, metadata, "flac")

    def _extract_ogg_vorbis_metadata(
        self, vorbis: OggVorbis, audio: BinaryIO, metadata: Dict
    ) -> Dict:
        metadata = self._extract_vorbis_comment_metadata(
            vorbis, vorbis.info, metadata, "vorbis"
        )
        # A header with no bitrate fields reads as 0, which is not a bitrate.
        metadata["stream_info"]["bitrate"] = vorbis.info.bitrate or None
        return metadata

    def _extract_mp4_metadata(
        self, mp4: Mp4Audio, audio: BinaryIO, metadata: Dict
    ) -> Dict:
        metadata = self._extract_vorbis_comment_metadata(
            mp4.comments, mp4.info, metadata, mp4.codec
        )
        # A lossless sample entry may give no bitrate, which mutagen reads as 0.
        metadata["stream_info"].update(
            bitrate=mp4.info.bitrate or None, container="mp4"
        )
        return metadata

    def _extract_musepack_metadata(
        self, mpc: Musepack, audio: BinaryIO, metadata: Dict
    ) -> Dict:
        metadata = self._extract_vorbis_comment_metadata(
            ape_comments(mpc.tags), mpc.info, metadata, "musepack"
        )
        metadata["stream_info"]["bitrate"] = mpc.info.bitrate or None
        # mpcgain writes ReplayGain into the stream header, not the tags.
        header = read_musepack_replaygain(mpc.info)
        for prefix in ("replaygain", "replaygain_album"):
            pair = {f"{prefix}_gain", f"{prefix}_peak"}
            if not pair & metadata.keys():
                metadata.update({k: v for k, v in header.items() if k in pair})
        return metadata

    def _extract_vorbis_comment_metadata(
        self, comments, info, metadata: Dict, codec: str
    ) -> Dict:
        """Fill ``metadata`` from a file tagged with Vorbis comments.

        @param comments A mapping of lower-case keys to lists of values,
            whatever the container.
        @param info The mutagen stream information of the audio.
        """
        comments = _comment_lists(comments)
        metadata["duration"] = int(info.length)
        if "title" in comments:
            metadata["title"] = comments["title"][0]
        if "artist" in comments:
            metadata["artist"] = comments["artist"][0]
        if "album" in comments:
            metadata["album"] = comments["album"][0]
        if "tracknumber" in comments:
            track_str = comments["tracknumber"][0]
            if "/" in track_str:
                track_str = track_str.split("/")[0]
            try:
                metadata["track_number"] = int(track_str)
            except ValueError:
                pass
        if "discnumber" in comments:
            disc_str = comments["discnumber"][0]
            if "/" in disc_str:
                disc_str = disc_str.split("/")[0]
            try:
                metadata["disc_number"] = int(disc_str)
            except ValueError:
                pass
        if "date" in comments and (year := year_from_date(comments["date"][0])):
            metadata["year"] = year
        if "genre" in comments:
            metadata["genre"] = comments["genre"][0]
        metadata.update(read_replaygain(comments))
        # Every Vorbis comment verbatim (incl. albumartist/compilation) +
        # stream info. Keys can repeat, so values are lists.
        metadata["raw_tags"] = {
            key: values
            for key, values in comments.items()
            if key not in _PICTURE_COMMENTS
        }
        metadata["stream_info"] = {
            "sample_rate": getattr(info, "sample_rate", None),
            "bits_per_sample": getattr(info, "bits_per_sample", None),
            "channels": getattr(info, "channels", None),
            "codec": codec,
            "encoder": comments["encoder"][0] if "encoder" in comments else None,
        }
        return metadata

    #: How each media type ``_tag_format_of`` names is indexed.
    _TAG_FORMATS = {
        media_type: _TagFormat(TAG_READERS[media_type], extract)
        for media_type, extract in {
            "audio/mpeg": _extract_mp3_metadata,
            "audio/flac": _extract_flac_metadata,
            "audio/wav": _extract_wav_metadata,
            "audio/ogg": _extract_ogg_vorbis_metadata,
            "audio/mp4": _extract_mp4_metadata,
            "audio/aac": _extract_adts_metadata,
            "audio/x-musepack": _extract_musepack_metadata,
            "audio/x-dsf": _extract_dsf_metadata,
            "audio/x-dff": _extract_dsdiff_metadata,
        }.items()
    }

    def _embedded_art(
        self, storage: FileStorage, file_path: str
    ) -> Optional[bytes]:
        """The bytes of :meth:`_embedded_cover`, or None."""
        cover = self._embedded_cover(storage, file_path)
        return cover.data if cover is not None else None

    def _embedded_cover(
        self, storage: FileStorage, file_path: str
    ) -> Optional[EmbeddedCover]:
        """Read just the embedded cover from a file, or None when its tags
        give up none.

        @raise OSError If the file cannot be read, which says nothing about
            its tags — though the tag reader reports it as a tag error.
        """
        _, tag_format = self._tag_format_of(file_path)
        if tag_format is None:
            return None
        read = tag_format.read_tags or tag_format.read
        try:
            with storage.open(
                file_path, read_ahead_bytes=tag_format.read_ahead_bytes
            ) as audio:
                watched = WatchedFile(audio)
                try:
                    return tag_format.cover(read(watched))
                except Exception as e:
                    if watched.read_error is not None:
                        raise watched.read_error from None
                    logger.debug(
                        "Could not read embedded art from %s: %s", file_path, e
                    )
                    return None
        except Exception as e:
            failure = storage_failure(e)
            if failure is not None:
                raise failure
            logger.debug("Could not open %s for its art: %s", file_path, e)
            return None

    async def _reread_covers_of_older_readers(
        self, available_folders: List[str]
    ) -> int:
        """Read just the embedded cover of each ID3-tagged file whose
        evidence older readers recorded, and say how many were read.

        Files read since the new readers arrived are passed over, so one
        that could not be reached is read on a later scan and the rest are
        not read again; once none is left the pass is over for good.
        """
        version, _, since = (
            await self.db_manager.get_indexer_state("cover_readers") or ""
        ).partition(":")
        if version == str(COVER_READERS_VERSION) and since == "done":
            return 0
        if version != str(COVER_READERS_VERSION) or not since:
            # Past every row already written, whatever the clock says.
            newest = await self.db_manager.get_latest_evidence_time()
            since = str(max(int(time.time()), newest + 1))
            await self.db_manager.set_indexer_state(
                "cover_readers", f"{COVER_READERS_VERSION}:{since}"
            )
        reread: List[Tuple[str, Optional[str], Optional[int]]] = []
        missed = False
        for track_id, file_path in await self.db_manager.get_tracks_read_before(
            int(since)
        ):
            if media_type_of(file_path) not in _ID3_COVER_TYPES:
                continue
            if self.storage.root_of(file_path, available_folders) is None:
                missed = True
                continue
            storage = self.storage.for_path(file_path)
            try:
                cover = await asyncio.to_thread(
                    self._embedded_cover, storage, file_path
                )
            except OSError as e:
                logger.debug(f"Could not re-read the cover of {file_path}: {e}")
                missed = True
                continue
            reread.append(
                (track_id, picture_digest(cover.data), cover.picture_type)
                if cover
                else (track_id, None, None)
            )
        await self.db_manager.set_art_evidence(reread)
        if not missed:
            await self.db_manager.set_indexer_state(
                "cover_readers", f"{COVER_READERS_VERSION}:done"
            )
        return len(reread)

    async def _hash_new_covers(self, available_folders: List[str]) -> int:
        """Give every embedded picture read since the last pass its dHash,
        and say how many pictures it went to the files for.

        Each picture is decoded once, from the first file carrying it that
        reads, however many tracks share it, with :func:`background_workers`
        decodes at a time. One that no file could be read for is left for
        the next pass.
        """
        carriers: Dict[str, List[str]] = {}
        hashes: Dict[str, Optional[str]] = {}
        for digest, path, known in await self.db_manager.get_unhashed_covers():
            if known is not None:
                hashes[digest] = known
            elif self.storage.root_of(path, available_folders) is not None:
                carriers.setdefault(digest, []).append(path)
        async def decode(carrier: Tuple[str, List[str]]) -> Tuple[bool, Optional[str]]:
            outcome = await asyncio.to_thread(self._hash_cover, *carrier)
            await self._organized(1)
            return outcome

        decoded = await map_bounded(list(carriers.items()), decode, background_workers())
        for digest, (read, phash) in zip(carriers, decoded):
            if read:
                hashes[digest] = phash
        await self.db_manager.set_cover_hashes(hashes)
        return len(carriers)

    def _hash_cover(
        self, digest: str, paths: List[str]
    ) -> Tuple[bool, Optional[str]]:
        """Whether any file carrying the picture could be read, and its
        dHash: None when it will not decode, or when no file carries it any
        more."""
        read = False
        for path in paths:
            try:
                cover = self._embedded_cover(self.storage.for_path(path), path)
            except OSError as e:
                logger.debug(f"Could not read the cover of {path}: {e}")
                continue
            read = True
            if cover is not None and picture_digest(cover.data) == digest:
                return True, dhash_bytes(cover.data)
        return read, None

    async def resolve_artwork(
        self,
        available_folders: List[str],
        listings: Optional[Listings] = None,
        dirty_dirs: AbstractSet[str] = frozenset(),
    ) -> int:
        """Give every album the cover its local art decides, and every track
        whose own embedded cover differs that picture, before the online
        sources are asked for any; see :class:`ArtworkResolver`. Pictures
        read since the last pass are hashed first, since the decision
        compares them."""
        await self._hash_new_covers(available_folders)
        return await self._decide_covers(available_folders, listings, dirty_dirs)

    async def _decide_covers(
        self,
        available_folders: List[str],
        listings: Optional[Listings] = None,
        dirty_dirs: AbstractSet[str] = frozenset(),
    ) -> int:
        """:meth:`resolve_artwork` once the pictures are hashed."""
        changed = await self.artwork_resolver.resolve(
            available_folders, listings, dirty_dirs
        )
        if changed:
            logger.info("Changed the cover of %d album(s)", changed)
        return changed

    async def recluster(self) -> Dict[str, int]:
        """Folder-first album grouping over the whole library.

        Plans each folder (folder-first partition + V/A classification), merges
        disc-sibling folders, assigns stable album ids (overlap reattach so an
        unchanged library is a no-op), then applies: album rows, guarded
        album_id reassignment, album_cluster rows, and id aliases. Replaces the
        V/A-only pass when folder_first_clustering is on.
        """
        from ..clustering.cluster_db import AsyncClusterDb
        from ..clustering.identity import assign_stable_ids
        from ..clustering.merge import merge_disc_siblings
        from ..clustering.planner import FolderDisc, plan_folder, planned_disc

        rows = await self.db_manager.get_tracks_with_evidence()
        if not rows:
            return {"clusters": 0, "reassigned": 0, "aliases": 0, "orphans": 0}

        by_folder: Dict[str, List] = {}
        current_album_of: Dict[str, str] = {}
        folder_discs: Dict[str, FolderDisc] = {}
        for track, ev in rows:
            folder = album_folder_for_path(track.get("file_path") or "")
            if not folder:
                continue
            track["disc_number"], placed = planned_disc(track, ev)
            if placed is not None:
                folder_discs[track["id"]] = placed
            by_folder.setdefault(folder, []).append((track, ev))
            current_album_of[track["id"]] = track.get("album_id") or "unknown_album"

        clusters = []
        for folder, folder_rows in by_folder.items():
            clusters.extend(
                plan_folder(
                    folder,
                    folder_rows,
                    legacy_encoding=self.config.legacy_tag_encoding,
                    is_library_root=folder in self.music_folders,
                    **self._album_facts_from_path(folder_rows),
                ).clusters
            )
        clusters = merge_disc_siblings(clusters)

        if folder_discs:
            confirmed = {
                tid
                for cluster in clusters
                if cluster.kind == "multi_disc" and len(cluster.disc_numbers) > 1
                for tid in cluster.track_ids
            }
            changes = []
            for tid, placed in folder_discs.items():
                kept = placed.settled(tid in confirmed)
                if kept != (placed.stored, placed.guess):
                    changes.append((*kept, tid, placed.stored, placed.guess))
            if changes:
                await self.db_manager.update_folder_discs(changes)

        ids, aliases = assign_stable_ids(clusters, current_album_of)

        cluster_db = AsyncClusterDb(self.config)
        va_seeded = False
        reassigned = 0
        affected_albums: Set[str] = set()

        for cluster, album_id in zip(clusters, ids):
            if cluster.kind != "singles_pool":
                anchor = cluster.anchor_artist_id
                if cluster.kind == "compilation" and not va_seeded:
                    await self._ensure_various_artists()
                    va_seeded = True
                existing = await self.db_manager.get_album_by_id(album_id)
                title_is_ours = True
                if existing is None:
                    row = {
                        "id": album_id,
                        "title": cluster.title or "Unknown Album",
                        "artist_id": anchor,
                        "enriched": 0,
                        "last_updated": int(time.time()),
                    }
                    if cluster.year is not None:
                        row["year"] = cluster.year
                    await self.db_manager.insert_album(row)
                else:
                    # Refresh the anchor (e.g. re-point to Various Artists) and
                    # the title. A title an external source resolved is left
                    # alone: this pass rebuilds one from the folder on every
                    # scan, so re-deriving it would revert that correction
                    # every scan. Covers are untouched either way.
                    fixes = {}
                    title_is_ours = await self._title_is_ours_to_derive(album_id)
                    if existing.get("artist_id") != anchor:
                        fixes["artist_id"] = anchor
                    if (
                        cluster.title
                        and existing.get("title") != cluster.title
                        and title_is_ours
                    ):
                        fixes["title"] = cluster.title
                    # A year read off the folder only ever fills a gap: an
                    # album some source already dated keeps that date.
                    if cluster.year is not None and existing.get("year") is None:
                        fixes["year"] = cluster.year
                    if fixes:
                        await self.db_manager.update_album(album_id, fixes)
                if cluster.year is not None:
                    await self._record_origin(
                        "album", album_id, "year", from_tag=False,
                        path_source=FOLDER_NAME,
                    )
                # Only for a title this pass owns: a tag consensus recorded
                # over an external source's origin would read as locally
                # derived on the next scan, and the correction would be
                # rebuilt away by the pass that must not touch it.
                if cluster.title and title_is_ours:
                    await self._record_origin(
                        "album", album_id, "title",
                        from_tag=cluster.title_source == TAG_CONSENSUS,
                        path_source=FOLDER_NAME,
                    )
                await cluster_db.upsert_cluster(
                    album_id,
                    primary_folder=cluster.folder,
                    grouping_conf=1.0,
                    grouping_basis=json.dumps(cluster.grouping_basis),
                    kind=cluster.kind,
                    bump_generation=True,
                )
            affected_albums.add(album_id)
            for tid in cluster.track_ids:
                if current_album_of.get(tid) != album_id:
                    await self.db_manager.reassign_album(tid, album_id)
                    affected_albums.add(current_album_of.get(tid) or "unknown_album")
                    reassigned += 1

        for old_id, new_id in aliases:
            await cluster_db.add_alias(old_id, new_id, "album")

        for album_id in affected_albums:
            if album_id and album_id != "unknown_album":
                await self.db_manager.update_album_stats(album_id)

        deleted_albums, _ = await self.db_manager.delete_orphaned_albums_and_artists()
        return {
            "clusters": len(clusters),
            "reassigned": reassigned,
            "aliases": len(aliases),
            "orphans": deleted_albums,
        }

    async def orphan_va_folder_tracks(self) -> Dict[str, int]:
        """Coalesce a V/A folder's per-track albums into one compilation album.

        Context: the indexer creates one album row per
        ``(album_folder, normalized_title)`` pair. In a V/A folder
        where each track carries its own album tag (e.g. a Jamendo
        playlist), that produces N single-track albums anchored to N
        different artists — a noisy mess in the album list.

        Behaviour: a qualifying compilation folder is collapsed into a
        single album anchored to the ``various_artists`` sentinel and
        titled after the folder (a ``VA -`` prefix is stripped). Each
        track keeps its real ``artist_id`` and still surfaces under
        that artist via ``LocalFilesInputModuleDb.get_artist_orphan_tracks``,
        which returns tracks whose ``album.artist_id != track.artist_id``
        — so the artist-navigation regression that sank an earlier
        umbrella-album attempt no longer applies.

        Two exceptions to the Various-Artists anchoring:
          * A generic dumping ground (a top-level ``music`` dir, a
            personal ``90s Mixes`` pile — see ``_compilation_title``) is
            *not* a real compilation: its tracks are left loose under
            ``unknown_album`` and surface under their artists the same way,
            without inventing a junk album.
          * A folder under a real artist's directory whose tracks are
            remixer-credited (e.g. ``.../Netsky/Remixes``) is that
            artist's own release, so the album is anchored to *them*, not
            Various Artists — see ``_parent_artist_for_folder``.
        The orphaned per-track albums are removed by the cleanup pass.

        Detection criterion is unchanged: a folder qualifies when
        its tracks span ≥``VA_MIN_DISTINCT_ARTISTS`` real artists
        AND the unique-artist-per-track ratio is ≥
        ``VA_MIN_ARTIST_UNIQUENESS``. That keeps mistagging artifacts
        (Abbey Road with 2-3 wrong-artist tags out of 17) from
        flipping to V/A.

        Returns counts of (coalesced_folders, repointed_tracks,
        deleted_orphans).
        """
        tracks = await self.db_manager.get_all_tracks()
        if not tracks:
            return {"folders": 0, "tracks": 0, "orphans": 0}

        # Group tracks by their album folder, and track which folders each
        # artist appears in (used to tell a real artist's remix album from a
        # genuine various-artists compilation).
        folder_tracks: Dict[str, List[Dict]] = {}
        artist_folders: Dict[str, Set[str]] = {}
        for t in tracks:
            if t.get("cue_segment") and t.get("album_id") != "unknown_album":
                continue  # The cue already identifies this compilation's release.
            folder = album_folder_for_path(t.get("file_path") or "")
            if not folder:
                continue
            folder_tracks.setdefault(folder, []).append(t)
            aid = t.get("artist_id")
            if aid:
                artist_folders.setdefault(aid, set()).add(folder)

        coalesced_folders = 0
        repointed_tracks = 0
        va_seeded = False  # create the Various-Artists sentinel at most once
        for folder, ts in folder_tracks.items():
            distinct_artists = {t["artist_id"] for t in ts if t.get("artist_id")}
            distinct_artists.discard("unknown_artist")
            n_artists = len(distinct_artists)
            n_tracks = len(ts)
            if n_artists < VA_MIN_DISTINCT_ARTISTS:
                continue
            if (n_artists / n_tracks) < VA_MIN_ARTIST_UNIQUENESS:
                continue

            # Decide where the folder's tracks go:
            #   * generic dump        -> stay loose under unknown_album
            #   * folder under a real artist (e.g. ".../Netsky/Remixes") whose
            #     tracks are remixer-credited -> that artist's album (so it
            #     doesn't masquerade as a Various-Artists compilation)
            #   * otherwise           -> a Various-Artists compilation album
            comp_title = _compilation_title(folder)
            album_reanchored = False
            if comp_title is None:
                target_id = "unknown_album"
                dest = "unknown_album"
            else:
                parent_artist = await self._parent_artist_for_folder(
                    folder, artist_folders
                )
                if parent_artist is not None:
                    owner_id = parent_artist["id"]
                    display_title = _strip_artist_prefix(
                        comp_title, parent_artist["name"]
                    )
                    dest = f"album '{display_title}' under {parent_artist['name']}"
                else:
                    owner_id = VARIOUS_ARTISTS_ID
                    display_title = comp_title
                    dest = f"compilation '{display_title}'"
                    if not va_seeded:
                        await self._ensure_various_artists()
                        va_seeded = True
                # Key the id on the title we actually store, so it honours the
                # generate_album_id (folder, normalized_title) invariant and
                # stays stable across re-scans.
                target_id = generate_album_id(display_title, folder)
                album_reanchored = await self._ensure_compilation_album(
                    target_id, display_title, owner_id
                )

            folder_repointed = 0
            for t in ts:
                # Re-point against target_id (not just "!= unknown_album") so
                # this also heals DBs detached by the older behaviour.
                if t["album_id"] != target_id:
                    await self.db_manager.update_track(t["id"], {"album_id": target_id})
                    folder_repointed += 1

            # A folder counts as coalesced when tracks moved OR an existing
            # shared-tag album was re-anchored to Various Artists in place
            # (no re-point needed, but still real work worth reporting).
            if folder_repointed or album_reanchored:
                coalesced_folders += 1
                repointed_tracks += folder_repointed
                # The tracks now belong to target_id; recompute its
                # track_count/duration (the compilation album was created
                # without them, and any source albums are about to be deleted).
                if target_id != "unknown_album":
                    await self.db_manager.update_album_stats(target_id)
                if folder_repointed:
                    logger.info(
                        f"V/A folder '{folder}' ({n_tracks} tracks, "
                        f"{n_artists} artists): {folder_repointed} track(s) -> {dest}"
                    )
                else:
                    logger.info(
                        f"V/A folder '{folder}' ({n_tracks} tracks, "
                        f"{n_artists} artists): re-anchored album -> {dest}"
                    )
            else:
                # Already coalesced on a prior scan; idempotent no-op.
                logger.debug(
                    f"V/A folder '{folder}' already coalesced "
                    f"({n_tracks} tracks, {n_artists} artists)"
                )

        deleted_albums = 0
        if repointed_tracks > 0:
            deleted_albums, _ = (
                await self.db_manager.delete_orphaned_albums_and_artists()
            )

        return {
            "folders": coalesced_folders,
            "tracks": repointed_tracks,
            "orphans": deleted_albums,
        }

    async def _ensure_various_artists(self) -> None:
        """Seed the Various-Artists sentinel artist (compilation albums hang
        off it; real per-track artists are preserved on the tracks)."""
        if not await self.db_manager.get_artist_by_id(VARIOUS_ARTISTS_ID):
            await self.db_manager.insert_artist(
                {
                    "id": VARIOUS_ARTISTS_ID,
                    "name": "Various Artists",
                    "enriched": 0,
                    "last_updated": int(time.time()),
                }
            )

    async def _parent_artist_for_folder(
        self, folder: str, artist_folders: Dict[str, Set[str]]
    ) -> Optional[Dict]:
        """Return the artist that owns ``folder``'s parent directory when it's
        a real artist with a catalog *outside* this folder — i.e. the folder
        is that artist's own remix/mix release, not a true compilation.

        Returns None for generic parents (``music`` etc.) and for netlabels
        whose only content is this folder (they have no tracks elsewhere).
        """
        parent_name = os.path.basename(os.path.dirname(folder)).strip()
        if not parent_name or _GENERIC_FOLDER_RE.match(parent_name):
            return None
        artist_id = generate_artist_id(clean_display_name(parent_name) or parent_name)
        if not (artist_folders.get(artist_id, set()) - {folder}):
            return None
        return await self.db_manager.get_artist_by_id(artist_id)

    async def _ensure_compilation_album(
        self, album_id: str, title: str, artist_id: str
    ) -> bool:
        """Create the compilation album, or re-anchor an existing same-id album
        (process_file may have created it under the first track's artist with a
        different title).

        Returns True if the album was created or re-anchored this call, False if
        it already matched (so a re-scan can tell real work from a no-op).
        """
        existing = await self.db_manager.get_album_by_id(album_id)
        if not existing:
            await self.db_manager.insert_album(
                {
                    "id": album_id,
                    "title": title,
                    "artist_id": artist_id,
                    "enriched": 0,
                    "last_updated": int(time.time()),
                }
            )
            return True
        if existing.get("artist_id") != artist_id or existing.get("title") != title:
            await self.db_manager.update_album(
                album_id,
                {
                    "artist_id": artist_id,
                    "title": title,
                    "last_updated": int(time.time()),
                },
            )
            return True
        return False

    async def _probe_music_roots(
        self, roots: Optional[Iterable[str]] = None
    ) -> Dict[str, RootStatus]:
        """Availability of each configured root, giving a pending automount a
        bounded chance to complete before the root is called unavailable.

        Together rather than in turn: each root that is not there costs the
        whole retry window, and a scan should not pay for them end to end.
        Observed outages also schedule recovery independently of the scan
        interval; repeated observations retain the existing retry deadline.
        """
        roots = list(self.music_folders if roots is None else roots)
        statuses = await asyncio.gather(
            *(
                self.storage.for_path(root).await_root_available(root)
                for root in roots
            )
        )
        # Scans and deletion cleanup can discover an outage without any
        # failed file write. They owe the same recovery scan, including
        # when scheduled scans and notifications are disabled. Observing an
        # already suspended root must not restart or escalate its timer.
        for status in statuses:
            if not status.available and status.root not in self._source_retries:
                self._suspend_source(status)
        return dict(zip(roots, statuses))

    async def _blocked_reason(
        self, status: RootStatus, indexed_from: _IndexedFrom
    ) -> Optional[str]:
        """Why nothing under this root may be purged right now, or None.

        Four signatures of storage that is gone rather than emptied: the
        root is unavailable; the mount identity no longer matches the one
        the library was indexed from (a static share silently gave way to
        the directory underneath it); the root is another folder than the
        one indexed (a share whose server lost the drive behind it); or the
        root is empty with no recorded identity to vouch for it. An empty
        root whose identity and folder still match is a genuinely emptied
        library and purges normally.

        Emptiness is asked here rather than carried on the verdict because
        this is the only caller that needs it, and the listing it costs is a
        round trip on a share.
        """
        if not status.available:
            return status.reason
        if not status.matches(indexed_from.signature):
            return (
                f"the mount changed (indexed from {indexed_from.signature}, "
                f"now {status.identity})"
            )
        if not status.same_folder(indexed_from.folder):
            return (
                "it is not the folder the library was indexed from (folder "
                f"{indexed_from.folder}, now {status.folder_id}), as when the "
                "drive behind a share did not mount"
            )
        if not indexed_from.signature and await self._holds_nothing(status.root):
            return "the folder is empty while the library expects files there"
        return None

    async def _indexed_from(self, root: str) -> _IndexedFrom:
        return _IndexedFrom(
            await self.db_manager.get_root_signature(root),
            await self.db_manager.get_root_folder(root),
        )

    async def _vouched_for(
        self, status: RootStatus, indexed_from: _IndexedFrom, tracks: List[str]
    ) -> _IndexedFrom:
        """``indexed_from``, with the folder now at the root in place of the
        recorded one when the root's own ``tracks`` are found in it.

        FAT numbers a folder afresh on every mount, as do some network
        filesystems, so the same music comes back under a new folder ID; the
        bare folder a share's server leaves in place of a lost drive holds
        none of it. The new ID is recorded, so the check is paid once.
        """
        if (
            not status.available
            or not status.folder_id
            or not status.matches(indexed_from.signature)
            or status.same_folder(indexed_from.folder)
            or not await self._any_there(_spread(tracks))
        ):
            return indexed_from
        logger.info(
            "Music folder %s answers from another folder ID (%s, recorded %s) "
            "holding its music; recording the new one",
            status.root, status.folder_id, indexed_from.folder,
        )
        await self.db_manager.set_root_folder(status.root, status.folder_id)
        return replace(indexed_from, folder=status.folder_id)

    async def _holds_nothing(self, root: str) -> bool:
        """Whether the root offers nothing to index, or will not say.

        A listing that fails or never comes back is not evidence that the
        library was emptied, so it weighs the same way an empty folder does:
        as a reason to keep the rows.
        """
        storage = self.storage.for_path(root)
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(storage.is_empty, root), PROBE_TIMEOUT_S
            )
        except (asyncio.TimeoutError, TimeoutError, OSError) as e:
            logger.warning("Could not list %s: %s", root, e)
            return True

    async def cleanup_stale_tracks(
        self, listed: AbstractSet[str] = frozenset(),
        *, affected_paths: Optional[AbstractSet[str]] = None,
    ) -> Dict[str, int]:
        """Remove entries that are no longer valid for the file system.

        A track is dropped when its file either no longer exists, or falls
        outside the currently configured music folders. The latter handles a
        changed folder config: when a parent folder is removed from the
        config, its files are no longer accessible to this module and must be
        purged so they aren't served or played. Because ``run_scan`` (and thus
        this method) runs on startup, the cleanup happens immediately after a
        restart with the new config. A track an earlier version indexed from a
        housekeeping folder — a NAS's recycle bin or snapshots — is dropped
        too, however reachable its share is.

        Guarded against unmounted storage: rows under a root that
        :meth:`_blocked_reason` rejects are never purged, and each
        candidate's root is re-probed right before deletion so a share going
        offline mid-sweep cannot masquerade as a deleted library. A source
        that reports most of its music missing at once keeps it too, until
        the files return or the library is rebuilt
        (:meth:`_too_much_missing`).

        @param listed Files a walk has just found, which are known to be
            there without asking again. Any other row costs a check of its
            own, including those in a folder the walk could not list.
        @param affected_paths Limit an incremental cleanup to these files
            and subtrees. Full scans still reconcile the complete library.
        """
        logger.debug("Checking for stale files in the database...")

        def affected(path: str) -> bool:
            return affected_paths is None or any(
                is_within(path, changed) for changed in affected_paths
            )

        # Match the innermost source, as credential routing does. A parent
        # notification must not bypass a nested source's mount guard.
        configured_roots = sorted(self.music_folders, key=len, reverse=True)
        roots = configured_roots if affected_paths is None else {
            root for root in configured_roots
            if any(
                is_within(path, root) or is_within(root, path)
                for path in affected_paths
            )
        }
        suspended = {
            root for root in roots
            if affected_paths is not None and root in self._source_retries
        }
        root_status = await self._probe_music_roots(set(roots) - suspended)
        root_status.update({
            root: self.storage.for_path(root).unavailable(root, "waiting for source recovery")
            for root in suspended
        })
        rooted = [
            (track, self.storage.root_of(track["file_path"], configured_roots))
            for track in await self.db_manager.get_all_tracks()
        ]
        tracks_per_root: Dict[Optional[str], List[str]] = {}
        for track, root in rooted:
            tracks_per_root.setdefault(root, []).append(track["file_path"])
        indexed_from = {
            root: await self._vouched_for(
                root_status[root],
                await self._indexed_from(root),
                tracks_per_root.get(root, []),
            )
            for root in roots
        }
        blocked_reasons = {}
        for root, status in root_status.items():
            reason = await self._blocked_reason(status, indexed_from[root])
            if reason is not None:
                blocked_reasons[root] = reason
        blocked = set(blocked_reasons)

        held = await self.db_manager.get_held_removals()
        candidates: List[Tuple[Dict[str, Any], Optional[str]]] = []
        under_live_root: List[Tuple[Dict[str, Any], str]] = []
        housekeeping: List[Dict[str, Any]] = []
        kept_per_root: Dict[str, int] = {}
        unaffected_per_root: Dict[Optional[str], List[str]] = {}
        for track, root in rooted:
            file_path = track["file_path"]
            if not affected(file_path):
                if file_path not in held:
                    unaffected_per_root.setdefault(root, []).append(file_path)
                continue
            if root is not None and in_housekeeping(file_path, root):
                housekeeping.append(track)
            elif root in blocked:
                kept_per_root[root] = kept_per_root.get(root, 0) + 1
            elif root is None:
                # A file the boundary check also puts outside the roots —
                # left by config change, not by unmount.
                if not self.storage.within_roots(file_path, self.music_folders):
                    candidates.append((track, None))
            else:
                under_live_root.append((track, root))

        gone = await self._missing_paths(
            (track["file_path"] for track, _ in under_live_root), listed
        )
        candidates.extend(
            (track, root)
            for track, root in under_live_root
            if track["file_path"] in gone
        )
        returned = {
            track["file_path"]
            for track, _ in under_live_root
            if track["file_path"] in held and track["file_path"] not in gone
        }

        for root, count in kept_per_root.items():
            logger.warning(
                f"Music folder {root} looks unmounted "
                f"({blocked_reasons[root]}); "
                f"keeping {count} track(s) that cannot be verified"
            )

        removed_tracks = 0
        for track in housekeeping:
            logger.info(
                "File is in a housekeeping folder, removing from database: "
                f"{track['file_path']}"
            )
            await self.db_manager.delete_track(track["id"])
            removed_tracks += 1

        # Fresh probe and stat at delete time: the share may have gone
        # offline during the sweep.
        rechecked = sorted({r for _, r in candidates if r is not None})
        recheck = dict(
            zip(
                rechecked,
                await asyncio.gather(
                    *(
                        self.storage.for_path(root).probe_root(root)
                        for root in rechecked
                    )
                ),
            )
        )
        live_at_delete = {
            root for root in rechecked
            if await self._blocked_reason(recheck[root], indexed_from[root]) is None
        }
        gone_per_root: Dict[str, List[Dict[str, Any]]] = {}
        for track, root in candidates:
            if root is None:
                logger.info(
                    "File is outside the configured music folders, removing "
                    f"from database: {track['file_path']}"
                )
                await self.db_manager.delete_track(track["id"])
                removed_tracks += 1
            elif root in live_at_delete and await self._path_gone(track["file_path"]):
                gone_per_root.setdefault(root, []).append(track)

        for root, missing in gone_per_root.items():
            fresh = [track for track in missing if track["file_path"] not in held]
            expected = sum(path not in held for path in tracks_per_root[root])
            if await self._too_much_missing(
                root, len(fresh), expected, unaffected_per_root.get(root, [])
            ):
                await self.db_manager.hold_removals(
                    root, [track["file_path"] for track in fresh]
                )
                fresh = []
            if len(fresh) < len(missing):
                # Its failure-cache rows stay with the tracks kept.
                blocked.add(root)
            for track in fresh:
                logger.info(
                    "File no longer exists, removing from database: "
                    f"{track['file_path']}"
                )
                await self.db_manager.delete_track(track["id"])
                removed_tracks += 1
        if held:
            await self.db_manager.release_held_removals(returned)

        # Drop failure-cache rows for files that have since been deleted or
        # moved out of the configured folders, so the cache doesn't accumulate
        # entries for files this module no longer manages. Rows under a
        # blocked root are kept for the same reason their tracks are.
        checkable = [
            path
            for path in await self.db_manager.get_failure_paths()
            if affected(path)
            and self.storage.root_of(path, configured_roots) not in blocked
        ]
        gone_failures = await self._missing_paths(checkable, listed)
        for failed_path in checkable:
            if (
                failed_path in gone_failures
                or not self.storage.within_roots(failed_path, self.music_folders)
                or self._in_housekeeping(failed_path)
            ):
                await self.db_manager.clear_failure(failed_path)

        removed_albums, removed_artists = (
            await self.db_manager.delete_orphaned_albums_and_artists()
        )
        if removed_tracks > 0 or removed_albums > 0 or removed_artists > 0:
            logger.info(
                f"Cleanup completed: {removed_tracks} tracks, {removed_albums} albums, "
                f"and {removed_artists} artists removed"
            )
        else:
            logger.debug("No stale entries found in the database")
        return {
            "tracks": removed_tracks,
            "albums": removed_albums,
            "artists": removed_artists,
        }


@dataclass
class _ChangeBatch:
    """A queued watcher batch, coalesced until the consumer claims it."""

    changes: Set[Tuple[str, str]]
    claimed: bool = False

    def take(self) -> Set[Tuple[str, str]]:
        self.claimed = True
        return self.changes


async def _indexer_worker(
    config: LocalFilesConfig,
    db_manager: AsyncIndexerDb,
    scan_control: Optional[ScanControl] = None,
):
    """Serialize nightly checks, manual requests and watcher changes."""
    indexer_instance = None
    nightly = DailyRescan(
        config.daily_rescan,
        monotonic=time.monotonic,
        local_hour=lambda: time.localtime().tm_hour,
    )

    async def scan():
        if scan_control:
            scan_control.scanning.set()
            scan_control.pending.clear()
        try:
            await nightly.run(indexer_instance.start)
        finally:
            if _startup_walk is not None:
                _startup_walk.scan_ends()
            if scan_control:
                scan_control.scanning.clear()

    try:
        indexer_instance = FileIndexer(
            config, db_manager, busy=scan_control.busy if scan_control else None
        )
        if scan_control:
            scan_control.available.set()
        if _startup_walk is not None:
            await _startup_walk.until_armed()
        await scan()

        while not _shutdown_event.is_set():
            try:
                if (scan_control and scan_control.pending.is_set()) or nightly.due():
                    await scan()
                    continue
                try:
                    command = await asyncio.wait_for(
                        _indexer_queue.get(),
                        timeout=min(
                            1.0, max(0.01, indexer_instance.deferred_retry_in())
                        ),
                    )
                except asyncio.TimeoutError:
                    pass
                else:
                    try:
                        if command == "scan":
                            await scan()
                        elif command == "stop":
                            _shutdown_event.set()
                            break
                        elif isinstance(command, _ChangeBatch):
                            await indexer_instance.handle_incremental_changes(command.take())
                        elif isinstance(command, dict) and "incremental_changes" in command:
                            await indexer_instance.handle_incremental_changes(
                                command["incremental_changes"]
                            )
                    finally:
                        _indexer_queue.task_done()
                await indexer_instance.retry_deferred_files()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in indexer worker")
                await asyncio.sleep(5)
    finally:
        if indexer_instance is not None:
            await asyncio.to_thread(indexer_instance.storage.close)
        if scan_control:
            scan_control.available.clear()
            scan_control.pending.clear()
            scan_control.scanning.clear()


def _worth_indexing(kind: ChangeKind, path: str) -> bool:
    """Whether a reported change is one the library acts on.

    A directory event always is — a tree may have arrived whole, or taken
    tracks with it. A file event matters for a format this module indexes,
    and for an image that may be an album's cover.
    """
    if kind in (
        ChangeKind.DIR_ADDED, ChangeKind.DIR_REMOVED, ChangeKind.PATH_REMOVED
    ):
        return True
    if path.lower().endswith((".bin", ".cue")) or is_supported_audio_file(path):
        return True
    # A NAS's thumbnail cache writes an image for every image it sees.
    directories = path.replace("\\", "/").split("/")[:-1]
    return is_cover_image_name(os.path.basename(path)) and not any(
        is_housekeeping_dir(part) for part in directories
    )


async def _rearm_lost_roots(
    storage: FileStorage,
    watcher: ChangeWatcher,
    lost_roots: Dict[str, bool],
    db: AsyncIndexerDb,
) -> Set[str]:
    """Rearm returning roots and report which ones owe reconciliation."""
    rescan = set()
    candidates = [
        root for root in sorted(lost_roots) if not storage.should_defer_probe(root)
    ]
    statuses = await asyncio.gather(
        *(storage.probe_root(root) for root in candidates)
    )
    for root, status in zip(candidates, statuses):
        if not status.available:
            continue
        # Only a root that is actually armed leaves the lost set; one that is
        # back but still unwatchable is retried on the next pass instead of
        # being dropped and never watched again.
        try:
            if not await asyncio.to_thread(watcher.watch, root):
                logger.debug("Music folder is back but still unwatchable: %s", root)
                continue
            stored = await db.get_root_signature(root)
        except Exception:
            # Keep this root retryable without discarding reconciliation
            # already owed by earlier roots in this pass.
            logger.exception("Could not finish rearming music folder: %s", root)
            continue
        unmount_seen = lost_roots.pop(root)
        if not rearm_needs_rescan(unmount_seen, status, stored):
            logger.info(
                f"Music folder is back (same storage), watching it again: {root}"
            )
            continue
        logger.info(f"Music folder is back, watching it again and rescanning: {root}")
        rescan.add(root)
    return rescan


async def _watch_roots(
    config: LocalFilesConfig,
    storage: FileStorage,
    watcher: ChangeWatcher,
    roots: List[str],
) -> None:
    """Feed one storage's change notifications into the indexer queue.

    Owns the policy around the watcher: which roots are armed, when a lost
    one is tried again, and which changes are worth waking the indexer for.
    The watcher itself only reports what the protocol told it.

    @note Closes the watcher on every way out, arming included: an armed
        watch nobody retires holds its descriptors until the process ends.
    """
    db = AsyncIndexerDb(config)
    # Roots without watches (never armed, unmounted, or deleted), re-armed by
    # the loop below once they come back. True when an unmount lost the root;
    # False when a rescan is owed unconditionally.
    lost_roots: Dict[str, bool] = {}
    next_rearm_check = 0.0
    queued = None
    reconcile: Set[str] = set()
    # Armed before the first scan's walk; walked again unless that scan indexes them.
    armed_first: Set[str] = set()

    try:
        # Probed together: an unreachable root costs the probe timeout, and
        # three of them in a row would delay watching the folders that are
        # there.
        statuses = await asyncio.gather(
            *(storage.probe_root(root) for root in roots)
        )
        for root, status in zip(roots, statuses):
            if not status.available:
                lost_roots[root] = False
                logger.warning(
                    f"Music folder is not available yet, deferring watches: "
                    f"{root} ({status.reason})"
                )
                continue
            # Reachable but unwatchable is its own case — inotify watches are
            # a finite per-user resource, and a large library can exhaust
            # them. The root stays in lost_roots so it is armed if they free
            # up.
            if not await asyncio.to_thread(watcher.watch, root):
                lost_roots[root] = False
                logger.warning(
                    f"Music folder cannot be watched for changes, leaving it "
                    f"to rescans: {root}"
                )
            elif _startup_walk is None or _startup_walk.walk_has_begun:
                # Armed after the walk began, so what changed in between went unseen.
                reconcile.add(root)
            else:
                armed_first.add(root)
        if _startup_walk is not None:
            _startup_walk.armed()

        logger.info(
            f"Watching {len(roots) - len(lost_roots)} of {len(roots)} "
            f"{storage.scheme} music folder(s)"
        )

        while not _file_watcher_stop_event.is_set():
            try:
                result = await asyncio.to_thread(
                    watcher.poll, WATCH_POLL_INTERVAL_S
                )

                if armed_first:
                    missed = (
                        _startup_walk.missed(armed_first)
                        if _startup_walk is not None
                        else armed_first
                    )
                    if missed is not None:
                        reconcile |= missed
                        armed_first = set()

                if lost_roots and time.monotonic() >= next_rearm_check:
                    next_rearm_check = time.monotonic() + REARM_CHECK_INTERVAL_S
                    reconcile.update(
                        await _rearm_lost_roots(storage, watcher, lost_roots, db)
                    )

                for root in result.unmounted:
                    lost_roots[root] = True
                    logger.warning(
                        f"Storage went away under {root}; "
                        "suspending watches until it returns"
                    )
                for root in result.vanished:
                    lost_roots[root] = False
                for root in result.unsupported:
                    lost_roots.pop(root, None)

                changes = {
                    change for change in result.changes if _worth_indexing(*change)
                }
                reconcile.update(result.rescan)
                changes.update((ChangeKind.DIR_ADDED, root) for root in reconcile)
                if changes:
                    logger.debug(
                        f"File watcher detected {len(changes)} relevant events "
                        "(added/changed/removed)."
                    )
                    # The consumer claims the set before processing it. Until
                    # then, coalesce into its queued batch so a long scan
                    # cannot accumulate one command per notification window.
                    enqueue = queued is None or queued.claimed
                    if enqueue:
                        queued = _ChangeBatch(set())
                    pending = queued.changes
                    pending.update(changes)
                    if len(pending) > 10000:
                        pending.clear()
                        pending.update((ChangeKind.DIR_ADDED, root) for root in roots)
                    if enqueue:
                        await _indexer_queue.put(queued)
                    reconcile.clear()
                    logger.debug("Changes added to indexer queue for processing.")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception(f"Error reading change events: {e}")
                await asyncio.sleep(1)
    finally:
        await asyncio.to_thread(watcher.close)


async def _watch_one_storage(
    config: LocalFilesConfig,
    storage: FileStorage,
    watcher: ChangeWatcher,
    roots: List[str],
) -> None:
    """One storage's watch loop, whose failure is its own.

    Logged where it happens and raised no further: the loops run together,
    and one giving up would otherwise leave its siblings polling with nobody
    left to close them.
    """
    try:
        await _watch_roots(config, storage, watcher, roots)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Watching %s music folders stopped", storage.scheme)


async def _file_watcher_worker(config: LocalFilesConfig):
    """Background worker for real-time monitoring of the music folders.

    Watches for content arriving (files written or moved in, directories
    created or moved in — a moved-in tree emits no per-file events, so it
    is scanned as a unit) and content leaving (files or directories deleted
    or moved out, which schedules the stale-track cleanup).

    Only some protocols can report changes at all. Roots on storage that
    cannot are left to rescans, and when no root can be watched
    the worker returns rather than idling.
    """
    resolver = build_resolver(config)
    roots_by_storage: Dict[FileStorage, List[str]] = {}
    for root in library_roots(config, resolver):
        roots_by_storage.setdefault(resolver.for_path(root), []).append(root)

    watched: List[Tuple[FileStorage, ChangeWatcher]] = []
    try:
        for storage, roots in roots_by_storage.items():
            watcher = storage.watcher()
            if watcher is None:
                logger.info(
                    f"{storage.scheme} storage cannot report changes; "
                    f"{', '.join(roots)} rely on rescans"
                )
                continue
            watched.append((storage, watcher))

        if _startup_walk is not None:
            _startup_walk.expect(len(watched))
        if not watched:
            logger.info(
                "No music folder can report changes; rescans are what pick "
                "new files up"
            )
            return

        await asyncio.gather(
            *(
                _watch_one_storage(
                    config, storage, watcher, roots_by_storage[storage]
                )
                for storage, watcher in watched
            )
        )
    except asyncio.CancelledError:
        logger.info("File watcher worker cancelled.")
        raise
    finally:
        # Idempotent, so this also covers a loop that never started.
        for _, watcher in watched:
            await asyncio.to_thread(watcher.close)
        await asyncio.to_thread(resolver.close)
        logger.info("File watcher task exited")


def start_indexer(
    config: LocalFilesConfig,
    db_manager: AsyncIndexerDb,
    scan_control: Optional[ScanControl] = None,
) -> Optional[asyncio.Task]:
    """Start the indexer process in a background task"""
    global _indexer_task
    if _indexer_task and not _indexer_task.done():
        logger.warning("Indexer task already running, not starting another")
        return _indexer_task

    artwork_path = Path(config.artwork_path).expanduser().resolve()
    db_path = Path(config.db_path).expanduser().resolve()

    db_dir = os.path.dirname(db_path)
    if db_dir:  # Only create directory if path is not empty
        os.makedirs(db_dir, exist_ok=True)
    os.makedirs(artwork_path, exist_ok=True)
    os.makedirs(
        os.path.join(artwork_path, "album"),
        exist_ok=True,
    )
    os.makedirs(
        os.path.join(artwork_path, "artist"),
        exist_ok=True,
    )

    _indexer_task = asyncio.create_task(
        _indexer_worker(config, db_manager, scan_control)
    )

    # Add done callback to log any unhandled exceptions
    def _on_indexer_task_done(task):
        if task.cancelled():
            logger.info("Indexer task was cancelled")
        elif task.exception():
            logger.exception(f"Indexer task failed with exception: {task.exception()}")
        else:
            logger.info("Indexer task completed normally")

    _indexer_task.add_done_callback(_on_indexer_task_done)
    logger.info("Started file indexer background task")
    return _indexer_task


async def stop_indexer() -> bool:
    """Stop the indexer task"""
    global _indexer_task, _indexer_queue
    if _indexer_task and not _indexer_task.done():
        logger.info("Sending stop command to indexer task")
        try:
            await _indexer_queue.put("stop")
            await asyncio.wait_for(_indexer_task, timeout=7.0)
            logger.info("Indexer task successfully stopped")
            return True
        except asyncio.TimeoutError:
            logger.warning("Indexer task did not stop in time, cancelling.")
            _indexer_task.cancel()
            try:
                await _indexer_task
            except asyncio.CancelledError:
                logger.info("Indexer task was cancelled.")
            return False
        except Exception as e:
            logger.exception(f"Error stopping indexer task: {e}")
            return False
    elif _indexer_task and _indexer_task.done():
        logger.info("Indexer task was already done.")
        return True
    logger.info("No active indexer task to stop.")
    return False


async def stop_file_watcher() -> bool:
    """Stop the file watcher task"""
    global _file_watcher_task, _file_watcher_stop_event
    if _file_watcher_task and not _file_watcher_task.done():
        logger.info("Sending stop signal to file watcher task")
        _file_watcher_stop_event.set()
        try:
            await asyncio.wait_for(_file_watcher_task, timeout=7.0)
            logger.info("File watcher task successfully stopped")
            return True
        except asyncio.TimeoutError:
            logger.warning("File watcher task did not stop in time, cancelling.")
            _file_watcher_task.cancel()
            try:
                await _file_watcher_task
            except asyncio.CancelledError:
                logger.info("File watcher task was cancelled.")
            return False
        except Exception as e:
            logger.exception(f"Error stopping file watcher task: {e}")
            return False
    elif _file_watcher_task and _file_watcher_task.done():
        logger.info("File watcher task was already done.")
        return True
    logger.info("No active file watcher task to stop.")
    return False


def start_file_watcher(config: LocalFilesConfig) -> Optional[asyncio.Task]:
    """Start the file watcher process in a background task if enabled"""
    global _file_watcher_task, _file_watcher_stop_event, _startup_walk
    if not config.file_watch_enabled:
        logger.info("File watcher is disabled in config.")
        _startup_walk = None
        return None

    if _file_watcher_task and not _file_watcher_task.done():
        logger.warning("File watcher task already running, not starting another")
        return _file_watcher_task

    _file_watcher_stop_event.clear()
    _startup_walk = StartupWalk()
    _file_watcher_task = asyncio.create_task(_file_watcher_worker(config))

    # Add done callback to log any unhandled exceptions
    def _on_file_watcher_task_done(task):
        if task.cancelled():
            logger.info("File watcher task was cancelled")
        elif task.exception():
            logger.exception(
                f"File watcher task failed with exception: {task.exception()}"
            )
        else:
            logger.info("File watcher task completed normally")

    _file_watcher_task.add_done_callback(_on_file_watcher_task_done)
    logger.info("Started file watcher background task")
    return _file_watcher_task


# Process orchestration lives in librarian.py, which runs this indexer's
# worker loops and the enricher's in one event loop (Phase 2b). The
# start_indexer / start_file_watcher / stop_* helpers above are its API.
