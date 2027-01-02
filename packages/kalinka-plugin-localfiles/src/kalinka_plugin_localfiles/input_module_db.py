import math
import os
import re
import shutil
import sqlite3
import logging
from dataclasses import dataclass, field, replace
from typing import List, Mapping, Dict, Optional, Any, Sequence, Tuple
import time
from functools import lru_cache
from pathlib import Path

from .cue_audio import CueSegment
from .config_model import LocalFilesConfig
from .db_schema import (
    FAVORITE_ALBUM_MEMBERS_DDL,
    FAVORITES_DDL,
    STASH_AUDIO_EMBEDDINGS,
    ensure_embedding_snapshot,
)
from .enricher.acoustid_keys import STATE_KEY as ACOUSTID_REFUSAL_KEY
from .enricher.acoustid_keys import AcoustIdRefusal, refusal_on_record
from .enricher.mb_copy_state import STATE_KEY as MUSICBRAINZ_COPY_KEY
from .enricher.mb_copy_state import CopyStatus, status_on_record
from .kept_connections import KeptConnections
from .play_history import PlayRecord
from .utils.id_generator import generate_track_id
from .utils.name_utils import fold_diacritics
from .utils.years import album_year_sql

#: Plays kept in the history; the oldest beyond go.
PLAY_HISTORY_KEPT = 5000

logger = logging.getLogger(__name__.split(".")[-1])


_NON_WORD_RE = re.compile(r"[^\w\s]", re.UNICODE)


def _rebuilt_track_id(path: str, segment: Optional[str]) -> str:
    file_id = generate_track_id(path)
    return CueSegment.decode(segment).track_id(file_id) if segment else file_id


def fold_for_match(value: Optional[str]) -> str:
    """Normalise a string for accent/case/punctuation-insensitive ``LIKE``
    matching. Applied identically to BOTH the column (via the SQL ``fold``
    function) and the query term so the two sides normalise the same way:

      * diacritic-fold   — ``Oxygene`` finds ``Oxygène``
      * casefold         — Unicode case-insensitivity. SQLite's ``LIKE`` only
        folds ASCII, so without this a lowercase Cyrillic query
        (``гребенщиков``) never matches a capitalised name (``Гребенщиков``).
      * punctuation→space — ``Jean Michel Jarre`` matches ``Jean-Michel Jarre``.
    """
    plain = value or ""
    if not plain.isascii():
        plain = fold_diacritics(plain)
    return " ".join(_NON_WORD_RE.sub(" ", plain.casefold()).split())


def _sql_fold(value: Optional[str]) -> str:
    """SQLite-callable match-fold (see :func:`fold_for_match`). Registered as a
    deterministic ``fold`` function on every connection."""
    return fold_for_match(value)


# Tag writers separate multiple genres with any of these.
_GENRE_SPLIT_RE = re.compile(r"[,;/|]")


def genre_parts(value: Optional[str]) -> List[str]:
    """The genres a tag string names, as written."""
    if not value:
        return []
    return [part.strip() for part in _GENRE_SPLIT_RE.split(value) if part.strip()]


def split_genres(value: Optional[str]) -> List[str]:
    """[genre_parts] folded to their match form.

    One definition serves both the vocabulary and the matching, so a value the
    filter list offers is always a value the filter can find.
    """
    parts = (fold_for_match(part) for part in genre_parts(value))
    return [part for part in parts if part]


def _sql_has_genre(value: Optional[str], wanted: str) -> int:
    """SQLite-callable ``genre`` membership, registered as ``has_genre``.
    A substring ``LIKE`` would match ``rock`` inside ``rocksteady``."""
    return 1 if wanted in split_genres(value) else 0


@dataclass(frozen=True)
class _TextField:
    """SQL a text query's words are matched against. ``within`` places the
    test of ``expression`` where the listing's rows can use it: an album's
    title tested once per album, say, rather than once per track on it."""

    expression: str
    within: str = "{}"


@dataclass(frozen=True)
class _KindQuery:
    """How one entity kind is listed.

    One description drives that kind's own page, its count, and its slice of
    the library's mixed listing, so the three can never disagree about what
    the kind is or what narrows it.

    ``genre_predicate`` holds exactly one ``?`` testing a single genre against
    the row; a kind that carries no genre still consumes the parameter and
    matches nothing. ``decade_predicate`` likewise tests one decade, given as
    its first year, against the year the row's album first came out.
    """

    columns: str
    source: str
    id_expr: str
    ts_expr: str
    text_fields: Tuple["_TextField", ...]
    genre_predicate: str
    decade_predicate: str


def _decade_of(alias: str) -> str:
    """SQL for the first year of the decade the album ``alias`` came out in."""
    return f"({album_year_sql(alias)} / 10 * 10)"


SINGLES_TITLE = "Singles & loose tracks"

#: An album's title as the app shows it: the loose-track group goes by
#: :data:`SINGLES_TITLE`, not the placeholder its row stores. Requires the row
#: source to alias ``albums`` as ``a``.
ALBUM_TITLE = (
    f"CASE WHEN a.id = 'unknown_album' THEN '{SINGLES_TITLE}' ELSE a.title END"
)

#: Whether an album is listed: the loose-track group only while it holds a
#: track. Requires the row source to alias ``albums`` as ``a``.
LISTED_ALBUM = (
    "(a.id != 'unknown_album' OR EXISTS"
    " (SELECT 1 FROM tracks t WHERE t.album_id = a.id))"
)

# An artist without a credited album only has singles or tracks on someone
# else's album. Count those directly from the tracks.artist_id index.
_ARTIST_ALBUMS = "FROM albums al WHERE al.artist_id = ar.id AND al.id != 'unknown_album'"
ARTIST_COLUMNS = (
    f"ar.*, (SELECT COUNT(*) {_ARTIST_ALBUMS}) AS album_count,"
    f" CASE WHEN NOT EXISTS (SELECT 1 {_ARTIST_ALBUMS}) THEN"
    " (SELECT COUNT(*) FROM tracks t WHERE t.artist_id = ar.id)"
    " END AS loose_track_count"
)

def _stream_info(field: str) -> str:
    """One field of what the indexer read of track ``t``'s audio stream."""
    return (
        f"(SELECT json_extract(stream_info, '$.{field}')"
        " FROM track_evidence WHERE track_id = t.id)"
    )


#: Track row plus the album and artist fields a track card carries, and the
#: codec, rate and depth of its file's audio. Requires the row source to alias
#: ``tracks`` as ``t``, ``albums`` as ``a`` and ``artists`` as ``ar``.
TRACK_COLUMNS = (
    "t.*, a.title as album_title, a.genre as album_genre,"
    " a.year as album_year, a.image_url as album_image_url,"
    " ar.name as artist_name,"
    f" {_stream_info('codec')} AS audio_codec,"
    f" {_stream_info('sample_rate')} AS source_rate,"
    f" {_stream_info('bits_per_sample')} AS source_bits"
)

_TRACK_TEXT_FIELDS = (
    _TextField("t.title"),
    _TextField(ALBUM_TITLE, "t.album_id IN (SELECT a.id FROM albums a WHERE {})"),
    _TextField("name", "t.artist_id IN (SELECT id FROM artists WHERE {})"),
)

#: Tests each album's genre once, rather than once for every track on it. The
#: plus keeps SQLite from finding the tracks album by album, a row read each.
_TRACK_GENRE = (
    "(t.album_id IS NOT NULL AND +t.album_id IN"
    " (SELECT ag.id FROM albums ag WHERE has_genre(ag.genre, ?)))"
)

KINDS: Dict[str, _KindQuery] = {
    "track": _KindQuery(
        columns=TRACK_COLUMNS,
        source=(
            "tracks t JOIN albums a ON t.album_id = a.id"
            " JOIN artists ar ON t.artist_id = ar.id"
        ),
        id_expr="t.id",
        ts_expr="t.last_updated",
        text_fields=_TRACK_TEXT_FIELDS,
        genre_predicate=_TRACK_GENRE,
        decade_predicate=f"{_decade_of('a')} = ?",
    ),
    "album": _KindQuery(
        columns="a.*, ar.name as artist_name",
        source="albums a JOIN artists ar ON a.artist_id = ar.id",
        id_expr="a.id",
        ts_expr="a.last_updated",
        text_fields=(
            _TextField(ALBUM_TITLE),
            # The loose-track group shows no artist, so its placeholder's
            # name finds nothing.
            _TextField("CASE WHEN a.id = 'unknown_album' THEN NULL ELSE ar.name END"),
        ),
        genre_predicate="has_genre(a.genre, ?)",
        decade_predicate=f"{_decade_of('a')} = ?",
    ),
    "artist": _KindQuery(
        columns=ARTIST_COLUMNS,
        source="artists ar",
        id_expr="ar.id",
        ts_expr="ar.last_updated",
        text_fields=(_TextField("ar.name"),),
        # An artist carries no genre of its own: theirs is their albums'.
        genre_predicate=(
            "ar.id IN (SELECT alg.artist_id FROM albums alg"
            " WHERE alg.artist_id IS NOT NULL AND has_genre(alg.genre, ?))"
        ),
        decade_predicate=(
            "EXISTS (SELECT 1 FROM albums ald"
            f" WHERE ald.artist_id = ar.id AND {_decade_of('ald')} = ?)"
        ),
    ),
    "playlist": _KindQuery(
        columns="p.*",
        source="playlists p",
        id_expr="p.id",
        ts_expr="p.last_updated",
        text_fields=(_TextField("p.name"), _TextField("p.description")),
        genre_predicate="has_genre(NULL, ?)",
        decade_predicate="NULL = ?",
    ),
}

#: The kinds as a listing of the whole library reads them. The cross join has
#: SQLite scan the tracks in an index holding all it needs: left to choose, it
#: starts from the artists and reads every track's row.
_LISTED_KINDS: Dict[str, _KindQuery] = {
    **KINDS,
    "track": replace(
        KINDS["track"],
        source=(
            "tracks t CROSS JOIN albums a ON t.album_id = a.id"
            " JOIN artists ar ON t.artist_id = ar.id"
        ),
    ),
}


def _letter_of(name: str) -> str:
    """SQL for the first character of the folded ``name``, itself SQL; empty
    where there is none. An ASCII letter or digit folds to itself in lower
    case, which spares most names the call to ``fold``."""
    return (
        f"CASE WHEN {name} GLOB '[0-9A-Za-z]*' THEN lower(substr({name}, 1, 1))"
        f" ELSE substr(fold({name}), 1, 1) END"
    )


@dataclass(frozen=True)
class _NamedListing:
    """A kind listed by name. The order and the letters indexing it are read
    from one description, so an index's offsets are the listing's own.

    ``name`` is SQL for what a row is sorted by, once folded; ``pinned`` for
    whether it is listed ahead of every name; ``listed`` for whether it is
    listed at all.
    """

    query: _KindQuery
    name: str
    pinned: str = "0"
    listed: str = "1"

    @property
    def order(self) -> str:
        return f"NOT ({self.pinned}), fold({self.name})"

    @property
    def letter(self) -> str:
        """SQL for the first character of what a row is sorted by, empty where
        there is none."""
        return f"CASE WHEN {self.pinned} THEN '' ELSE {_letter_of(self.name)} END"


_NAMED_LISTINGS: Dict[str, _NamedListing] = {
    "track": _NamedListing(_LISTED_KINDS["track"], "t.title"),
    # The loose-track group first while it holds any, then named albums.
    "album": _NamedListing(
        _LISTED_KINDS["album"],
        "a.title",
        pinned="a.id = 'unknown_album'",
        listed=LISTED_ALBUM,
    ),
    "artist": _NamedListing(_LISTED_KINDS["artist"], "ar.name"),
    "playlist": _NamedListing(_LISTED_KINDS["playlist"], "p.name"),
}


def _id_now(kind: str, id_sql: str) -> str:
    """SQL for the id the item of ``kind`` that ``id_sql`` names has now: the
    same id while the library holds it, else the one its alias leads to, as
    for an album regrouped since, else, for a favourite album a rebuild kept,
    that of the album holding most of the tracks it held. Neither is followed
    from a live id: an alias left behind by a regroup that was undone would
    lead elsewhere."""
    query = KINDS[kind]
    successors = [
        "(SELECT current_id FROM entity_id_alias"
        f" WHERE old_id = {id_sql} AND entity_type = '{kind}')"
    ]
    if kind == "album":
        successors.append(
            "(SELECT kt.album_id FROM favorite_album_members km"
            " JOIN tracks kt ON kt.id = km.track_id"
            # Singles & loose tracks cannot be a favourite.
            f" WHERE km.album_id = {id_sql} AND kt.album_id != 'unknown_album'"
            " GROUP BY kt.album_id ORDER BY COUNT(*) DESC, kt.album_id LIMIT 1)"
        )
    return (
        f"CASE WHEN EXISTS (SELECT 1 FROM {query.source}"
        f" WHERE {query.id_expr} = {id_sql}) THEN {id_sql}"
        f" ELSE COALESCE({', '.join(successors)}, {id_sql}) END"
    )


def _marked(kind: str) -> str:
    """One kind's favourites as ``(item_id, marked_at_ms)``, each under the id
    its item has now; where a regroup gathered two marks onto one item, the
    later stands."""
    return (
        f"SELECT {_id_now(kind, 'f.item_id')} AS item_id,"
        " MAX(f.marked_at_ms) AS marked_at_ms"
        f" FROM favorites f WHERE f.kind = '{kind}' GROUP BY 1"
    )


def _marking(kind: str) -> str:
    """SQL selecting the rows of ``favorites`` that mark the item of ``kind``
    whose id is now ``:id``."""
    return (
        f"favorites.kind = '{kind}'"
        f" AND {_id_now(kind, 'favorites.item_id')} = :id"
    )


#: Each kind narrowed to the listener's favourites the library holds, dated
#: by when they were marked, which every row carries as ``marked_at_ms``.
FAVORITE_KINDS: Dict[str, _KindQuery] = {
    kind: replace(
        query,
        columns=f"{query.columns}, fav.marked_at_ms AS marked_at_ms",
        source=(
            f"{query.source} JOIN ({_marked(kind)}) fav"
            f" ON fav.item_id = {query.id_expr}"
        ),
        ts_expr="fav.marked_at_ms",
    )
    for kind, query in KINDS.items()
}


@dataclass(frozen=True)
class _KeptFavourites:
    """The favourites a rebuild keeps: ``marks`` as ``(kind, item_id,
    marked_at_ms)`` and ``album_members`` as ``(album_id, track_id)`` rows of
    ``favorite_album_members``."""

    marks: List[Tuple[str, str, int]] = field(default_factory=list)
    album_members: List[Tuple[str, str]] = field(default_factory=list)


RECENT_KINDS = ("album", "track", "artist")


def folder_prefix(folder: str) -> str:
    """``folder`` as the start every path inside it shares.

    @note A root that already ends in the separator — ``/`` — keeps the one
        it has, or nothing would lie inside it.
    """
    return folder if folder.endswith("/") else folder + "/"


@dataclass(frozen=True)
class FolderSummary:
    """What a folder holds: its direct children counted, and every track
    beneath it however deep."""

    direct_folders: int
    direct_tracks: int
    direct_duration: int
    total_tracks: int


@dataclass(frozen=True)
class _FolderRange:
    """The tracks under a folder as a range of ``tracks.file_path``.

    A range rather than ``LIKE``, so a ``%`` or ``_`` in a folder name is
    literal and the index serves it: everything under ``/a/`` sorts after
    ``/a/`` and before ``/a0``, ``0`` being the character after ``/``.
    ``tail_start`` is where a path's part below the folder begins, counted
    from 1 in characters as ``substr`` counts them.
    """

    lo: str
    hi: str
    tail_start: int

    @classmethod
    def of(cls, folder: str) -> "_FolderRange":
        prefix = folder_prefix(folder)
        return cls(lo=prefix, hi=prefix[:-1] + "0", tail_start=len(prefix) + 1)

    def params(self, **extra: Any) -> Dict[str, Any]:
        return {"lo": self.lo, "hi": self.hi, "tail_start": self.tail_start, **extra}


@lru_cache(maxsize=4096)
def _name_order(name: str) -> Tuple[str, str]:
    """How a folder listing orders a name: regardless of case, then as is.
    Cached, since a walk meets each folder's name once per track in it."""
    return fold_for_match(name), name


def _listing_order(rest: str) -> Tuple[Tuple[int, str, str], ...]:
    """Where a path below a folder comes as the folder listings show it,
    read down through its subfolders: each folder's subfolders before its own
    tracks, both by name regardless of case."""
    *folders, name = rest.split("/")
    return (
        *((0, *_name_order(part)) for part in folders),
        (1, *_name_order(name)),
    )


#: A folder holding at most this many tracks is ordered in one go; a larger
#: one is walked a subfolder at a time, so a walk that stops at its limit
#: reads about that many tracks rather than the whole of a large library.
_ORDERED_IN_ONE = 2000


#: How many of a folder's own tracks are read for their formats. Each costs its
#: row and its evidence, about a millisecond from an SD card, so a larger folder
#: is judged by a sample.
FORMAT_TRACKS_READ = 20

#: How long a page of folders may go on reading formats. Its length is the
#: caller's choice and the disk's speed unknown, while the page has to arrive.
FORMAT_READ_S = 1.0


def _below(match: Optional[str] = None) -> str:
    """Each track under the folder, as its path below it, and whether
    ``match`` — a clause over ``t``, its album ``a`` and its artist ``ar`` —
    keeps it. Without one, every track is kept and no tags are read."""
    tags = (
        " LEFT JOIN albums a ON t.album_id = a.id"
        " LEFT JOIN artists ar ON t.artist_id = ar.id"
        if match
        else ""
    )
    return f"""
    below AS (
        SELECT substr(t.file_path, :tail_start) AS rest, t.file_path AS path,
               t.duration AS duration, ({match or 1}) AS matched
        FROM tracks t{tags}
        WHERE t.file_path > :lo AND t.file_path < :hi
    )"""


#: Each track inside a subfolder, by that subfolder's name and its path
#: below it.
_NESTED = """
    nested AS (
        SELECT substr(rest, 1, instr(rest, '/') - 1) AS name,
               substr(rest, instr(rest, '/') + 1) AS deeper, duration, matched
        FROM below WHERE instr(rest, '/') > 0
    )"""

#: What a folder's search reads of each track: its tags, and its path within
#: its music source, so a folder found by name keeps everything in it.
_FOLDER_TEXT_FIELDS = (
    *_TRACK_TEXT_FIELDS,
    _TextField("substr(t.file_path, :root_start)"),
)


def _named(clause: str, params: Sequence[Any]) -> Tuple[str, Dict[str, Any]]:
    """``clause`` with its ``?`` placeholders named, for a statement that
    names its own: sqlite3 binds one style per statement."""
    head, *tails = clause.split("?")
    named = head + "".join(f":p{index}{tail}" for index, tail in enumerate(tails))
    return named, {f"p{index}": value for index, value in enumerate(params)}


#: Each track under the folder that shows a cover, the album's before its own.
_COVERS = """
    covers AS (
        SELECT substr(t.file_path, :tail_start) AS rest, t.file_path AS path,
               CASE WHEN NULLIF(a.image_url, '') IS NOT NULL
                    THEN 'album' ELSE 'track' END AS kind,
               COALESCE(NULLIF(a.image_url, ''), NULLIF(t.image_url, ''))
                   AS image
        FROM tracks t JOIN albums a ON t.album_id = a.id
        WHERE t.file_path > :lo AND t.file_path < :hi
    )"""


def _summary_columns(rest: str) -> str:
    """A :class:`FolderSummary` as aggregates over ``rest``, each track's path
    below the folder summarised."""
    direct = f"instr({rest}, '/') = 0"
    return f"""
        COUNT(*) AS total_tracks,
        COALESCE(SUM({direct}), 0) AS direct_tracks,
        COALESCE(SUM(CASE WHEN {direct} THEN duration END), 0)
            AS direct_duration,
        COUNT(DISTINCT CASE WHEN NOT {direct}
            THEN substr({rest}, 1, instr({rest}, '/') - 1) END)
            AS direct_folders"""


def _summary_of(row: sqlite3.Row) -> FolderSummary:
    return FolderSummary(
        direct_folders=row["direct_folders"],
        direct_tracks=row["direct_tracks"],
        direct_duration=row["direct_duration"],
        total_tracks=row["total_tracks"],
    )


#: Well under the most variables SQLite takes in one statement.
_IDS_PER_STATEMENT = 900


def _rows_by_id(
    cursor: sqlite3.Cursor, columns: str, source: str, id_expr: str, ids: Sequence[str]
) -> Dict[str, Dict]:
    """``columns`` of the rows of ``source`` with one of ``ids``, by id. An id
    whose row has gone is left out."""
    rows: Dict[str, Dict] = {}
    for start in range(0, len(ids), _IDS_PER_STATEMENT):
        some = ids[start : start + _IDS_PER_STATEMENT]
        placeholders = ",".join("?" for _ in some)
        cursor.execute(
            f"SELECT {columns} FROM {source} WHERE {id_expr} IN ({placeholders})", some
        )
        rows.update((row["id"], dict(row)) for row in cursor.fetchall())
    return rows


def _rows_of_kind(
    cursor: sqlite3.Cursor, query: _KindQuery, ids: Sequence[str]
) -> Dict[str, Dict]:
    """The full rows ``query`` selects for ``ids``, by id."""
    return _rows_by_id(cursor, query.columns, query.source, query.id_expr, ids)


def _materialised(
    cursor: sqlite3.Cursor,
    page: List[Tuple[str, str]],
    queries: Dict[str, _KindQuery] = KINDS,
) -> List[Tuple[str, Dict]]:
    """The full rows behind a page of ``(kind, id)``, in the page's order, one
    query per kind, as ``queries`` select them. An id whose row has gone since
    the page was cut is left out."""
    rows = {
        kind: _rows_of_kind(cursor, queries[kind], [id for k, id in page if k == kind])
        for kind in dict.fromkeys(kind for kind, _ in page)
    }
    return [(kind, rows[kind][id]) for kind, id in page if id in rows[kind]]


#: Every track whose file has an arrival date.
_ARRIVED_TRACKS = (
    "tracks t JOIN library_file lf ON lf.file_id = COALESCE(t.cue_file_id, t.id)"
)

#: Every track with the date its file arrived. Shared by the kinds, since the
#: dates of all of them come from the same pass over the library.
_ARRIVALS = f"""
    arrivals AS MATERIALIZED (
        SELECT t.id, t.title, t.album_id, t.artist_id, lf.first_indexed AS added
        FROM {_ARRIVED_TRACKS}
    )"""

#: Each kind as Recently Added selects it. An artist is narrowed by the albums
#: its listed tracks are on: a compilation's performers need not be its album artist.
_RECENT_QUERIES: Dict[str, _KindQuery] = {
    "album": replace(
        KINDS["album"],
        source=(
            "(SELECT album_id, MAX(added) AS added FROM arrivals"
            " WHERE album_id != 'unknown_album' GROUP BY album_id) newest"
            " JOIN albums a ON a.id = newest.album_id"
            " JOIN artists ar ON a.artist_id = ar.id"
        ),
        ts_expr="newest.added",
    ),
    "track": replace(
        KINDS["track"],
        source=(
            "arrivals t JOIN albums a ON t.album_id = a.id"
            " JOIN artists ar ON t.artist_id = ar.id"
        ),
        ts_expr="t.added",
    ),
    "artist": replace(
        KINDS["artist"],
        source=(
            "(SELECT artist_id, MAX(added) AS added FROM arrivals"
            " WHERE artist_id != 'unknown_artist' GROUP BY artist_id) newest"
            " JOIN artists ar ON ar.id = newest.artist_id"
        ),
        ts_expr="newest.added",
        genre_predicate=(
            "ar.id IN (SELECT tg.artist_id FROM arrivals tg"
            f" WHERE tg.artist_id IS NOT NULL AND {_TRACK_GENRE.replace('t.', 'tg.')})"
        ),
        decade_predicate=(
            "ar.id IN (SELECT td.artist_id FROM arrivals td"
            " JOIN albums ad ON ad.id = td.album_id"
            f" WHERE td.artist_id IS NOT NULL AND {_decade_of('ad')} = ?)"
        ),
    ),
}


#: Rows there are only while Recently Added lists something of the kind.
#: Undated and ungrouped, unlike :data:`_RECENT_QUERIES`, so the first is enough.
_RECENT_PRESENCE: Dict[str, str] = {
    "album": (
        f"{_ARRIVED_TRACKS} JOIN albums a ON a.id = t.album_id"
        " JOIN artists ar ON ar.id = a.artist_id"
        " WHERE t.album_id != 'unknown_album'"
    ),
    "track": (
        f"{_ARRIVED_TRACKS} JOIN albums a ON a.id = t.album_id"
        " JOIN artists ar ON ar.id = t.artist_id"
    ),
    "artist": (
        f"{_ARRIVED_TRACKS} JOIN artists ar ON ar.id = t.artist_id"
        " WHERE t.artist_id != 'unknown_artist'"
    ),
}


def _image_id(image_url: str) -> str:
    return image_url[: -len(".jpg")] if image_url.endswith(".jpg") else image_url


@dataclass(frozen=True)
class ListingFilter:
    """What a browse asked a listing to narrow to.

    Stated in this layer's own terms rather than the SDK's, so the query layer
    stays a query layer and the module translates once. Genre values are match
    forms (see :func:`split_genres`); decades are their first years, any of
    which a row's album may have come out in.
    """

    text: str = ""
    genre_any: Tuple[str, ...] = ()
    genre_all: Tuple[str, ...] = ()
    genre_none: Tuple[str, ...] = ()
    decades: Tuple[int, ...] = ()

    @property
    def narrows(self) -> bool:
        return self != ListingFilter()


class LocalFilesInputModuleDb:
    """
    Database manager specifically for the LocalFilesInputModule.
    Handles read-only operations for browsing and retrieving music.
    """

    def __init__(self, config: LocalFilesConfig):
        self.db_path = Path(config.db_path).expanduser().resolve()
        self.artwork_path = Path(config.artwork_path).expanduser().resolve()
        self.db_state = None
        self._connections = KeptConnections(self._open)

    def purge_all(self):
        """Wipe everything derived from the library so the index is rebuilt
        from scratch, preserving finished CLAP audio embeddings and the
        listener's favourite tracks, albums and artists.

        An audio embedding depends only on the file's bytes and the model,
        and track IDs are stable path hashes — so finished blobs are stashed
        in ``embedding_snapshot`` before the tables are cleared, and the
        embedder re-attaches them to re-indexed tracks instead of re-running
        the audio model (see ``AsyncEmbedderDb.restore_snapshot``). If the
        selective wipe fails (foreign schema, undroppable vec tables) the DB
        file is removed instead — correct, just recomputes the embeddings.

        Favourites are kept whichever way the DB is cleared, each under the
        id the rescan will give its item, since the aliases leading from older
        ids go with the index: a track's is the hash of its file's path. An
        album's cannot be told before the rescan, so the tracks it holds are
        kept with it, and the album holding most of them is the favourite.

        Used by the "Rebuild library" one-shot. Call before
        any worker opens the DB (i.e. early in setup), so nothing recreates
        the tables mid-purge.
        """
        kept = self._favorites_to_keep()
        if not self._clear_database_keeping_embeddings(kept):
            self._purge_database()
            self._restore_favorites(kept)
        self._purge_artwork()

    def _favorites_to_keep(self) -> _KeptFavourites:
        """The favourites a rebuild keeps; none where the DB holds none or
        cannot be read."""
        if not self.db_path.exists():
            return _KeptFavourites()
        try:
            conn = self._get_connection()
            try:
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master"
                    " WHERE type = 'table' AND name = 'favorites'"
                ).fetchone():
                    return _KeptFavourites()
                # A rebuild armed before an upgrade runs ahead of init_db.
                conn.execute(FAVORITE_ALBUM_MEMBERS_DDL)
                has_segments = any(
                    col[1] == "cue_segment" for col in conn.execute("PRAGMA table_info(tracks)")
                )
                segment_column = "t.cue_segment" if has_segments else "NULL"
                # A renamed file keeps the id its first path gave it.
                marks = [
                    ("track", _rebuilt_track_id(path, segment) if path else item_id, at_ms)
                    for item_id, path, segment, at_ms in conn.execute(
                        f"SELECT fav.item_id, t.file_path, {segment_column}, fav.marked_at_ms"
                        f" FROM ({_marked('track')}) fav"
                        " LEFT JOIN tracks t ON t.id = fav.item_id"
                    )
                ]
                marks += [
                    (kind, item_id, marked_at_ms)
                    for kind in ("album", "artist")
                    for item_id, marked_at_ms in conn.execute(_marked(kind))
                ]
                return _KeptFavourites(
                    marks,
                    [
                        member
                        for kind, album_id, _ in marks
                        if kind == "album"
                        for member in self._kept_album_members(conn, album_id, segment_column)
                    ],
                )
            finally:
                conn.close()
        except sqlite3.Error as e:
            logger.warning(f"Favourites could not be read for the rebuild: {e}")
            return _KeptFavourites()

    @staticmethod
    def _kept_album_members(
        conn: sqlite3.Connection, album_id: str, segment_column: str
    ) -> List[Tuple[str, str]]:
        """The tracks an album holds, under the ids the rescan gives their
        files; for one the library no longer holds, those a rebuild kept."""
        paths = conn.execute(
            f"SELECT file_path, {segment_column} FROM tracks t WHERE album_id = ?", (album_id,)
        ).fetchall()
        if paths:
            return [(album_id, _rebuilt_track_id(path, segment)) for path, segment in paths]
        return [
            (album_id, track_id)
            for (track_id,) in conn.execute(
                "SELECT track_id FROM favorite_album_members WHERE album_id = ?",
                (album_id,),
            )
        ]

    def _restore_favorites(self, kept: _KeptFavourites) -> None:
        """Put the kept favourites into the DB that replaced a removed file."""
        if not kept.marks:
            return
        try:
            conn = self._get_connection()
            try:
                self._write_favorites(conn, kept)
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as e:
            logger.error(f"{len(kept.marks)} favourite(s) lost in the rebuild: {e}")

    @staticmethod
    def _write_favorites(conn: sqlite3.Connection, kept: _KeptFavourites) -> None:
        conn.execute(FAVORITES_DDL)
        conn.execute(FAVORITE_ALBUM_MEMBERS_DDL)
        conn.executemany(
            "INSERT INTO favorites (kind, item_id, marked_at_ms) VALUES (?, ?, ?)"
            # A removed file's mark meets the one on a file renamed into its path.
            " ON CONFLICT (kind, item_id)"
            " DO UPDATE SET marked_at_ms = MAX(marked_at_ms, excluded.marked_at_ms)",
            kept.marks,
        )
        conn.executemany(
            "INSERT INTO favorite_album_members (album_id, track_id) VALUES (?, ?)",
            kept.album_members,
        )

    def _clear_database_keeping_embeddings(self, kept: _KeptFavourites) -> bool:
        """Snapshot audio embeddings, empty every other table, and put the
        ``kept`` favourites back. Returns False when the DB can't be cleared
        in place (caller falls back to deleting the file)."""
        if not self.db_path.exists():
            logger.info("No existing database to purge.")
            return True
        try:
            conn = self._get_connection()
            try:
                self._drop_vec_tables(conn)
                ensure_embedding_snapshot(conn)
                if "cue_segment" not in {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}:
                    conn.execute("ALTER TABLE tracks ADD COLUMN cue_segment TEXT")
                conn.execute(STASH_AUDIO_EMBEDDINGS)
                tables = conn.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type = 'table'
                      AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'
                      AND name NOT LIKE 'vec\\_%' ESCAPE '\\'
                      AND name != 'embedding_snapshot'
                    """
                ).fetchall()
                for (table,) in tables:
                    conn.execute(f'DELETE FROM "{table}"')
                self._write_favorites(conn, kept)
                conn.commit()
                snapshot = conn.execute(
                    "SELECT COUNT(*) FROM embedding_snapshot"
                ).fetchone()[0]
            finally:
                conn.close()
        except Exception as e:
            logger.warning(
                f"In-place purge failed ({e}); removing the database file "
                "instead (embeddings will be recomputed)."
            )
            return False
        logger.info(
            f"Database cleared for rebuild; {snapshot} audio embedding(s) "
            "snapshotted for reuse."
        )
        return True

    def _drop_vec_tables(self, conn: sqlite3.Connection) -> None:
        """Drop the sqlite-vec virtual tables (schema init recreates them
        empty). Track vectors are re-derived from the snapshotted blobs, and
        text/aggregate vectors are recomputed, so a clean slate here also
        sheds rows for entities that no longer exist."""
        vec_tables = [
            row[0]
            for row in conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table'
                  AND name LIKE 'vec\\_%' ESCAPE '\\'
                  AND sql LIKE 'CREATE VIRTUAL TABLE%'
                """
            ).fetchall()
        ]
        if not vec_tables:
            return
        import sqlite_vec

        conn.enable_load_extension(True)
        try:
            conn.load_extension(sqlite_vec.loadable_path())
        finally:
            conn.enable_load_extension(False)
        for table in vec_tables:
            conn.execute(f'DROP TABLE "{table}"')

    def _purge_database(self):
        """Remove the database file and its WAL/-shm sidecars."""
        removed = False
        for sidecar in ("", "-wal", "-shm"):
            path = (
                self.db_path
                if not sidecar
                else self.db_path.with_name(self.db_path.name + sidecar)
            )
            if path.exists():
                try:
                    path.unlink()
                    removed = True
                    logger.info(f"Removed {path}")
                except OSError as e:
                    logger.error(f"Failed to remove {path}: {e}")
        if removed:
            self._connections.renew()
        else:
            logger.info("No existing database to purge.")

    def _purge_artwork(self):
        """Purge the artwork directory by removing all files and folders."""
        if self.artwork_path.exists() and self.artwork_path.is_dir():
            try:
                shutil.rmtree(self.artwork_path)
                logger.info(f"Artwork directory purged: {self.artwork_path}")
            except OSError as e:
                logger.error(f"Failed to purge artwork directory: {e}")
        else:
            logger.info("No existing artwork directory to purge.")

    def _get_connection(self) -> sqlite3.Connection:
        """This thread's connection, lent until the caller closes it, which
        leaves it holding nothing (see :class:`KeptConnections`)."""
        return self._connections.lend()

    def _open(self, factory: type[sqlite3.Connection]) -> sqlite3.Connection:
        """A connection to the library with the row factory and functions
        every query here relies on."""
        conn = sqlite3.connect(self.db_path, timeout=5.0, factory=factory)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        # Playlists and play history are written here, and no scan can write them again.
        conn.execute("PRAGMA synchronous=FULL")
        conn.create_function("fold", 1, _sql_fold, deterministic=True)
        conn.create_function("has_genre", 2, _sql_has_genre, deterministic=True)
        return conn

    def _is_database_functional(self) -> Dict[str, Any]:
        """
        Check if the database exists and is properly structured.

        Returns:
            A dictionary with status information:
            {
                'exists': bool - Whether the database file exists
                'can_connect': bool - Whether we can connect to the database
                'has_tables': bool - Whether essential tables exist
                'functional': bool - Whether the database is fully functional
                'missing_tables': List[str] - List of essential tables that are missing (if any)
                'error': str - Error message (if any)
            }
        """
        result = {
            "exists": False,
            "can_connect": False,
            "has_tables": False,
            "functional": False,
            "missing_tables": [],
            "error": None,
        }

        # Check if database file exists
        if not os.path.isfile(self.db_path):
            result["error"] = f"Database file not found: {self.db_path}"
            return result

        result["exists"] = True

        # Check database connection
        try:
            conn = self._get_connection()
            result["can_connect"] = True
        except sqlite3.Error as e:
            result["error"] = f"Cannot connect to database: {str(e)}"
            return result

        # Check essential tables
        try:
            cursor = conn.cursor()

            # List of essential tables that should be present
            essential_tables = [
                "tracks",
                "albums",
                "artists",
                "playlists",
                "playlist_tracks",
            ]

            # Get list of tables in the database
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            existing_tables = {row["name"] for row in cursor.fetchall()}

            # Check if all essential tables exist
            for table in essential_tables:
                if table not in existing_tables:
                    result["missing_tables"].append(table)

            if not result["missing_tables"]:
                result["has_tables"] = True
            else:
                result["error"] = (
                    f"Missing tables: {', '.join(result['missing_tables'])}"
                )
        except sqlite3.Error as e:
            result["error"] = f"Error checking tables: {str(e)}"
            return result
        finally:
            conn.close()

        # Database is functional if it exists, can connect, and has all essential tables
        result["functional"] = (
            result["exists"] and result["can_connect"] and result["has_tables"]
        )

        return result

    def is_good(self) -> bool:
        """
        Check if the database is functional.
        Returns True if the database is functional, False otherwise.
        """
        if not os.path.isfile(self.db_path):
            self.db_state = None
            return False

        if not self.db_state or not self.db_state.get("functional", False):
            self.db_state = self._is_database_functional()

        return self.db_state.get("functional", False)

    def get_track_by_id(self, track_id: str) -> Optional[Dict]:
        """Get track information by ID"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT {TRACK_COLUMNS}
                FROM tracks t
                LEFT JOIN albums a ON t.album_id = a.id
                LEFT JOIN artists ar ON t.artist_id = ar.id
                WHERE t.id = ?
            """,
                (track_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_cue_image(self, file_id: str) -> Optional[Dict]:
        """The shared file behind a CUE, with a PCM envelope for audio-only BINs."""
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT t.file_path, t.file_size, t.cue_segment FROM library_file f "
                "JOIN tracks t ON t.file_path = f.current_path AND t.cue_file_id = f.file_id "
                "WHERE f.file_id = ? AND t.cue_segment IS NOT NULL",
                (file_id,),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return None
        path, size, _ = rows[0]
        if path.lower().endswith((".flac", ".wav", ".wave")):
            return {"file_path": path}
        if not path.lower().endswith(".bin"):
            return None
        # Never expose the data sectors or skipped gaps of a mixed-mode image.
        end = 0
        for segment in sorted((CueSegment.decode(r[2]) for r in rows), key=lambda s: s.start):
            if segment.start != end:
                return None
            end = segment.end
        disc = CueSegment(0, end, 44100, 2, "int16")
        if disc.data_size != size or size > 0xffffffff - 36:
            return None
        return {"file_path": path, "cue_segment": disc.encode()}

    def get_root_signature(self, root: str) -> Optional[str]:
        """The mount identity the indexer recorded for a music root, or None.
        Lets the playback path tell an unmounted static share (identity
        changed) from a genuinely missing file."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT value FROM indexer_state WHERE key = ?",
                (f"root_signature:{root}",),
            )
            row = cursor.fetchone()
            return row[0] if row and row[0] else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def acoustid_refusal(self) -> Optional[AcoustIdRefusal]:
        """Why AcoustID has turned the enricher's lookups away, if it has."""
        return refusal_on_record(self._enricher_state(ACOUSTID_REFUSAL_KEY))

    def musicbrainz_copy(self) -> Optional[CopyStatus]:
        """How the local copy of MusicBrainz stands, None without a use for it."""
        return status_on_record(self._enricher_state(MUSICBRAINZ_COPY_KEY))

    def _enricher_state(self, key: str) -> Optional[str]:
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT value FROM enricher_state WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def held_removal_counts(self) -> Dict[str, int]:
        """How many tracks the indexer keeps under each music root although
        their files are missing, as the root reported most of its music
        missing at once."""
        conn = self._get_connection()
        try:
            return dict(
                conn.execute("SELECT root, COUNT(*) FROM held_removals GROUP BY root")
            )
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def get_tracks_by_ids(self, track_ids: Sequence[str]) -> List[Dict]:
        """Get track information by IDs, preserving the order of track_ids."""
        if not track_ids:
            return []

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            rows_by_id = _rows_by_id(
                cursor,
                TRACK_COLUMNS,
                "tracks t LEFT JOIN albums a ON t.album_id = a.id"
                " LEFT JOIN artists ar ON t.artist_id = ar.id",
                "t.id",
                track_ids,
            )
            return [rows_by_id[tid] for tid in track_ids if tid in rows_by_id]
        finally:
            conn.close()

    def get_albums_by_ids(self, album_ids: Sequence[str]) -> List[Dict]:
        """Get album information by IDs, preserving the order of album_ids."""
        if not album_ids:
            return []

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            placeholders = ", ".join("?" for _ in album_ids)
            cursor.execute(
                f"""
                SELECT a.*, ar.name as artist_name
                FROM albums a
                LEFT JOIN artists ar ON a.artist_id = ar.id
                WHERE a.id IN ({placeholders})
                """,
                album_ids,
            )
            rows_by_id = {row["id"]: dict(row) for row in cursor.fetchall()}
            return [rows_by_id[aid] for aid in album_ids if aid in rows_by_id]
        finally:
            conn.close()

    def get_artists_by_ids(self, artist_ids: List[str]) -> List[Dict]:
        """Get artist information by IDs, preserving the order of artist_ids."""
        if not artist_ids:
            return []

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            placeholders = ", ".join("?" for _ in artist_ids)
            cursor.execute(
                f"SELECT {ARTIST_COLUMNS} FROM artists ar"
                f" WHERE ar.id IN ({placeholders})",
                artist_ids,
            )
            rows_by_id = {row["id"]: dict(row) for row in cursor.fetchall()}
            return [rows_by_id[aid] for aid in artist_ids if aid in rows_by_id]
        finally:
            conn.close()

    def get_playlists_by_ids(self, playlist_ids: List[str]) -> List[Dict]:
        """Get playlist information by IDs, preserving the order of playlist_ids."""
        if not playlist_ids:
            return []

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            placeholders = ", ".join("?" for _ in playlist_ids)
            cursor.execute(
                f"SELECT * FROM playlists WHERE id IN ({placeholders})",
                playlist_ids,
            )
            rows_by_id = {row["id"]: dict(row) for row in cursor.fetchall()}
            return [rows_by_id[pid] for pid in playlist_ids if pid in rows_by_id]
        finally:
            conn.close()

    def current_cover_of(
        self, entity_type: str, entity_id: str
    ) -> Optional[Tuple[str, str]]:
        """``(kind, image id)`` of the cover an album or track shows now, for
        a link kept from before it changed: a regrouped album's new one, a
        track's own or else its album's."""
        conn = self._get_connection()
        try:
            if entity_type == "album":
                row = conn.execute(
                    "SELECT image_url FROM albums WHERE id = ?",
                    (self._current_id(conn, "album", entity_id),),
                ).fetchone()
                return ("album", _image_id(row[0])) if row and row[0] else None
            row = conn.execute(
                "SELECT t.image_url, a.image_url FROM tracks t "
                "LEFT JOIN albums a ON a.id = t.album_id WHERE t.id = ?",
                (entity_id,),
            ).fetchone()
            if row is None:
                return None
            own, album = row
            if own:
                return "track", _image_id(own)
            return ("album", _image_id(album)) if album else None
        finally:
            conn.close()

    def get_album_by_id(self, album_id: str) -> Optional[Dict]:
        """Get album information by ID"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT a.*, ar.name as artist_name
                FROM albums a
                LEFT JOIN artists ar ON a.artist_id = ar.id
                WHERE a.id = ?
            """,
                (album_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_artist_by_id(self, artist_id: str) -> Optional[Dict]:
        """Get artist information by ID"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT {ARTIST_COLUMNS} FROM artists ar WHERE ar.id = ?",
                (artist_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _matchable(expression: str, folded_query: str) -> str:
        """``expression`` as SQL that a word of ``folded_query`` can be LIKEd
        against, calling ``fold()`` only for values that need it.

        In UTF-8 a byte per character means ASCII. SQLite LIKE already ignores
        ASCII case, and a word cannot span punctuation. The "_" wildcard can
        span folded whitespace, so a query holding one folds every value.
        """
        if "_" in folded_query:
            return f"fold({expression})"
        return (
            f"(CASE WHEN length({expression}) = length(CAST({expression} AS BLOB))"
            f" THEN {expression} ELSE fold({expression}) END)"
        )

    @classmethod
    def _token_where(cls, query: str, fields: Tuple[_TextField, ...]) -> Tuple[str, List[str]]:
        """WHERE clause requiring every folded query token to match at least
        one of ``fields``.

        Per-token matching lets a query span fields — "come together beatles"
        is title + artist, which a single whole-query LIKE can never match.
        A single-token query behaves exactly like the old whole-string scan."""
        folded = fold_for_match(query)
        # Longer words first, so a common short one rarely drives the scan.
        tokens = sorted(dict.fromkeys(folded.split()), key=len, reverse=True)
        if not tokens:
            # Preserve the old empty-query behavior: match everything.
            return "1=1", []
        tests = [
            field.within.format(f"{cls._matchable(field.expression, folded)} LIKE ?")
            for field in fields
        ]
        clause = " AND ".join(
            "(" + " OR ".join(tests) + ")"
            for _ in tokens
        )
        params = [f"%{t}%" for t in tokens for _ in fields]
        return clause, params

    @staticmethod
    def _genre_where(filter: ListingFilter, predicate: str) -> Tuple[str, List[str]]:
        """WHERE clause for the genre part of ``filter``.

        ``predicate`` is a SQL fragment holding one ``?`` that tests a single
        genre against the row — ``has_genre(a.genre, ?)`` for a listing that
        joins albums, an EXISTS over albums for one that does not."""
        clauses: List[str] = []
        params: List[str] = []
        if filter.genre_any:
            clauses.append(
                "(" + " OR ".join(predicate for _ in filter.genre_any) + ")"
            )
            params.extend(filter.genre_any)
        for genre in filter.genre_all:
            clauses.append(predicate)
            params.append(genre)
        if filter.genre_none:
            clauses.append(
                "NOT (" + " OR ".join(predicate for _ in filter.genre_none) + ")"
            )
            params.extend(filter.genre_none)
        if not clauses:
            return "1=1", []
        return " AND ".join(clauses), params

    @classmethod
    def _listing_where(
        cls,
        filter: ListingFilter,
        text_fields: Tuple[_TextField, ...],
        genre_predicate: str,
        decade_predicate: str,
    ) -> Tuple[str, List[Any]]:
        """WHERE clause narrowing a listing to ``filter``: every constraint
        must hold, which is what makes a filtered listing's COUNT the same
        query as its page."""
        text_clause, params = cls._token_where(filter.text, text_fields)
        genre_clause, genre_params = cls._genre_where(filter, genre_predicate)
        decade_clause = (
            "(" + " OR ".join(decade_predicate for _ in filter.decades) + ")"
            if filter.decades
            else "1=1"
        )
        return (
            f"({text_clause}) AND ({genre_clause}) AND ({decade_clause})",
            params + genre_params + list(filter.decades),
        )

    @classmethod
    def _folder_match(
        cls, filter: Optional[ListingFilter], root: str
    ) -> Tuple[Optional[str], Dict[str, Any]]:
        """``filter`` as a match for :func:`_below`, with its parameters; None
        where it keeps every track. A folder's text is matched against paths
        below ``root``, the music source the folder is in."""
        if filter is None or not filter.narrows:
            return None, {}
        where, params = cls._listing_where(
            filter,
            _FOLDER_TEXT_FIELDS,
            KINDS["track"].genre_predicate,
            KINDS["track"].decade_predicate,
        )
        match, named = _named(where, params)
        return match, {**named, "root_start": len(folder_prefix(root)) + 1}

    def list_album_genres(
        self,
        offset: int = 0,
        limit: int = 50,
        q: str = "",
        folder: Optional[str] = None,
    ) -> Tuple[List[Tuple[str, str, int]], int]:
        """The library's own genre vocabulary: (match form, display name, album
        count), most albums first. Only albums with a track under ``folder``,
        where one is given.

        Uncurated by design — the values are the user's tags, so ``Electro`` and
        ``Electronic`` stay two entries. The display name is the spelling most
        albums use."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            if folder is None:
                cursor.execute(
                    "SELECT genre FROM albums WHERE genre IS NOT NULL AND genre != ''"
                )
            else:
                cursor.execute(
                    "SELECT a.genre AS genre FROM albums a"
                    " WHERE a.genre IS NOT NULL AND a.genre != ''"
                    " AND a.id IN (SELECT t.album_id FROM tracks t"
                    " WHERE t.file_path > :lo AND t.file_path < :hi)",
                    _FolderRange.of(folder).params(),
                )
            counts: Dict[str, int] = {}
            spellings: Dict[str, Dict[str, int]] = {}
            for row in cursor.fetchall():
                raw_parts = _GENRE_SPLIT_RE.split(row["genre"])
                for raw in raw_parts:
                    folded = fold_for_match(raw)
                    if not folded:
                        continue
                    counts[folded] = counts.get(folded, 0) + 1
                    seen = spellings.setdefault(folded, {})
                    display = raw.strip()
                    seen[display] = seen.get(display, 0) + 1
        finally:
            conn.close()

        needle = fold_for_match(q)
        values = [
            (folded, max(spellings[folded].items(), key=lambda kv: kv[1])[0], count)
            for folded, count in counts.items()
            if not needle or needle in folded
        ]
        values.sort(key=lambda value: (-value[2], value[0]))
        return values[offset : offset + limit], len(values)

    def list_album_decades(self) -> List[Tuple[int, int]]:
        """The decades the library's albums first came out in, as (first year,
        album count), oldest first; albums without a plausible year are left out."""
        decade = _decade_of("a")
        conn = self._get_connection()
        try:
            rows = conn.execute(
                f"SELECT {decade} AS decade, COUNT(*) AS albums FROM albums a"
                f" WHERE {LISTED_ALBUM} AND {decade} IS NOT NULL"
                " GROUP BY decade ORDER BY decade"
            ).fetchall()
        finally:
            conn.close()
        return [(row["decade"], row["albums"]) for row in rows]

    def search_tracks(
        self, query: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Count and page the matching keys before loading any track cards."""
        where, params = self._token_where(query, KINDS["track"].text_fields)
        conn = self._get_connection()
        try:
            # Share one scan between the count and the page. The left join
            # preserves the total even when the offset is past the last hit.
            rows = conn.execute(
                f"""
                WITH hits AS MATERIALIZED (
                    SELECT t.rowid AS rid, t.title, t.id
                    FROM {_LISTED_KINDS["track"].source}
                    WHERE {where}
                ), page AS (
                    SELECT rid FROM hits ORDER BY title, id LIMIT ? OFFSET ?
                )
                SELECT totals.hit_count, {TRACK_COLUMNS}
                FROM (SELECT COUNT(*) AS hit_count FROM hits) totals
                LEFT JOIN page ON true
                LEFT JOIN tracks t ON t.rowid = page.rid
                LEFT JOIN albums a ON a.id = t.album_id
                LEFT JOIN artists ar ON ar.id = t.artist_id
                ORDER BY t.title, t.id
                """,
                (*params, limit, offset),
            ).fetchall()
            tracks = [dict(row) for row in rows if row["id"] is not None]
            for track in tracks:
                del track["hit_count"]
            return tracks, rows[0]["hit_count"]
        finally:
            conn.close()

    def search_albums(
        self, query: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Search albums by query (every token must match title/artist)"""
        where, params = self._token_where(query, KINDS["album"].text_fields)
        where = f"({where}) AND {LISTED_ALBUM}"
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Get total count
            cursor.execute(
                f"""
                SELECT COUNT(*) as count FROM albums a
                JOIN artists ar ON a.artist_id = ar.id
                WHERE {where}
            """,
                params,
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                f"""
                SELECT a.*, ar.name as artist_name
                FROM albums a
                JOIN artists ar ON a.artist_id = ar.id
                WHERE {where}
                ORDER BY fold({ALBUM_TITLE}), a.id
                LIMIT ? OFFSET ?
            """,
                (*params, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def search_artists(
        self, query: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Search artists by query"""
        where, params = self._token_where(query, (_TextField("name"),))
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Get total count
            cursor.execute(
                f"SELECT COUNT(*) as count FROM artists WHERE {where}",
                params,
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                f"""
                SELECT {ARTIST_COLUMNS} FROM artists ar
                WHERE {where}
                ORDER BY name
                LIMIT ? OFFSET ?
            """,
                (*params, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def list_kind(
        self,
        kind: str,
        offset: int = 0,
        limit: int = 50,
        filter: Optional[ListingFilter] = None,
        *,
        alphabetical: bool = False,
    ) -> Tuple[List[Dict], int]:
        """A filtered kind, newest updated first unless alphabetical is requested."""
        if alphabetical:
            named = _NAMED_LISTINGS[kind]
            return self._list_kind(
                named.query, offset, limit, filter, named.order, named.listed
            )
        query = _LISTED_KINDS[kind]
        return self._list_kind(query, offset, limit, filter, f"{query.ts_expr} DESC")

    def count_letters(
        self, kind: str, filter: Optional[ListingFilter] = None
    ) -> List[Tuple[str, int]]:
        """How many of ``kind`` the alphabetical :meth:`list_kind` lists under
        each first character, in its order. The characters are folded; an
        empty one counts what is listed ahead of them."""
        named = _NAMED_LISTINGS[kind]
        where, params = self._selection(named.query, filter, named.listed)
        conn = self._get_connection()
        try:
            return [
                (row["letter"], row["count"])
                for row in conn.execute(
                    f"SELECT {named.letter} AS letter, COUNT(*) AS count"
                    f" FROM {named.query.source} WHERE {where}"
                    " GROUP BY 1 ORDER BY 1",
                    params,
                )
            ]
        finally:
            conn.close()

    def _selection(
        self, query: _KindQuery, filter: Optional[ListingFilter], predicate: str
    ) -> Tuple[str, List[Any]]:
        """WHERE clause for the rows of ``query`` that ``filter`` and
        ``predicate`` leave."""
        where, params = self._listing_where(
            filter or ListingFilter(),
            query.text_fields,
            query.genre_predicate,
            query.decade_predicate,
        )
        return f"({where}) AND ({predicate})", params

    def _list_kind(
        self,
        query: _KindQuery,
        offset: int,
        limit: int,
        filter: Optional[ListingFilter],
        order: str,
        predicate: str = "1",
    ) -> Tuple[List[Dict], int]:
        """Count and page the same selection, with stable ordering across pages."""
        where, params = self._selection(query, filter, predicate)
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT COUNT(*) as count FROM {query.source} WHERE {where}",
                params,
            )
            total = cursor.fetchone()["count"]
            if limit == 0:
                return [], total

            cursor.execute(
                f"""
                SELECT {query.id_expr} AS id FROM {query.source}
                WHERE {where}
                ORDER BY {order}, {query.id_expr}
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            )
            ids = [row["id"] for row in cursor.fetchall()]
            rows = _rows_of_kind(cursor, query, ids)
            return [rows[id] for id in ids if id in rows], total
        finally:
            conn.close()

    def get_kind_total(self, kind: str, filter: Optional[ListingFilter] = None) -> int:
        """How many of ``kind`` the filter leaves, fetching no rows."""
        return self.list_kind(kind, 0, 0, filter)[1]

    def _any(self, source: str) -> bool:
        """Whether ``source`` has a row, reading no further than its first."""
        conn = self._get_connection()
        try:
            return bool(
                conn.execute(f"SELECT EXISTS (SELECT 1 FROM {source})").fetchone()[0]
            )
        finally:
            conn.close()

    def has_kind(self, kind: str) -> bool:
        """Whether :meth:`get_kind_total` is above zero, without counting."""
        return self._any(_LISTED_KINDS[kind].source)

    def has_recently_added(self, kind: str) -> bool:
        """Whether :meth:`list_recently_added` lists any of ``kind``."""
        return self._any(_RECENT_PRESENCE[kind])

    def has_favorites(self, kind: str) -> bool:
        """Whether :meth:`list_favorites` lists any of ``kind``."""
        return self._any(FAVORITE_KINDS[kind].source)

    def get_library_listing(
        self,
        kinds: Tuple[str, ...] = (),
        offset: int = 0,
        limit: int = 50,
        filter: Optional[ListingFilter] = None,
    ) -> Tuple[List[Tuple[str, Dict]], int]:
        """The library as one listing: every kind in ``kinds`` interleaved by
        recency, newest first, as ``(kind, row)`` pairs. Empty ``kinds`` means
        all of them."""
        return self._interleaved(_LISTED_KINDS, kinds, offset, limit, filter)

    def list_favorites(
        self,
        kinds: Tuple[str, ...] = (),
        offset: int = 0,
        limit: int = 50,
        filter: Optional[ListingFilter] = None,
    ) -> Tuple[List[Tuple[str, Dict]], int]:
        """The listener's favourites as one listing: every kind in ``kinds``
        interleaved, the most recently marked first, as ``(kind, row)`` pairs
        whose row carries ``marked_at_ms``. Empty ``kinds`` means all of them.
        A favourite whose item the library no longer holds is left out."""
        return self._interleaved(FAVORITE_KINDS, kinds, offset, limit, filter)

    def _interleaved(
        self,
        queries: Dict[str, _KindQuery],
        kinds: Tuple[str, ...],
        offset: int,
        limit: int,
        filter: Optional[ListingFilter],
    ) -> Tuple[List[Tuple[str, Dict]], int]:
        """Every kind in ``kinds``, as ``queries`` select it, interleaved by
        its ``ts_expr``, newest first.

        Each kind is narrowed by the same filter in its own terms, so one text
        query reaches a track's title, an album's title and an artist's name at
        once. Ordering across kinds needs no full rows, so identity is paged
        first and only the page is materialised.
        """
        wanted = tuple(kinds) or tuple(queries)
        filter = filter or ListingFilter()

        branches: List[str] = []
        params: List[Any] = []
        for kind in wanted:
            query = queries[kind]
            where, where_params = self._listing_where(
                filter, query.text_fields, query.genre_predicate, query.decade_predicate
            )
            branches.append(
                f"SELECT ? AS kind, {query.id_expr} AS id,"
                f" {query.ts_expr} AS ts FROM {query.source} WHERE {where}"
            )
            params.append(kind)
            params.extend(where_params)
        union = " UNION ALL ".join(branches)

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(f"SELECT COUNT(*) as count FROM ({union})", params)
            total = cursor.fetchone()["count"]
            if limit == 0:
                return [], total

            cursor.execute(
                f"{union} ORDER BY ts DESC, kind, id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            page = [(row["kind"], row["id"]) for row in cursor.fetchall()]
            return _materialised(cursor, page, queries), total
        finally:
            conn.close()

    @classmethod
    def _recent_arrivals(
        cls, kinds: Tuple[str, ...], filter: ListingFilter
    ) -> Tuple[str, List[Any]]:
        """The common table expressions ending in ``arrived``: ``kind``, ``id`` and
        ``added`` of everything of ``kinds`` that ``filter`` keeps; and their
        parameters."""
        branches: List[str] = []
        params: List[Any] = []
        for kind in kinds:
            query = _RECENT_QUERIES[kind]
            where, where_params = cls._listing_where(
                filter, query.text_fields, query.genre_predicate, query.decade_predicate
            )
            branches.append(
                f"SELECT '{kind}' AS kind, {query.id_expr} AS id, {query.ts_expr} AS added"
                f" FROM {query.source} WHERE {where}"
            )
            params.extend(where_params)
        return (
            f"{_ARRIVALS}, arrived AS MATERIALIZED ({' UNION ALL '.join(branches)})",
            params,
        )

    def list_recently_added(
        self,
        offset: int = 0,
        limit: int = 50,
        kinds: Tuple[str, ...] = (),
        filter: Optional[ListingFilter] = None,
    ) -> Tuple[List[Tuple[str, Dict]], int]:
        """Recent albums, all tracks and artists, dated by file arrival.

        Albums and artists use their newest track's first arrival. Filters
        narrow each kind before counting and paging; metadata edits and moves
        never change arrival dates. Empty ``kinds`` means all three kinds.
        """
        arrived, params = self._recent_arrivals(
            tuple(dict.fromkeys(kinds or RECENT_KINDS)), filter or ListingFilter()
        )
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            # The left join keeps the total when the offset is past the end.
            rows = cursor.execute(
                f"""
                WITH {arrived},
                page AS (
                    SELECT * FROM arrived ORDER BY added DESC, kind, id LIMIT ? OFFSET ?
                )
                SELECT found.total, page.kind, page.id
                FROM (SELECT COUNT(*) AS total FROM arrived) found
                LEFT JOIN page ON true
                ORDER BY page.added DESC, page.kind, page.id
                """,
                (*params, limit, offset),
            ).fetchall()
            page = [(row["kind"], row["id"]) for row in rows if row["id"] is not None]
            return _materialised(cursor, page), rows[0]["total"]
        finally:
            conn.close()

    def recently_added_totals(self) -> Dict[str, int]:
        """How many of each kind :meth:`list_recently_added` lists unfiltered."""
        arrived, params = self._recent_arrivals(RECENT_KINDS, ListingFilter())
        conn = self._get_connection()
        try:
            totals = ", ".join(
                f"COUNT(*) FILTER (WHERE kind = '{kind}') AS {kind}"
                for kind in RECENT_KINDS
            )
            row = conn.execute(
                f"WITH {arrived} SELECT {totals} FROM arrived", params
            ).fetchone()
            return dict(row)
        finally:
            conn.close()

    def get_folder_summary(self, folder: str) -> FolderSummary:
        """What ``folder`` holds, from the tracks indexed under it."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                f"WITH {_below()} SELECT {_summary_columns('rest')} FROM below",
                _FolderRange.of(folder).params(),
            ).fetchone()
            return _summary_of(row)
        finally:
            conn.close()

    def holds_tracks(
        self, folder: str, filter: ListingFilter, root: Optional[str] = None
    ) -> bool:
        """Whether ``filter`` keeps any track under ``folder``; see
        :meth:`list_subfolders` for ``root``."""
        match, match_params = self._folder_match(filter, root or folder)
        conn = self._get_connection()
        try:
            row = conn.execute(
                f"WITH {_below(match)} SELECT 1 FROM below WHERE matched LIMIT 1",
                {**_FolderRange.of(folder).params(), **match_params},
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def list_subfolders(
        self,
        folder: str,
        offset: int = 0,
        limit: int = 50,
        filter: Optional[ListingFilter] = None,
        root: Optional[str] = None,
    ) -> Tuple[List[Tuple[str, FolderSummary]], int]:
        """One page of the folders directly in ``folder`` that hold indexed
        tracks, by name regardless of case, each with what it holds; and how
        many there are.

        Under ``filter``, only folders holding a track it keeps are listed,
        each still summarised whole. Its text reads paths below ``root``, the
        music source ``folder`` is in, or below ``folder`` itself.

        One grouped pass over the folder's tracks answers every row's summary,
        so a page costs the same however many folders it shows.
        """
        match, match_params = self._folder_match(filter, root or folder)
        params = {
            **_FolderRange.of(folder).params(limit=limit, offset=offset),
            **match_params,
        }
        conn = self._get_connection()
        try:
            rows = conn.execute(
                f"""
                WITH {_below(match)}, {_NESTED},
                folders AS MATERIALIZED (
                    SELECT name, {_summary_columns('deeper')}
                    FROM nested GROUP BY name HAVING MAX(matched)
                ),
                page AS (
                    SELECT * FROM folders ORDER BY fold(name), name
                    LIMIT :limit OFFSET :offset
                )
                SELECT found.total, page.*
                FROM (SELECT COUNT(*) AS total FROM folders) found
                LEFT JOIN page ON true
                ORDER BY fold(page.name), page.name
                """,
                params,
            ).fetchall()
            total = rows[0]["total"]
            rows = [row for row in rows if row["name"] is not None]
            return [(row["name"], _summary_of(row)) for row in rows], total
        finally:
            conn.close()

    def count_folder_letters(
        self,
        folder: str,
        filter: Optional[ListingFilter] = None,
        root: Optional[str] = None,
    ) -> List[Tuple[str, int]]:
        """How many folders :meth:`list_subfolders` lists under each first
        character, as :meth:`count_letters` does."""
        match, match_params = self._folder_match(filter, root or folder)
        conn = self._get_connection()
        try:
            return [
                (row["letter"], row["count"])
                for row in conn.execute(
                    f"""
                    WITH {_below(match)}, {_NESTED},
                    names AS (
                        SELECT name FROM nested GROUP BY name HAVING MAX(matched)
                    )
                    SELECT {_letter_of('name')} AS letter, COUNT(*) AS count
                    FROM names GROUP BY 1 ORDER BY 1
                    """,
                    {**_FolderRange.of(folder).params(), **match_params},
                )
            ]
        finally:
            conn.close()

    def list_track_ids_under(self, folder: str, limit: int) -> List[str]:
        """Up to ``limit`` tracks below ``folder``, subfolders included, in
        the order the folder listings show them.

        That order is per path segment, which SQL cannot sort by, so tracks
        are ordered here; see :data:`_ORDERED_IN_ONE` for how many at once.
        """
        conn = self._get_connection()
        try:
            return self._track_ids_under(conn, folder, limit)
        finally:
            conn.close()

    def _track_ids_under(
        self, conn: sqlite3.Connection, folder: str, limit: int
    ) -> List[str]:
        span = _FolderRange.of(folder)
        below = "FROM tracks t WHERE t.file_path > :lo AND t.file_path < :hi"
        count = conn.execute(f"SELECT COUNT(*) {below}", span.params()).fetchone()[0]
        if count <= _ORDERED_IN_ONE:
            rows = conn.execute(
                f"SELECT t.id AS id, substr(t.file_path, :tail_start) AS rest {below} ORDER BY t.track_number",
                span.params(),
            ).fetchall()
            ordered = sorted(rows, key=lambda row: _listing_order(row["rest"]))
            return [row["id"] for row in ordered[:limit]]

        ids: List[str] = []
        names = conn.execute(
            f"""
            WITH {_below()}
            SELECT DISTINCT substr(rest, 1, instr(rest, '/') - 1) AS name
            FROM below WHERE instr(rest, '/') > 0
            """,
            span.params(),
        ).fetchall()
        prefix = folder_prefix(folder)
        for name in sorted((row["name"] for row in names), key=_name_order):
            if len(ids) >= limit:
                return ids
            ids += self._track_ids_under(conn, prefix + name, limit - len(ids))
        if len(ids) < limit:
            own = conn.execute(
                f"SELECT t.id AS id, substr(t.file_path, :tail_start) AS rest {below}"
                " AND instr(substr(t.file_path, :tail_start), '/') = 0 ORDER BY t.track_number",
                span.params(),
            ).fetchall()
            ordered = sorted(own, key=lambda row: _name_order(row["rest"]))
            ids += [row["id"] for row in ordered[: limit - len(ids)]]
        return ids

    def list_folder_tracks(
        self,
        folder: str,
        offset: int = 0,
        limit: int = 50,
        filter: Optional[ListingFilter] = None,
        root: Optional[str] = None,
    ) -> Tuple[List[Dict], int]:
        """One page of the tracks directly in ``folder`` that ``filter``
        keeps, by file name regardless of case; and how many there are. See
        :meth:`list_subfolders` for ``root``."""
        query = KINDS["track"]
        match, match_params = self._folder_match(filter, root or folder)
        where = (
            "t.file_path > :lo AND t.file_path < :hi"
            " AND instr(substr(t.file_path, :tail_start), '/') = 0"
            + (f" AND ({match})" if match else "")
        )
        params = {
            **_FolderRange.of(folder).params(limit=limit, offset=offset),
            **match_params,
        }
        conn = self._get_connection()
        try:
            total = conn.execute(
                f"SELECT COUNT(*) FROM {query.source} WHERE {where}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT {query.columns} FROM {query.source}
                WHERE {where}
                ORDER BY fold(substr(t.file_path, :tail_start)), t.file_path, t.track_number
                LIMIT :limit OFFSET :offset
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows], total
        finally:
            conn.close()

    def get_folder_formats(self, folders: Mapping[str, int]) -> Dict[str, List[Dict]]:
        """The formats of the tracks directly in each of ``folders``, given
        with how many it has, as the format columns of ``TRACK_COLUMNS`` and
        how many ``tracks`` of those read share them.

        Reads at most :data:`FORMAT_TRACKS_READ` in each folder, evenly spread
        through it by path: files of one kind tend to be named alike. After
        :data:`FORMAT_READ_S` the folders not yet read are left out; the first
        always is read.
        """
        found: Dict[str, List[Dict]] = {}
        conn = self._get_connection()
        try:
            give_up_at = time.monotonic() + FORMAT_READ_S
            for folder, held in folders.items():
                if found and time.monotonic() >= give_up_at:
                    logger.debug(
                        "Read the formats of %d of %d folders in time",
                        len(found),
                        len(folders),
                    )
                    break
                found[folder] = [
                    dict(row)
                    for row in conn.execute(
                        """
                        WITH own AS (
                            SELECT t.rowid AS at,
                                   ROW_NUMBER() OVER (ORDER BY t.file_path) AS place
                            FROM tracks t
                            WHERE t.file_path > :lo AND t.file_path < :hi
                              AND instr(substr(t.file_path, :tail_start), '/') = 0
                        )
                        SELECT t.format AS format,
                               json_extract(e.stream_info, '$.codec')
                                   AS audio_codec,
                               json_extract(e.stream_info, '$.sample_rate')
                                   AS source_rate,
                               json_extract(e.stream_info, '$.bits_per_sample')
                                   AS source_bits,
                               COUNT(*) AS tracks
                        FROM own CROSS JOIN tracks t ON t.rowid = own.at
                        LEFT JOIN track_evidence e ON e.track_id = t.id
                        WHERE (place - 1) % :step = 0
                        GROUP BY 1, 2, 3, 4
                        ORDER BY 1, 2, 3, 4
                        """,
                        _FolderRange.of(folder).params(
                            step=math.ceil(held / FORMAT_TRACKS_READ)
                        ),
                    )
                ]
            return found
        finally:
            conn.close()

    def get_folder_covers(
        self, folder: str, per_folder: int
    ) -> List[Tuple[str, str]]:
        """The first ``per_folder`` distinct covers under ``folder`` in path
        order, as ``(kind, image id)`` where kind is ``album`` or ``track``."""
        return self._covers(folder, "''", "1", (), per_folder).get("", [])

    def get_artist_covers(
        self, artist_id: str, limit: int
    ) -> Optional[List[Tuple[str, str]]]:
        """Up to ``limit`` distinct covers of an artist's albums, found covers
        before drawn ones, oldest record first; then its loose tracks' own.
        None for an artist not in the library."""
        conn = self._get_connection()
        try:
            if conn.execute(
                "SELECT 1 FROM artists WHERE id = ?", (artist_id,)
            ).fetchone() is None:
                return None
            rows = conn.execute(
                """
                SELECT kind, image FROM (
                    SELECT 'album' AS kind, image_url AS image,
                           MIN(COALESCE(image_generated, 0)) AS drawn,
                           MIN(COALESCE(original_year, year, 9999)) AS era,
                           MIN(title) AS title, 0 AS tier
                    FROM albums
                    WHERE artist_id = :artist AND id != 'unknown_album'
                      AND NULLIF(image_url, '') IS NOT NULL
                    GROUP BY image_url
                    UNION ALL
                    SELECT 'track', t.image_url, 0, 9999, MIN(t.title), 1
                    FROM tracks t
                    WHERE t.artist_id = :artist AND t.album_id = 'unknown_album'
                      AND NULLIF(t.image_url, '') IS NOT NULL
                    GROUP BY t.image_url
                )
                ORDER BY tier, drawn, era, title
                LIMIT :limit
                """,
                {"artist": artist_id, "limit": limit},
            ).fetchall()
            return [(row[0], _image_id(row[1])) for row in rows]
        finally:
            conn.close()

    def get_subfolder_covers(
        self, folder: str, names: Sequence[str], per_folder: int
    ) -> Dict[str, List[Tuple[str, str]]]:
        """:meth:`get_folder_covers` for each of the folders ``names`` directly
        in ``folder``, in one query."""
        if not names:
            return {}
        return self._covers(
            folder,
            "substr(rest, 1, instr(rest, '/') - 1)",
            "instr(rest, '/') > 0",
            names,
            per_folder,
        )

    def _covers(
        self,
        folder: str,
        name_expr: str,
        inside: str,
        names: Sequence[str],
        per_folder: int,
    ) -> Dict[str, List[Tuple[str, str]]]:
        wanted = {f"n{index}": name for index, name in enumerate(names)}
        among = (
            f" AND {name_expr} IN ({', '.join(':' + key for key in wanted)})"
            if wanted
            else ""
        )
        conn = self._get_connection()
        try:
            rows = conn.execute(
                f"""
                WITH {_COVERS},
                distinct_covers AS (
                    SELECT {name_expr} AS name, kind, image, MIN(path) AS first_path
                    FROM covers
                    WHERE image IS NOT NULL AND {inside}{among}
                    GROUP BY name, kind, image
                ),
                ranked AS (
                    SELECT name, kind, image, first_path, ROW_NUMBER() OVER (
                        PARTITION BY name ORDER BY first_path
                    ) AS rank
                    FROM distinct_covers
                )
                SELECT name, kind, image FROM ranked
                WHERE rank <= :per_folder
                ORDER BY name, first_path
                """,
                _FolderRange.of(folder).params(per_folder=per_folder, **wanted),
            ).fetchall()
        finally:
            conn.close()
        covers: Dict[str, List[Tuple[str, str]]] = {}
        for row in rows:
            covers.setdefault(row["name"], []).append(
                (row["kind"], _image_id(row["image"]))
            )
        return covers

    def get_album_tracks(
        self, album_id: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Album tracks, including every artist in the loose-track umbrella."""
        order = (
            "fold(t.title), t.id"
            if album_id == "unknown_album"
            else "COALESCE(t.disc_number, 1), t.track_number, t.title, t.id"
        )
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Get total count
            cursor.execute(
                "SELECT COUNT(*) as count FROM tracks t WHERE t.album_id = ?",
                (album_id,),
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                f"""
                SELECT {TRACK_COLUMNS}
                FROM tracks t
                JOIN albums a ON t.album_id = a.id
                JOIN artists ar ON t.artist_id = ar.id
                WHERE t.album_id = ?
                ORDER BY {order}
                LIMIT ? OFFSET ?
            """,
                (album_id, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def get_album_track_totals(self, album_id: str) -> Tuple[int, int]:
        """Current count and duration, including tracks absent from cached statistics."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(duration), 0) FROM tracks WHERE album_id = ?",
                (album_id,),
            ).fetchone()
            return row[0], row[1]
        finally:
            conn.close()

    def get_artist_albums(
        self, artist_id: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Get albums for an artist"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Get total count
            cursor.execute(
                "SELECT COUNT(*) as count FROM albums"
                " WHERE artist_id = ? AND id != 'unknown_album'",
                (artist_id,),
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                """
                SELECT a.*, ar.name as artist_name
                FROM albums a
                JOIN artists ar ON a.artist_id = ar.id
                WHERE a.artist_id = ? AND a.id != 'unknown_album'
                ORDER BY a.title
                LIMIT ? OFFSET ?
            """,
                (artist_id, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def get_artist_orphan_tracks(
        self, artist_id: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Get tracks attributed to an artist whose album is anchored
        elsewhere or to the loose-track umbrella.

        Two real cases this catches:

          * ``album_id == 'unknown_album'`` (anchored to
            ``unknown_artist``) — the enricher couldn't pick a release.
            Original use case.

          * ``album.artist_id == 'various_artists'`` — a V/A compilation
            the indexer coalesced. The track's ``artist_id`` correctly
            points at the real artist, but the album is anchored to
            the V/A sentinel, so it never surfaces in the
            albums-by-artist query. Without this, an artist with only
            tracks-on-compilations (e.g. one of the 59 distinct artists
            on a Jamendo playlist folder) appears empty in the UI.

        Generalised to ``album.artist_id != track.artist_id`` so any
        future "track anchored under a different album-owner" case
        gets picked up too.
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT COUNT(*) as count
                FROM tracks t
                JOIN albums a ON t.album_id = a.id
                WHERE t.artist_id = ?
                  AND (a.id = 'unknown_album' OR a.artist_id != t.artist_id)
                """,
                (artist_id,),
            )
            total = cursor.fetchone()["count"]

            cursor.execute(
                f"""
                SELECT {TRACK_COLUMNS}
                FROM tracks t
                JOIN albums a ON t.album_id = a.id
                JOIN artists ar ON t.artist_id = ar.id
                WHERE t.artist_id = ?
                  AND (a.id = 'unknown_album' OR a.artist_id != t.artist_id)
                ORDER BY t.title COLLATE NOCASE
                LIMIT ? OFFSET ?
                """,
                (artist_id, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def get_artist_recent_tracks(
        self, artist_id: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Get top tracks for an artist"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Get total count
            cursor.execute(
                """
                SELECT COUNT(*) as count FROM tracks WHERE artist_id = ?
                """,
                (artist_id,),
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                f"""
                SELECT {TRACK_COLUMNS}
                FROM tracks t
                JOIN albums a ON t.album_id = a.id
                JOIN artists ar ON t.artist_id = ar.id
                WHERE t.artist_id = ?
                ORDER BY t.last_updated DESC
                LIMIT ? OFFSET ?
                """,
                (artist_id, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    # Playlist related methods
    def get_playlist_by_id(self, playlist_id: str) -> Optional[Dict]:
        """Get playlist information by ID"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_playlist_tracks(
        self, playlist_id: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Get tracks for a playlist"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Get total count
            cursor.execute(
                """
                SELECT COUNT(*) as count 
                FROM playlist_tracks 
                WHERE playlist_id = ?
                """,
                (playlist_id,),
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                f"""
                SELECT {TRACK_COLUMNS},
                       pt.position, pt.playlist_track_id
                FROM playlist_tracks pt
                JOIN tracks t ON pt.track_id = t.id
                JOIN albums a ON t.album_id = a.id
                JOIN artists ar ON t.artist_id = ar.id
                WHERE pt.playlist_id = ?
                ORDER BY pt.position
                LIMIT ? OFFSET ?
                """,
                (playlist_id, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def get_playlist_track_album_ids(
        self, playlist_id: str, limit: int = 4
    ) -> List[str]:
        """
        Get distinct album IDs for tracks in a playlist.
        Useful for generating playlist artwork.
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT t.album_id
                FROM playlist_tracks pt
                JOIN tracks t ON pt.track_id = t.id
                WHERE pt.playlist_id = ?
                LIMIT ?
                """,
                (playlist_id, limit),
            )

            return [row["album_id"] for row in cursor.fetchall()]
        finally:
            conn.close()

    def search_playlists(
        self, query: str, offset: int = 0, limit: int = 50
    ) -> Tuple[List[Dict], int]:
        """Search playlists by name/description"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            search_term = f"%{fold_for_match(query)}%"

            # Get total count
            cursor.execute(
                """
                SELECT COUNT(*) as count FROM playlists
                WHERE fold(name) LIKE ? OR fold(description) LIKE ?
                """,
                (search_term, search_term),
            )
            total = cursor.fetchone()["count"]

            # Get results
            cursor.execute(
                """
                SELECT * FROM playlists
                WHERE fold(name) LIKE ? OR fold(description) LIKE ?
                ORDER BY name
                LIMIT ? OFFSET ?
                """,
                (search_term, search_term, limit, offset),
            )

            return [dict(row) for row in cursor.fetchall()], total
        finally:
            conn.close()

    def record_play(self, play: PlayRecord) -> None:
        """Keep one finished play, dropping the oldest beyond
        :data:`PLAY_HISTORY_KEPT`."""
        conn = self._get_connection()
        try:
            conn.execute(
                "INSERT INTO play_history"
                " (track_id, played_at, listened_s, completed, skipped)"
                " VALUES (?, ?, ?, ?, ?)",
                (play.track_id, play.played_at, play.listened_s, int(play.completed), int(play.skipped)),
            )
            conn.execute(
                "DELETE FROM play_history"
                " WHERE id <= (SELECT MAX(id) FROM play_history) - ?",
                (PLAY_HISTORY_KEPT,),
            )
            conn.commit()
        except Exception as e:
            logger.error("Error recording a play: %s", e)
            conn.rollback()
        finally:
            conn.close()

    def favorite_ids(self) -> Dict[str, List[str]]:
        """The id of every favourite the library holds, by kind."""
        conn = self._get_connection()
        try:
            return {
                kind: [
                    row[0]
                    for row in conn.execute(
                        f"SELECT {query.id_expr} FROM {query.source}"
                        f" ORDER BY {query.ts_expr} DESC, {query.id_expr}"
                    )
                ]
                for kind, query in FAVORITE_KINDS.items()
            }
        finally:
            conn.close()

    def add_favorite(self, kind: str, item_id: str, marked_at_ms: int) -> bool:
        """Mark an item a favourite, under the id it has now; one already
        marked keeps when it was.

        @return False when the library holds no such item.
        """
        query = KINDS[kind]
        conn = self._get_connection()
        try:
            # Held from the check on, so no deletion lands before the write.
            conn.execute("BEGIN IMMEDIATE")
            current = self._current_id(conn, kind, item_id)
            held = conn.execute(
                f"SELECT 1 FROM {query.source} WHERE {query.id_expr} = ?",
                (current,),
            ).fetchone()
            if held is None:
                return False
            conn.execute(
                "INSERT INTO favorites (kind, item_id, marked_at_ms)"
                " SELECT :kind, :id, :marked_at_ms"
                f" WHERE NOT EXISTS (SELECT 1 FROM favorites WHERE {_marking(kind)})",
                {"kind": kind, "id": current, "marked_at_ms": marked_at_ms},
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def remove_favorite(self, kind: str, item_id: str) -> None:
        """Make an item no longer a favourite, under whichever of its ids it
        was marked."""
        conn = self._get_connection()
        try:
            conn.execute(
                f"DELETE FROM favorites WHERE {_marking(kind)}",
                {"id": self._current_id(conn, kind, item_id)},
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _current_id(conn: sqlite3.Connection, kind: str, item_id: str) -> str:
        return conn.execute(
            f"SELECT {_id_now(kind, ':id')}", {"id": item_id}
        ).fetchone()[0]

    def create_playlist(
        self, playlist_id: str, name: str, description: str, created_by: str
    ) -> None:
        """Create a new playlist"""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            current_time = int(time.time())

            cursor.execute(
                """
                INSERT INTO playlists (
                    id, name, description, track_count, duration,
                    created_by, created_at, last_updated
                ) VALUES (?, ?, ?, 0, 0, ?, ?, ?)
                """,
                (
                    playlist_id,
                    name,
                    description,
                    created_by,
                    current_time,
                    current_time,
                ),
            )

            conn.commit()
        except Exception as e:
            logger.error(f"Error creating playlist: {str(e)}")
            conn.rollback()
            raise
        finally:
            conn.close()

    def delete_playlist(self, playlist_id: str) -> bool:
        """Delete a playlist by ID. Returns True if successful."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            # Playlist tracks will be automatically deleted due to the ON DELETE CASCADE constraint
            cursor.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
            deleted = cursor.rowcount > 0
            # A new playlist of the same name gets the same id.
            cursor.execute(
                "DELETE FROM favorites WHERE kind = 'playlist' AND item_id = ?",
                (playlist_id,),
            )
            conn.commit()
            return deleted
        except Exception as e:
            logger.error(f"Error deleting playlist: {str(e)}")
            conn.rollback()
            raise
        finally:
            conn.close()

    def update_playlist(
        self,
        playlist_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        """Update playlist information. Returns True if successful."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            current_time = int(time.time())

            # Build the SET clause with only provided fields
            fields = ["last_updated = ?"]
            values: List[Any] = [current_time]

            if name is not None:
                fields.append("name = ?")
                values.append(name)

            if description is not None:
                fields.append("description = ?")
                values.append(description)

            # Add playlist_id to the values
            values.append(playlist_id)

            query = f"UPDATE playlists SET {', '.join(fields)} WHERE id = ?"
            cursor.execute(query, values)
            updated = cursor.rowcount > 0
            conn.commit()
            return updated
        except Exception as e:
            logger.error(f"Error updating playlist: {str(e)}")
            conn.rollback()
            raise
        finally:
            conn.close()

    def add_tracks_to_playlist(
        self, playlist_id: str, track_ids: List[str], allow_duplicates: bool = False
    ) -> int:
        """
        Add tracks to a playlist.

        Args:
            playlist_id: ID of the playlist
            track_ids: List of track IDs to add
            allow_duplicates: Whether to allow duplicate tracks in the playlist

        Returns:
            Number of tracks added
        """
        if not track_ids:
            return 0

        from .utils.id_generator import generate_playlist_track_id

        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            placeholders = ", ".join("?" for _ in track_ids)
            cursor.execute(
                f"SELECT id FROM tracks WHERE id IN ({placeholders})",
                track_ids,
            )

            # Get set of valid IDs from DB
            valid_id_set = {row["id"] for row in cursor.fetchall()}
            # Preserve order from input
            valid_track_ids = [
                track_id for track_id in track_ids if track_id in valid_id_set
            ]
            if not valid_track_ids:
                return 0

            current_time = int(time.time())

            # Get the next position number
            if allow_duplicates:
                cursor.execute(
                    "SELECT COALESCE(MAX(position), -1) + 1 as next_pos FROM playlist_tracks WHERE playlist_id = ?",
                    (playlist_id,),
                )
            else:
                # Remove any track IDs that are already in the playlist
                placeholders = ", ".join("?" for _ in valid_track_ids)
                cursor.execute(
                    f"""
                    SELECT track_id FROM playlist_tracks 
                    WHERE playlist_id = ? AND track_id IN ({placeholders})
                    """,
                    [playlist_id] + valid_track_ids,
                )
                existing_tracks = {row["track_id"] for row in cursor.fetchall()}
                valid_track_ids = [
                    track_id
                    for track_id in valid_track_ids
                    if track_id not in existing_tracks
                ]

                if not valid_track_ids:
                    return 0

                # Get the next position number
                cursor.execute(
                    "SELECT COALESCE(MAX(position), -1) + 1 as next_pos FROM playlist_tracks WHERE playlist_id = ?",
                    (playlist_id,),
                )

            next_pos = cursor.fetchone()["next_pos"]

            # Insert the tracks with unique playlist_track_ids
            for i, track_id in enumerate(valid_track_ids):
                playlist_track_id = generate_playlist_track_id()
                cursor.execute(
                    """
                    INSERT INTO playlist_tracks (playlist_track_id, playlist_id, track_id, position, added_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        playlist_track_id,
                        playlist_id,
                        track_id,
                        next_pos + i,
                        current_time,
                    ),
                )

            # Update the playlist's track count and duration
            self._update_playlist_stats(cursor, playlist_id)

            conn.commit()
            return len(valid_track_ids)
        except Exception as e:
            logger.error(f"Error adding tracks to playlist: {str(e)}")
            conn.rollback()
            raise
        finally:
            conn.close()

    def update_playlist_image(self, playlist_id: str, image_url: str) -> bool:
        """
        Update the image path for a playlist.

        Args:
            playlist_id: ID of the playlist
            image_url: Path to the playlist image

        Returns:
            True if the update was successful, False otherwise
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            current_time = int(time.time())

            cursor.execute(
                """
                UPDATE playlists SET
                image_url = ?,
                last_updated = ?
                WHERE id = ?
                """,
                (image_url, current_time, playlist_id),
            )

            updated = cursor.rowcount > 0
            conn.commit()
            return updated
        except Exception as e:
            logger.error(f"Error updating playlist image: {str(e)}")
            conn.rollback()
            return False
        finally:
            conn.close()

    def remove_tracks_from_playlist(
        self, playlist_id: str, playlist_track_ids: List[str]
    ) -> int:
        """
        Remove tracks from a playlist using playlist track IDs.

        Args:
            playlist_id: ID of the playlist
            playlist_track_ids: List of playlist track IDs to remove

        Returns:
            Number of tracks removed
        """
        if not playlist_track_ids:
            return 0

        from .utils.id_generator import generate_playlist_track_id

        conn = self._get_connection()
        try:
            cursor = conn.cursor()

            # Delete the tracks by playlist_track_id
            placeholders = ", ".join("?" for _ in playlist_track_ids)
            cursor.execute(
                f"""
                DELETE FROM playlist_tracks 
                WHERE playlist_id = ? AND playlist_track_id IN ({placeholders})
                """,
                [playlist_id] + playlist_track_ids,
            )

            removed_count = cursor.rowcount

            if removed_count > 0:
                # Reindex the remaining tracks to ensure positions are continuous
                cursor.execute(
                    """
                    SELECT playlist_track_id, track_id FROM playlist_tracks
                    WHERE playlist_id = ?
                    ORDER BY position
                    """,
                    (playlist_id,),
                )

                remaining_tracks = [
                    (row["playlist_track_id"], row["track_id"])
                    for row in cursor.fetchall()
                ]

                # Delete all tracks
                cursor.execute(
                    "DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)
                )

                # Re-insert with new positions
                current_time = int(time.time())
                for position, (playlist_track_id, track_id) in enumerate(
                    remaining_tracks
                ):
                    cursor.execute(
                        """
                        INSERT INTO playlist_tracks (playlist_track_id, playlist_id, track_id, position, added_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            playlist_track_id,
                            playlist_id,
                            track_id,
                            position,
                            current_time,
                        ),
                    )

                # Update the playlist's track count and duration
                self._update_playlist_stats(cursor, playlist_id)

            conn.commit()
            return removed_count
        except Exception as e:
            logger.error(f"Error removing tracks from playlist: {str(e)}")
            conn.rollback()
            raise
        finally:
            conn.close()

    def _update_playlist_stats(self, cursor, playlist_id: str) -> None:
        """Update playlist statistics (track count and duration)"""
        cursor.execute(
            """
            UPDATE playlists SET
            track_count = (
                SELECT COUNT(*) 
                FROM playlist_tracks 
                WHERE playlist_id = ?
            ),
            duration = (
                SELECT COALESCE(SUM(t.duration), 0)
                FROM playlist_tracks pt
                JOIN tracks t ON pt.track_id = t.id
                WHERE pt.playlist_id = ?
            ),
            last_updated = ?
            WHERE id = ?
            """,
            (playlist_id, playlist_id, int(time.time()), playlist_id),
        )
