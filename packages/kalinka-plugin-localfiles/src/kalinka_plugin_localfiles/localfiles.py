import asyncio
import logging
import multiprocessing
import os
import re
import time
from collections import Counter
from enum import Enum
from functools import partial
from pathlib import Path
from dataclasses import dataclass, replace
from typing import Any, Callable, FrozenSet, List, Dict, Optional, Sequence, Tuple

from fastapi import HTTPException
from pydantic import ValidationError
from .cue_audio import CueSegment
from .config_model import DISPLAY_NAME, LocalFilesConfig
from .catalog_art import ART_PREFIX, catalog_art_path, catalog_image
from kalinka_plugin_sdk.inputmodule import (
    ContentInfo,
    ContinuationRequest,
    InputModule,
    ModuleAsset,
    ModuleCapability,
    SearchType,
    SourceUnavailableError,
    TrackInfo,
    DiscImage,
    TrackSource,
)
from kalinka_plugin_sdk.datamodel import (
    BrowseItem,
    BrowseItemList,
    EntityId,
    EntityType,
    PreviewContentType,
    Track,
    Album,
    CoverImage,
    Artist,
    Preview,
    PreviewType,
    CardSize,
    EmptyList,
    Playlist,
    Catalog,
    CatalogContents,
    CatalogRole,
    FavoriteIds,
    Genre,
    LetterIndex,
    LetterStart,
    Owner,
    StoredFormat,
)
from kalinka_plugin_sdk.filters import (
    or_unfiltered,
    TEXT_FIELD,
    TYPE_FIELD,
    FilterKind,
    FilterOp,
    FilterQuery,
    FilterSpec,
    FilterValue,
    FilterValueList,
    UnsupportedFilter,
)
from .folder_ids import decode_folder_id, encode_folder_id
from .utils.artwork_store import (
    ArtworkSave,
    artwork_file,
    served_cover,
    store_decoded_image,
)
from .utils.cover_collage import compose_cover
from .utils.folder_collage import ARTIST_ART, FOLDER_ART, ArtistCovers, FolderCovers
from .utils.id_generator import generate_playlist_id
from .utils.mount_status import covering_mount, is_network_fs, share_protocol
from .utils.worker import in_thread
from .utils.years import decade_label, plausible_year
from .storage import (
    SMB_SCHEME,
    FileStat,
    FileStorage,
    StorageResolver,
    build_resolver,
    library_locations,
    media_type_of,
    parse,
    root_of,
    scheme_of,
)
from .ipc import RequestChannel
from .vouched_tracks import VouchedTrack, VouchedTracks
from .scan_control import ScanControl
from .track_format import stored_format
from .library_reads import LibraryReads
from .input_module_db import (
    FolderSummary,
    ListingFilter,
    LocalFilesInputModuleDb,
    RECENT_KINDS,
    SINGLES_TITLE,
    fold_for_match,
    folder_prefix,
    genre_parts,
)

logger = logging.getLogger(__name__.split(".")[-1])

_COVER_RESOURCE = re.compile(
    r"(album|track)/((?:album|track)_[0-9a-f]{16})_(thumbnail|small|large)\.jpg"
)

# A hard NFS mount can otherwise block a stat indefinitely.
STAT_TIMEOUT_S = 5.0

# Leave time inside the server's 8s library search budget to load the
# returned tracks. Waiting for another query counts against this too.
_SEARCH_REPLY_TIMEOUT_S = 7.5

GENRE_FILTER = FilterSpec(
    id="genre",
    kind=FilterKind.VALUES,
    label="Genre",
    ops=[FilterOp.ANY, FilterOp.ALL, FilterOp.NONE],
)

TYPE_FILTER = FilterSpec(
    id=TYPE_FIELD,
    kind=FilterKind.VALUES,
    label="Type",
    ops=[FilterOp.ANY],
)

#: The decade an album first came out in; values are first years, "1970".
DECADE_FILTER = FilterSpec(
    id="decade",
    kind=FilterKind.VALUES,
    label="Decade",
    ops=[FilterOp.ANY],
)


def _text_filter(what: str) -> FilterSpec:
    """The label is where this source says what its text matches — each shelf
    searches the fields its own rows have."""
    return FilterSpec(id=TEXT_FIELD, kind=FilterKind.TEXT, label=f"Search {what}")


ALBUM_SHELF_FILTERS = [_text_filter("albums and artists"), GENRE_FILTER, DECADE_FILTER]
ARTIST_SHELF_FILTERS = [_text_filter("artists"), GENRE_FILTER, DECADE_FILTER]
TRACK_SHELF_FILTERS = [_text_filter("titles, artists and albums"), GENRE_FILTER, DECADE_FILTER]
PLAYLIST_SHELF_FILTERS = [_text_filter("names and descriptions"), GENRE_FILTER]
LIBRARY_FILTERS = [_text_filter("your library"), TYPE_FILTER, GENRE_FILTER, DECADE_FILTER]
RECENT_FILTERS = [_text_filter("recent additions"), TYPE_FILTER, GENRE_FILTER, DECADE_FILTER]
FAVOURITE_FILTERS = [_text_filter("your favourites"), TYPE_FILTER, GENRE_FILTER, DECADE_FILTER]
#: Every folder of the library offers the same, and narrows to what holds a
#: track they keep.
FOLDER_FILTERS = [_text_filter("folders and tracks"), GENRE_FILTER]

LIBRARY_ENDPOINT = "library"
FILES_ENDPOINT = "files"
RECENT_ENDPOINT = "recent"
FAVOURITES_ENDPOINT = "favourites"
FAVOURITES_TITLE = "Favourites"
FAVOURITES_DESCRIPTION = "Everything you have marked as a favourite"
FOR_YOU_ENDPOINT = "for-you"
FOR_YOU_TITLE = "Albums you may like"
FOR_YOU_DESCRIPTION = "Picked from what you play to the end"
#: Albums the recommendation lists.
FOR_YOU_ALBUMS = 24
LOOSE_TRACKS_ID = "unknown_album"
FOLDER_ENDPOINT_PREFIX = "folder."

#: Covers looked up for a composed cover: enough to fill a mosaic past a few
#: whose files are missing.
COVER_CANDIDATES = 8

_AI_CARD_TITLE = f"FROM {DISPLAY_NAME.upper()}"


class _Shelf(Enum):
    """Which of a kind's items a section lists."""

    ALL = "all"
    RECENT = "recent"
    FAVOURITES = "favourites"


@dataclass(frozen=True)
class _LibrarySection:
    """A kind's catalog, with its presentation and supported filters."""

    kind: str
    endpoint: str
    title: str
    noun: str
    content_type: PreviewContentType
    filters: List[FilterSpec]
    shelf: _Shelf = _Shelf.ALL
    letter_index: bool = False


LIBRARY_SECTIONS = (
    _LibrarySection(
        kind="artist",
        endpoint="artists",
        title="Artists",
        noun="artists",
        content_type=PreviewContentType.ARTIST,
        filters=ARTIST_SHELF_FILTERS,
        letter_index=True,
    ),
    _LibrarySection(
        kind="album",
        endpoint="albums",
        title="Albums",
        noun="albums",
        content_type=PreviewContentType.ALBUM,
        filters=ALBUM_SHELF_FILTERS,
        letter_index=True,
    ),
    _LibrarySection(
        kind="track",
        endpoint="tracks",
        title="Tracks",
        noun="tracks",
        content_type=PreviewContentType.TRACK,
        filters=TRACK_SHELF_FILTERS,
        letter_index=True,
    ),
    _LibrarySection(
        kind="playlist",
        endpoint="playlists",
        title="Playlists",
        noun="playlists",
        content_type=PreviewContentType.PLAYLIST,
        filters=PLAYLIST_SHELF_FILTERS,
    ),
)

SECTION_BY_ENDPOINT = {section.endpoint: section for section in LIBRARY_SECTIONS}
TYPE_VALUES = tuple(section.kind for section in LIBRARY_SECTIONS)
RECENT_SECTIONS = tuple(
    replace(
        SECTION_BY_ENDPOINT[f"{kind}s"],
        endpoint=f"recent-{kind}s",
        shelf=_Shelf.RECENT,
        letter_index=False,
    )
    for kind in RECENT_KINDS
)
FAVOURITE_SECTIONS = tuple(
    replace(
        SECTION_BY_ENDPOINT[f"{kind}s"],
        endpoint=f"favourite-{kind}s",
        shelf=_Shelf.FAVOURITES,
        letter_index=False,
    )
    for kind in ("track", "album", "artist", "playlist")
)
SECTION_BY_ENDPOINT.update(
    {section.endpoint: section for section in RECENT_SECTIONS + FAVOURITE_SECTIONS}
)

SHELF_FILTERS = {
    LIBRARY_ENDPOINT: LIBRARY_FILTERS,
    RECENT_ENDPOINT: RECENT_FILTERS,
    FAVOURITES_ENDPOINT: FAVOURITE_FILTERS,
    **{section.endpoint: section.filters for section in SECTION_BY_ENDPOINT.values()},
}


def _declared_filters(endpoint: str) -> List[FilterSpec]:
    if endpoint == FILES_ENDPOINT or endpoint.startswith(FOLDER_ENDPOINT_PREFIX):
        return FOLDER_FILTERS
    return SHELF_FILTERS.get(endpoint, [])


def _filtered_kinds(
    filter: FilterQuery, allowed: Tuple[str, ...] = TYPE_VALUES
) -> Tuple[str, ...]:
    """The kinds a library listing holds, given its ``type`` constraint.

    An unknown value is refused rather than matched by nothing: ``type`` has a
    closed vocabulary, so a value outside it is a caller's mistake, and a
    listing that silently held no tracks would hide it.
    """
    selector = filter.values(TYPE_FIELD)
    if selector is None:
        return ()
    if selector.all or selector.none:
        raise UnsupportedFilter(TYPE_FIELD, "only `any` is supported")
    unknown = [value for value in selector.any if value not in allowed]
    if unknown:
        raise UnsupportedFilter(
            TYPE_FIELD, f"unknown value(s): {', '.join(unknown)}"
        )
    # Deduplicated: a kind named twice would otherwise list its rows twice.
    return tuple(dict.fromkeys(selector.any))


def _listing_filter(filter: FilterQuery, declared: List[FilterSpec]) -> ListingFilter:
    """Translate a browse's filter into the query layer's terms, refusing what
    this catalog never offered."""
    declared_ids = {spec.id for spec in declared}
    filter.reject_undeclared(declared_ids)

    genres = (
        filter.values(GENRE_FILTER.id) if GENRE_FILTER.id in declared_ids else None
    )
    return ListingFilter(
        text=filter.text() if TEXT_FIELD in declared_ids else "",
        genre_any=tuple(genres.any) if genres else (),
        genre_all=tuple(genres.all) if genres else (),
        genre_none=tuple(genres.none) if genres else (),
        decades=_decades(filter) if DECADE_FILTER.id in declared_ids else (),
    )


def _decades(filter: FilterQuery) -> Tuple[int, ...]:
    """The decades a filter asks for, as first years; anything else is refused
    rather than matched by nothing."""
    selector = filter.values(DECADE_FILTER.id)
    if selector is None:
        return ()
    if selector.all or selector.none:
        raise UnsupportedFilter(DECADE_FILTER.id, "only `any` is supported")
    decades = []
    for value in selector.any:
        if not value.isdigit() or int(value) % 10:
            raise UnsupportedFilter(DECADE_FILTER.id, f"not a decade: {value}")
        decades.append(int(value))
    return tuple(dict.fromkeys(decades))


def artist_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.ARTIST, source="localfiles")


def album_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.ALBUM, source="localfiles")


def track_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.TRACK, source="localfiles")


def playlist_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.PLAYLIST, source="localfiles")


def _check_playlist_writable(id: str) -> None:
    if id in (LOOSE_TRACKS_ID, playlist_id(LOOSE_TRACKS_ID).to_string):
        raise HTTPException(
            status_code=405, detail=f"{SINGLES_TITLE} is managed automatically"
        )


def label_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.LABEL, source="localfiles")


def genre_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.GENRE, source="localfiles")


def user_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.USER, source="localfiles")


def catalog_id(id: str) -> EntityId:
    return EntityId(id=id, type=EntityType.CATALOG, source="localfiles")


def folder_id(path: str) -> EntityId:
    return catalog_id(FOLDER_ENDPOINT_PREFIX + encode_folder_id(path))


def _folder_preview() -> Preview:
    return Preview(
        type=PreviewType.FOLDER,
        icon="folder",
        items_count=3,
        rows_count=1,
        card_size=CardSize.SMALL,
    )


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _total_duration(seconds: int) -> str:
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    if hours:
        return f"{hours} hr {minutes} min" if minutes else f"{hours} hr"
    return f"{minutes} min" if minutes else f"{seconds} sec"


def _folder_description(summary: FolderSummary) -> str:
    """What is directly in a folder: "2 folders · 5 tracks · 45 min"."""
    parts = []
    if summary.direct_folders:
        parts.append(_counted(summary.direct_folders, "folder"))
    if summary.direct_tracks:
        parts.append(_counted(summary.direct_tracks, "track"))
    if summary.direct_duration:
        parts.append(_total_duration(summary.direct_duration))
    return " · ".join(parts)


def _root_name(root: str) -> str:
    return root.rstrip("/").rsplit("/", 1)[-1] or root


def _source_description(root: str) -> str:
    """What a music source is and where: "On this server · /mnt/usb"."""
    if scheme_of(root) == SMB_SCHEME:
        share = parse(root)
        return f"SMB share on {share.authority} · {share.path}"
    mount = covering_mount(root)
    if mount is None or not is_network_fs(mount.fs_type):
        return f"On this server · {root}"
    protocol = share_protocol(mount.fs_type)
    kind = f"{protocol} share" if protocol else "network share"
    return f"Mounted {kind} · {root}"


_Page = Tuple[List[Any], int]


def _concatenated_pages(
    first: Callable[[int, int], _Page],
    second: Callable[[int, int], _Page],
    offset: int,
    limit: int,
) -> Tuple[List[Any], List[Any], int]:
    """One window over two listings shown back to back, as the rows it takes
    from each and their joint total. Each listing is asked for one page as
    ``(offset, limit) -> (rows, total)``."""
    head, head_total = first(offset, limit)
    remaining = limit - len(head)
    if remaining > 0:
        tail, tail_total = second(max(0, offset - head_total), remaining)
    else:
        tail, tail_total = [], second(0, 0)[1]
    return head, tail, head_total + tail_total


def _shown_letter(folded: str) -> str:
    """The capital of a folded character, unless that is another letter's: a
    dotless i, sorted apart from i, stays as it is."""
    capital = folded.title()
    return capital if fold_for_match(capital) == folded else folded


def _letter_index(counts: List[Tuple[str, int]], tracks: int = 0) -> LetterIndex:
    """The index of a listing with ``counts`` items under each folded letter,
    in its order, then ``tracks`` of a folder's own."""
    letters, total = [], 0
    for letter, count in counts:
        letters.append(LetterStart(letter=_shown_letter(letter), offset=total))
        total += count
    return LetterIndex(
        total=total + tracks,
        letters=letters,
        tracks_offset=total if tracks else None,
    )


def artist_display_name(name: Optional[str]) -> str:
    """A row the enricher has not reached yet may have no artist name;
    browse output still needs one."""
    return name or "Unknown artist"


class LocalFilesInputModule(InputModule):
    """Local music files input module implementation"""

    _folder_task: Optional[asyncio.Task] = None

    def __init__(
        self,
        config: LocalFilesConfig,
        db_manager: LocalFilesInputModuleDb,
        search_request_queue: Optional[multiprocessing.Queue] = None,
        search_response_queue: Optional[multiprocessing.Queue] = None,
        storage_source: Optional[Callable[[], StorageResolver]] = None,
        scan_control: Optional[ScanControl] = None,
        librarian_alive: Optional[Callable[[], bool]] = None,
        *,
        background_folders: bool = False,
    ):
        # Use the specialized LocalFilesInputModuleDb passed from module_setup.py
        self.config = config
        self._scan_control = scan_control
        self._librarian_alive = librarian_alive or (lambda: True)
        self.db_manager = db_manager
        self._reads = LibraryReads()
        self.artwork_path = Path(config.artwork_path).expanduser().resolve()
        self._storage_source = storage_source or (lambda: build_resolver(config))
        # Snapshot the configuration once. Only canonical roots may grant
        # access, even while other folders are still waiting on a mount.
        self._locations = library_locations(config)
        self._music_folders: list[str] = []
        self.folder_resolution_failed = False
        self._vouched = VouchedTracks()
        self._searcher = (
            RequestChannel(
                search_request_queue, search_response_queue, timeout=_SEARCH_REPLY_TIMEOUT_S
            )
            if search_request_queue is not None and search_response_queue is not None
            else None
        )
        # Waiting here holds no executor thread, and a cancelled search is never sent.
        self._search_lock = asyncio.Lock()

        # Ensure artwork directories exist
        os.makedirs(self.artwork_path / "album", exist_ok=True)
        os.makedirs(self.artwork_path / "artist", exist_ok=True)
        os.makedirs(self.artwork_path / "playlist", exist_ok=True)
        os.makedirs(self.artwork_path / FOLDER_ART, exist_ok=True)
        self._folder_covers = FolderCovers(self.artwork_path, self._covers_of_folder)
        self._artist_covers = ArtistCovers(self.artwork_path, self._covers_of_artist)

        if background_folders and self._locations:
            self._folder_task = asyncio.create_task(self._resolve_folders(self._storage))
        else:
            self._music_folders = self._storage.canonical_roots(self._locations)

    async def _resolve_folders(self, resolver: StorageResolver) -> None:
        """Let a slow mount hold only its own worker, up to four at once."""
        limit = asyncio.Semaphore(4)
        resolved: list[list[str]] = [[] for _ in self._locations]

        async def resolve(index: int, location: str) -> None:
            async with limit:
                try:
                    work = partial(resolver.canonical_roots, [location])
                    resolved[index] = await asyncio.wrap_future(
                        in_thread("music-folder", work)
                    )
                except Exception as exc:
                    # Storage exceptions can include credentials.
                    self.folder_resolution_failed = True
                    logger.warning(
                        "Cannot resolve music folder %d (%s)", index + 1, type(exc).__name__
                    )
                    return
                # Publish on the event loop in configuration order, even
                # when the last folder to answer was the first configured.
                self._music_folders = list(
                    dict.fromkeys(root for roots in resolved for root in roots)
                )

        await asyncio.gather(*(resolve(i, path) for i, path in enumerate(self._locations)))

    @property
    def folders_pending(self) -> bool:
        return self._folder_task is not None and not self._folder_task.done()

    def resolved_folders(self, locations: list[str]) -> Optional[list[str]]:
        """The playback roots if they match the settings being checked."""
        if self.folders_pending or locations != self._locations:
            return None
        return self._music_folders

    @property
    def _storage(self) -> StorageResolver:
        """The resolver as the configuration now stands.

        Asked for rather than captured: the server edits credentials in
        place, and a folder that reads as available on the settings page
        while playback still logs in as the old account is worse than
        either answer alone.
        """
        return self._storage_source()

    def close(self) -> None:
        """Stop reading the library; for when the module is being taken down."""
        if self._folder_task is not None:
            self._folder_task.cancel()
        self._reads.close()

    def module_name(self) -> str:
        """Return the name of the module"""
        return "localfiles"

    def display_name(self) -> str:
        """Human-friendly source name for section headers."""
        return DISPLAY_NAME

    def capabilities(self) -> FrozenSet[ModuleCapability]:
        """Catalogs, favourites and a file's own format always; AI search
        and continuation only while the setting gave this module a searcher."""
        always = {
            ModuleCapability.CATALOGS,
            ModuleCapability.FAVORITES,
            ModuleCapability.FIXED_TRACK_FORMAT,
        }
        if self._has_searcher():
            return frozenset(
                always | {ModuleCapability.AI_SEARCH, ModuleCapability.CONTINUATION}
            )
        return frozenset(always)

    def _has_searcher(self) -> bool:
        return self._searcher is not None

    async def _ask_searcher(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """A failed search must be retriable. Optional recommendations may
        still fall back to an empty shelf or the end of the queue."""
        if not self._has_searcher():
            return None
        op = request.get("op", "search")
        try:
            async with asyncio.timeout(self._searcher.timeout), self._search_lock:
                answer = await asyncio.to_thread(self._searcher.ask, request)
            if answer is None or answer.get("error") == "timeout":
                raise TimeoutError("Searcher did not answer in time")
            if "error" in answer:
                raise SourceUnavailableError("Searcher failed")
            return answer
        except Exception as e:
            logger.warning("Searcher request failed (%s): %r", op, e)
            if op == "search":
                raise
            return None

    async def continue_queue(self, request: ContinuationRequest) -> List[str]:
        """Library tracks that sound like the seeds, unlike those turned down."""
        answer = await self._ask_searcher(
            {
                "op": "continue",
                "seeds": list(request.seeds),
                "avoid": list(request.avoid),
                "exclude": list(request.exclude),
                "count": request.count,
            }
        )
        return list(answer.get("tracks", [])) if answer else []

    def root_preview(self) -> Optional[Preview]:
        """The root opens as cards: its catalogs each have their own art."""
        return Preview(
            type=PreviewType.IMAGE_TEXT, content_type=PreviewContentType.CATALOG
        )

    async def ai_search(
        self, query: str, offset: int = 0, limit: int = 50
    ) -> BrowseItemList:
        """Semantic search via the searcher subprocess (CLAP KNN + mood + tags).

        Returns a single AI-suggestions catalog card of semantically ranked
        tracks — the plugin owns this card's presentation. BEST MATCH
        (literal name lookup) is assembled by the server, which appends this
        card after it, alongside the other sources' cards. The server may
        suppress the card for a navigational query.
        """
        if not self._has_searcher():
            return EmptyList(offset, limit)

        ai_cfg = self.config.ai_search

        logger.info(
            "ai_search: sending query %r (limit=%d)", query, ai_cfg.max_results
        )
        ids = await self._ask_searcher({"query": query, "limit": ai_cfg.max_results})
        if ids is None:
            raise SourceUnavailableError("Searcher unavailable")

        track_ids = ids["tracks"]
        logger.info("ai_search: response — %d tracks", len(track_ids))
        if not track_ids:
            return EmptyList(offset, limit)

        # The database preserves ranking and skips tracks removed meanwhile.
        rows = await self._reads.run(self.db_manager.get_tracks_by_ids, tuple(track_ids))
        tracks = [self._create_track_browse_item(row) for row in rows]
        if not tracks:
            return EmptyList(offset, limit)

        cat = catalog_id("ai_search:tracks")
        card = BrowseItem(
            id=cat,
            name=_AI_CARD_TITLE,
            subname="Matched by mood, genre and audio features",
            can_browse=False,
            can_add=False,
            catalog=Catalog(
                id=cat,
                title=_AI_CARD_TITLE,
                sources=[cat.source],
                preview_config=Preview(
                    type=PreviewType.CARD,
                    content_type=PreviewContentType.TRACK,
                    icon="ai_suggestions",
                    items_count=len(tracks),
                ),
            ),
            sections=tracks,
        )
        return BrowseItemList(offset=offset, limit=limit, total=1, items=[card])

    _SEARCH_HANDLERS = {
        SearchType.track: "_search_tracks",
        SearchType.album: "_search_albums",
        SearchType.artist: "_search_artists",
        SearchType.playlist: "_search_playlists",
    }

    async def search(
        self, type: SearchType, query: str, offset=0, limit=50
    ) -> BrowseItemList:
        """Search the local database for *type* matching *query*."""
        handler = self._SEARCH_HANDLERS.get(type)
        if handler is None:
            logger.warning("Unsupported search type: %s", type)
            return EmptyList(offset, limit)
        return await self._reads.run(getattr(self, handler), query, offset, limit)

    def _search_tracks(self, query: str, offset: int, limit: int) -> BrowseItemList:
        """Search for tracks"""
        tracks, total = self.db_manager.search_tracks(query, offset, limit)

        items = []
        for track in tracks:
            items.append(self._create_track_browse_item(track))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _search_albums(self, query: str, offset: int, limit: int) -> BrowseItemList:
        """Search for albums"""
        albums, total = self.db_manager.search_albums(query, offset, limit)

        items = []
        for album in albums:
            items.append(self._create_album_browse_item(album))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _search_artists(self, query: str, offset: int, limit: int) -> BrowseItemList:
        """Search for artists"""
        artists, total = self.db_manager.search_artists(query, offset, limit)

        items = []
        for artist in artists:
            items.append(self._create_artist_browse_item(artist))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _search_playlists(self, query: str, offset: int, limit: int) -> BrowseItemList:
        """Search for playlists"""
        playlists, total = self.db_manager.search_playlists(query, offset, limit)

        items = []
        for playlist in playlists:
            items.append(self._create_playlist_browse_item(playlist))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    async def browse(
        self,
        entity_id: EntityId,
        offset: int = 0,
        limit: int = 50,
        filter: Optional[FilterQuery] = None,
    ) -> BrowseItemList:
        """Browse items based on the entity ID"""
        filter = or_unfiltered(filter)
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(offset, limit)

        if entity_id.type == EntityType.CATALOG:
            return await self.browse_catalog(
                entity_id.id, offset=offset, limit=limit, filter=filter
            )

        # These listings declare no filters, so a field sent to one is refused.
        filter.reject_undeclared(())
        if entity_id.type == EntityType.ALBUM:
            return await self._reads.run(
                self._browse_album, entity_id.id, offset, limit
            )
        elif entity_id.type == EntityType.ARTIST:
            return await self._reads.run(
                self._browse_artist, entity_id.id, offset, limit
            )
        elif entity_id.type == EntityType.PLAYLIST:
            return await self._reads.run(
                self._browse_playlist, entity_id.id, offset, limit
            )
        return EmptyList(offset, limit)

    async def browse_catalog(
        self,
        endpoint: str,
        offset: int = 0,
        limit: int = 50,
        filter: Optional[FilterQuery] = None,
    ) -> BrowseItemList:
        """Browse the catalog endpoints"""
        filter = or_unfiltered(filter)
        # Translated before anything is listed, so an undeclared field is
        # refused rather than dropped.
        listing = _listing_filter(filter, _declared_filters(endpoint))

        if endpoint == FOR_YOU_ENDPOINT:
            return await self._browse_for_you(offset, limit)
        return await self._reads.run(
            self._list_catalog,
            endpoint,
            offset,
            limit,
            listing,
            _filtered_kinds(filter, RECENT_KINDS)
            if endpoint == RECENT_ENDPOINT
            else _filtered_kinds(filter),
            # A folder's id spells out its path, which the log can do without.
            name=f"catalog {endpoint.partition('.')[0]}",
        )

    def _list_catalog(
        self,
        endpoint: str,
        offset: int,
        limit: int,
        listing: ListingFilter,
        kinds: Tuple[str, ...],
    ) -> BrowseItemList:
        """What a catalog endpoint holds. ``kinds`` narrows the endpoints that
        list several."""
        if endpoint == "root":
            return self._browse_root(offset, limit)
        if endpoint == FILES_ENDPOINT:
            return self._browse_library_folders(offset, limit, listing)
        if endpoint == RECENT_ENDPOINT:
            return self._browse_recent(offset, limit, kinds, listing)
        if endpoint.startswith(FOLDER_ENDPOINT_PREFIX):
            return self._browse_folder(
                endpoint[len(FOLDER_ENDPOINT_PREFIX) :], offset, limit, listing
            )
        if endpoint == LIBRARY_ENDPOINT:
            return self._browse_library(kinds, offset, limit, listing)
        if endpoint == FAVOURITES_ENDPOINT:
            return self._browse_favourites(kinds, offset, limit, listing)
        section = SECTION_BY_ENDPOINT.get(endpoint)
        if section is not None:
            if section.shelf is _Shelf.RECENT:
                return self._browse_recent(offset, limit, (section.kind,), listing)
            if section.shelf is _Shelf.FAVOURITES:
                return self._browse_favourites((section.kind,), offset, limit, listing)
            return self._browse_kind(section.kind, offset, limit, listing)

        ep = endpoint.split("-")
        if len(ep) == 2 and ep[0] == "tracks":
            return self._browse_artist_tracks(ep[1], offset, limit)
        logger.warning(f"Unknown catalog endpoint: {endpoint}")
        return EmptyList(offset, limit)

    def _section_totals(self, sections: Tuple[_LibrarySection, ...]) -> Dict[str, int]:
        """How much each section holds, by its endpoint."""
        recent = (
            self.db_manager.recently_added_totals()
            if any(section.shelf is _Shelf.RECENT for section in sections)
            else {}
        )

        def total(section: _LibrarySection) -> int:
            if section.shelf is _Shelf.RECENT:
                return recent[section.kind]
            if section.shelf is _Shelf.FAVOURITES:
                return self.db_manager.list_favorites((section.kind,), limit=0)[1]
            return self.db_manager.get_kind_total(section.kind)

        return {section.endpoint: total(section) for section in sections}

    def _holds_any(self, section: _LibrarySection) -> bool:
        """Whether the section lists anything: all a card needs to know, where
        counting it can take seconds on a large library."""
        has = {
            _Shelf.ALL: self.db_manager.has_kind,
            _Shelf.RECENT: self.db_manager.has_recently_added,
            _Shelf.FAVOURITES: self.db_manager.has_favorites,
        }[section.shelf]
        return has(section.kind)

    def _section_card(
        self, section: _LibrarySection, *, root: bool = False
    ) -> Optional[BrowseItem]:
        """The section as a browsable shelf, or None when it holds nothing."""
        if not self._holds_any(section):
            return None

        id = catalog_id(section.endpoint)
        description = {
            _Shelf.ALL: f"All your {section.noun}",
            _Shelf.RECENT: f"Recently added {section.noun}",
            _Shelf.FAVOURITES: f"Your favourite {section.noun}",
        }[section.shelf]
        return BrowseItem(
            id=id,
            name=section.title,
            can_browse=True,
            can_add=False,
            subname=description,
            catalog=Catalog(
                id=id,
                title=section.title,
                image=catalog_image(section.endpoint) if root else None,
                filters=section.filters,
                description=description,
                preview_config=Preview(
                    type=PreviewType.IMAGE_TEXT,
                    content_type=section.content_type,
                    icon=section.kind,
                    # Few enough that the next shelf stays on screen.
                    items_count=3,
                    rows_count=1,
                    card_size=CardSize.SMALL,
                ),
                role=CatalogRole.LIBRARY,
                letter_index=section.letter_index,
            ),
        )

    def _library_card(self) -> BrowseItem:
        """The library's storage hierarchy, available before indexing completes."""
        id = catalog_id(FILES_ENDPOINT)
        return BrowseItem(
            id=id,
            name="Folders",
            can_browse=True,
            can_add=False,
            subname="As on your storage",
            catalog=Catalog(
                id=id,
                title="Folders",
                description="As on your storage",
                image=catalog_image(FILES_ENDPOINT),
                filters=FOLDER_FILTERS,
                preview_config=Preview(
                    type=PreviewType.FOLDER,
                    icon="folder",
                    items_count=10,
                    rows_count=1,
                    card_size=CardSize.SMALL,
                ),
                role=CatalogRole.LIBRARY,
                # Several sources are listed as configured, not by name.
                letter_index=len(self._music_folders) == 1,
            ),
        )

    def _recent_card(self) -> BrowseItem:
        return self._shelves_card(
            RECENT_ENDPOINT,
            "Recently added",
            "Latest additions to your library",
            RECENT_SECTIONS,
            icon="recent",
            image=catalog_image(RECENT_ENDPOINT),
        )

    def _favourites_card(self) -> Optional[BrowseItem]:
        """None while nothing the library holds is a favourite."""
        card = self._shelves_card(
            FAVOURITES_ENDPOINT,
            FAVOURITES_TITLE,
            FAVOURITES_DESCRIPTION,
            FAVOURITE_SECTIONS,
            icon="favorite",
        )
        return card if card.sections else None

    def _shelves_card(
        self,
        endpoint: str,
        title: str,
        description: str,
        sections: Tuple[_LibrarySection, ...],
        icon: str,
        image: Optional[CoverImage] = None,
    ) -> BrowseItem:
        """A catalog opening on one shelf per section, those holding nothing
        left out."""
        shelves = [self._section_card(section) for section in sections]
        id = catalog_id(endpoint)
        return BrowseItem(
            id=id,
            name=title,
            can_browse=True,
            can_add=False,
            subname=description,
            catalog=Catalog(
                id=id,
                title=title,
                description=description,
                image=image,
                filters=SHELF_FILTERS[endpoint],
                preview_config=Preview(
                    type=PreviewType.IMAGE_TEXT,
                    icon=icon,
                    items_count=10,
                    rows_count=1,
                    card_size=CardSize.SMALL,
                ),
                role=CatalogRole.LIBRARY,
            ),
            sections=[shelf for shelf in shelves if shelf is not None],
        )

    def _for_you_card(self) -> BrowseItem:
        id = catalog_id(FOR_YOU_ENDPOINT)
        return BrowseItem(
            id=id,
            name=FOR_YOU_TITLE,
            can_browse=True,
            can_add=False,
            subname=FOR_YOU_DESCRIPTION,
            catalog=Catalog(
                id=id,
                title=FOR_YOU_TITLE,
                description=FOR_YOU_DESCRIPTION,
                image=catalog_image("albums"),
                preview_config=Preview(
                    type=PreviewType.IMAGE_TEXT,
                    content_type=PreviewContentType.ALBUM,
                    icon="ai_suggestions",
                    items_count=10,
                    rows_count=1,
                    card_size=CardSize.SMALL,
                ),
                role=CatalogRole.DISCOVERY,
            ),
        )

    async def _browse_for_you(self, offset: int, limit: int) -> BrowseItemList:
        """Albums the listener may like, best first, as the searcher ranks them
        from the play history."""
        answer = await self._ask_searcher({"op": "albums", "count": FOR_YOU_ALBUMS})
        album_ids = answer.get("albums", []) if answer else []
        items = [
            self._create_album_browse_item(row)
            for row in await self._reads.run(
                self.db_manager.get_albums_by_ids, tuple(album_ids)
            )
        ]
        return BrowseItemList(
            offset=offset, limit=limit, total=len(items), items=items[offset : offset + limit]
        )

    def _browse_root(self, offset: int, limit: int) -> BrowseItemList:
        """Folders, alphabetical library browsers, arrivals, album
        recommendations while there is a searcher to rank them, and any
        favourites and playlists."""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(0, 0)
        items = [self._library_card()]
        albums, artists, tracks, playlists = (
            self._section_card(SECTION_BY_ENDPOINT[endpoint], root=True)
            for endpoint in ("albums", "artists", "tracks", "playlists")
        )
        if tracks is not None:
            items += [card for card in (albums, artists, tracks) if card is not None]
            items.append(self._recent_card())
            if self._has_searcher():
                items.append(self._for_you_card())
        favourites = self._favourites_card()
        if favourites is not None:
            items.append(favourites)
        if playlists is not None:
            items.append(playlists)
        return BrowseItemList(
            offset=offset,
            limit=limit,
            total=len(items),
            items=items[offset : offset + limit],
        )

    def _create_kind_browse_item(self, kind: str, row: Dict) -> BrowseItem:
        return {
            "track": self._create_track_browse_item,
            "album": self._create_album_browse_item,
            "artist": self._create_artist_browse_item,
            "playlist": self._create_playlist_browse_item,
        }[kind](row)

    def _browse_kind(
        self, kind: str, offset: int, limit: int, filter: Optional[ListingFilter] = None
    ) -> BrowseItemList:
        """One kind of the library, alphabetically by its displayed name, the
        loose-track group ahead of the albums."""
        rows, total = self.db_manager.list_kind(
            kind, offset, limit, filter, alphabetical=True
        )
        items = [self._create_kind_browse_item(kind, row) for row in rows]
        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_library(
        self,
        kinds: Tuple[str, ...],
        offset: int,
        limit: int,
        filter: Optional[ListingFilter] = None,
    ) -> BrowseItemList:
        """The library as one listing, every kind interleaved by recency.

        This is what a consumer with no interest in the sections sees — a home
        shelf's preview, the card art collage — so it must be items, never the
        section cards.
        """
        rows, total = self.db_manager.get_library_listing(
            kinds, offset, limit, filter
        )
        items = [self._create_kind_browse_item(kind, row) for kind, row in rows]
        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_artist_tracks(
        self, artist_id: str, offset: int, limit: int
    ) -> BrowseItemList:
        """Browse tracks by an artist"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(0, 0)

        tracks, total = self.db_manager.get_artist_recent_tracks(
            artist_id, offset, limit
        )

        items = []
        for track in tracks:
            items.append(self._create_track_browse_item(track))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_album(
        self, id: str, offset: int = 0, limit: int = 50
    ) -> BrowseItemList:
        """Browse tracks in an album"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(0, 0)

        tracks, total = self.db_manager.get_album_tracks(id, offset, limit)

        items = []
        for track in tracks:
            items.append(self._create_track_browse_item(track))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_artist(
        self, id: str, offset: int = 0, limit: int = 50
    ) -> BrowseItemList:
        """Browse an artist's albums followed by their orphan tracks.

        Tracks count as "orphan" for this view when their album is
        anchored to a different artist — either ``unknown_album``
        (enricher couldn't pick a release) or a V/A compilation
        anchored to ``various_artists`` (e.g. a Jamendo playlist
        folder). Without surfacing them, an artist whose only local
        contributions are on a V/A compilation would appear empty in
        the UI even though their tracks exist. We append them after
        the real albums; pagination spans both collections.
        """
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(0, 0)

        albums, tracks, total = _concatenated_pages(
            partial(self.db_manager.get_artist_albums, id),
            partial(self.db_manager.get_artist_orphan_tracks, id),
            offset,
            limit,
        )
        items = [self._create_album_browse_item(album) for album in albums]
        items += [self._create_track_browse_item(track) for track in tracks]
        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _library_roots(self) -> List[Tuple[str, FolderSummary]]:
        """Each music source that holds indexed tracks, with what it holds."""
        summaries = [
            (root, self.db_manager.get_folder_summary(root))
            for root in self._music_folders
        ]
        return [(root, summary) for root, summary in summaries if summary.total_tracks]

    def _browse_library_folders(
        self, offset: int, limit: int, filter: ListingFilter
    ) -> BrowseItemList:
        """The top of the library's folders: each music source as a folder, or
        what is in the source when there is only one, so a library kept in
        one place opens on its own folders. Which of the two is decided
        unfiltered, so a filter narrows the listing without reshaping it."""
        roots = self._library_roots()
        if len(roots) == 1:
            return self._folder_listing(roots[0][0], offset, limit, filter)
        if filter.narrows:
            roots = [
                (root, summary)
                for root, summary in roots
                if self.db_manager.holds_tracks(root, filter)
            ]
        page = roots[offset : offset + limit]
        contents = self._contents_of(page)
        items = [
            self._create_folder_browse_item(
                root,
                _root_name(root),
                summary,
                self.db_manager.get_folder_covers(root, COVER_CANDIDATES),
                contents.get(root),
                subname=_source_description(root),
            )
            for root, summary in page
        ]
        return BrowseItemList(offset=offset, limit=limit, total=len(roots), items=items)

    def _contents_of(
        self, folders: Sequence[Tuple[str, FolderSummary]]
    ) -> Dict[str, CatalogContents]:
        """What is directly in each of ``folders``, by path, its formats the
        most common first. No files are looked at for one holding only
        subfolders. One whose files there was no time for is left out, as
        naming its subfolders alone would pass for all it holds."""
        rows = self.db_manager.get_folder_formats(
            {
                path: summary.direct_tracks
                for path, summary in folders
                if summary.direct_tracks
            }
        )
        contents = {}
        for path, summary in folders:
            if summary.direct_tracks and path not in rows:
                continue
            # Rows that differ only in a lossy file's reported depth are one.
            tracks: Counter = Counter()
            for row in rows.get(path, []):
                tracks[tuple(stored_format(row).items())] += row["tracks"]
            contents[path] = CatalogContents(
                folders=summary.direct_folders,
                formats=[
                    StoredFormat(**dict(fields)) for fields, _ in tracks.most_common()
                ],
            )
        return contents

    def _covers_of_folder(self, path: str) -> Optional[List[Tuple[str, str]]]:
        """The covers a folder of the library is listed with, or None for a
        folder outside every music source."""
        if root_of(path, self._music_folders) is None:
            return None
        return self.db_manager.get_folder_covers(path, COVER_CANDIDATES)

    def _covers_of_artist(self, artist: str) -> Optional[List[Tuple[str, str]]]:
        """The covers an artist without a picture of its own is shown with, or
        None for an artist not in the library."""
        return self.db_manager.get_artist_covers(artist, COVER_CANDIDATES)

    def _library_folder(self, local_id: str) -> Optional[str]:
        """The path a folder id names, where that is inside a music source."""
        path = decode_folder_id(local_id)
        if path is None or root_of(path, self._music_folders) is None:
            logger.debug("No such folder in the library: %s", local_id)
            return None
        return path

    def _browse_folder(
        self, local_id: str, offset: int, limit: int, filter: ListingFilter
    ) -> BrowseItemList:
        """A folder of the library, named by its id. Only one inside a music
        source is listed."""
        path = self._library_folder(local_id)
        if path is None:
            return EmptyList(offset, limit)
        return self._folder_listing(path, offset, limit, filter)

    def _folder_listing(
        self,
        path: str,
        offset: int,
        limit: int,
        filter: Optional[ListingFilter] = None,
    ) -> BrowseItemList:
        """A folder's subfolders by name, then the tracks directly in it by
        file name, as one listing of what is indexed. A filter keeps the
        tracks it matches and the subfolders holding any."""
        root = root_of(path, self._music_folders)
        folders, tracks, total = _concatenated_pages(
            partial(self.db_manager.list_subfolders, path, filter=filter, root=root),
            partial(self.db_manager.list_folder_tracks, path, filter=filter, root=root),
            offset,
            limit,
        )
        covers = self.db_manager.get_subfolder_covers(
            path, [name for name, _ in folders], COVER_CANDIDATES
        )
        prefix = folder_prefix(path)
        contents = self._contents_of(
            [(prefix + name, summary) for name, summary in folders]
        )
        items = [
            self._create_folder_browse_item(
                prefix + name,
                name,
                summary,
                covers.get(name, []),
                contents.get(prefix + name),
            )
            for name, summary in folders
        ]
        items += [self._create_track_browse_item(track) for track in tracks]
        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_recent(
        self,
        offset: int,
        limit: int,
        kinds: Tuple[str, ...] = (),
        filter: Optional[ListingFilter] = None,
    ) -> BrowseItemList:
        """Recent entities, with the same filters on each section and its parent."""
        rows, total = self.db_manager.list_recently_added(offset, limit, kinds, filter)
        items = [self._create_kind_browse_item(kind, row) for kind, row in rows]
        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_favourites(
        self,
        kinds: Tuple[str, ...],
        offset: int,
        limit: int,
        filter: ListingFilter,
    ) -> BrowseItemList:
        """Favourites, the most recently marked first, each dated by when."""
        rows, total = self.db_manager.list_favorites(kinds, offset, limit, filter)
        items = []
        for kind, row in rows:
            item = self._create_kind_browse_item(kind, row)
            item.timestamp = row["marked_at_ms"] // 1000
            items.append(item)
        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    def _browse_playlist(
        self, id: str, offset: int = 0, limit: int = 50
    ) -> BrowseItemList:
        """Browse tracks in a playlist"""
        if id == LOOSE_TRACKS_ID:
            return self._browse_album(LOOSE_TRACKS_ID, offset, limit)
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(0, 0)

        tracks, total = self.db_manager.get_playlist_tracks(id, offset, limit)

        items = []
        for track in tracks:
            items.append(self._create_track_browse_item(track))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    async def get_track_info(self, track_ids: List[str]) -> List[TrackInfo]:
        """Get track info for a list of track IDs"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return []

        tracks = await asyncio.to_thread(self.db_manager.get_tracks_by_ids, track_ids)

        # Create a dictionary of tracks indexed by ID for quick lookup
        track_dict = {track["id"]: track for track in tracks}

        # Maintain the same order as track_ids
        result = []
        for track_id_str in track_ids:
            if track_id_str in track_dict:
                track = track_dict[track_id_str]
                track_metadata = self._create_track_metadata(track)
                result.append(
                    TrackInfo(
                        id=track_id(track["id"]),
                        source_retriever=partial(self._source_of, track),
                        metadata=track_metadata,
                    )
                )

        return result

    async def get_track_source(self, track_id: str) -> TrackSource:
        self._require_library()
        track = self.db_manager.get_track_by_id(track_id)
        if not track:
            raise LookupError(f"Track not found: {track_id}")
        return await self._source_of(track)

    def _disc_image(self, track: Dict, segment: CueSegment) -> Optional[DiscImage]:
        file_id = track.get("cue_file_id")
        if not file_id:
            return None
        path = track["file_path"].lower()
        if path.endswith(".flac"):
            if segment.channels != 2 or track.get("source_bits") not in (16, 24):
                return None
            mime_type = "audio/flac"
        elif path.endswith((".wav", ".wave")):
            mime_type = "audio/wav"
        elif path.endswith(".bin") and self.db_manager.get_cue_image(file_id):
            mime_type = "audio/wav"
        else:
            return None
        return DiscImage(
            asset=ModuleAsset(module=self.module_name(), asset_id=f"image_{file_id}"),
            format=mime_type,
            audio_codec="flac" if mime_type == "audio/flac" else segment.pcm_codec,
            start_frame=segment.start,
            end_frame=segment.end,
            sample_rate_hz=segment.rate,
        )

    async def _source_of(self, track: Dict) -> TrackSource:
        # Validating at play time guards the window between a folder-config
        # change and the next index scan: raising here surfaces the track as
        # unavailable instead of handing the renderer a dead source.
        await self._await_readable(track["file_path"])
        codec = track.get("audio_codec")
        mime_type = track["format"]
        image = None
        if track.get("cue_segment"):
            segment = CueSegment.decode(track["cue_segment"])
            image = self._disc_image(track, segment)
            codec = segment.pcm_codec
            mime_type = "audio/wav"
        return TrackSource(
            source=ModuleAsset(module=self.module_name(), asset_id=track["id"]),
            format=mime_type,
            audio_codec=codec,
            disc_image=image,
        )

    def _require_readable(self, track_path: str) -> None:
        """Raise unless the file may still be served: inside a configured music
        folder, present, and readable."""
        if not self._storage.within_roots(track_path, self._music_folders):
            raise PermissionError(
                f"Track path is outside the configured music folders: {track_path}"
            )
        storage = self._storage.for_path(track_path)
        if not storage.exists(track_path):
            raise FileNotFoundError(f"Track file no longer exists: {track_path}")
        if not storage.readable(track_path):
            raise PermissionError(f"Track file is not readable: {track_path}")

    async def _bounded(self, check: Callable[..., Any], *args: Any) -> Any:
        """``check`` off the event loop, bounded: a hung network mount reads
        as transiently unavailable instead of pinning the request."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(check, *args), STAT_TIMEOUT_S
            )
        except (asyncio.TimeoutError, TimeoutError):
            raise SourceUnavailableError(
                "Music storage did not respond (hung network mount?)"
            )

    def _cleared_identity(self, track_path: str, local_path: str) -> Tuple[int, int]:
        """`_require_readable`, then the device and inode of the file cleared.

        @raise OSError As `_require_readable`, or if the file cannot be stat'd.
        """
        self._require_readable(track_path)
        status = os.stat(local_path)
        return status.st_dev, status.st_ino

    async def _await_readable(self, track_path: str) -> None:
        """`_require_readable`, but only once the track's music folder is
        vouched for: an unmounted share — offline, automount pending, or a
        static mount whose recorded identity no longer matches — raises
        SourceUnavailableError instead of declaring the track gone or
        serving whatever now sits at that path."""
        await self._require_root_available(track_path)
        await self._bounded(self._require_readable, track_path)

    async def _require_root_available(self, track_path: str) -> None:
        """Clear the track's music folder, or raise SourceUnavailableError.

        Before any file check, because that check cannot tell the difference
        on its own: a stat under a hung mount blocks, and a stray file in the
        empty directory behind a lost mount reads as perfectly available.
        Probing goes through the shared per-root worker, so a hung mount
        costs one blocked thread however many tracks ask.

        A path under no configured root is left to the boundary check.
        """
        root = self._storage.root_of(track_path, self._music_folders)
        if root is None:
            if self.folders_pending:
                raise SourceUnavailableError("Music folders are still starting up.")
            return

        status = await self._storage.for_path(root).await_root_available(root)
        if not status.available:
            raise SourceUnavailableError(
                f"Music folder {root} is not available: {status.reason}"
            )
        stored = self.db_manager.get_root_signature(root)
        if not status.matches(stored):
            raise SourceUnavailableError(
                f"Music folder {root} is not mounted "
                f"(the library was indexed from {stored})"
            )

    def _measure_servable(self, track_path: str) -> FileStat:
        """Measure a track the server is about to stream out of this module.

        One round trip for what took three: the measurement says the file is
        there and how long the response is, and the open the server makes
        next is what says whether the bytes can be read — a failed one earns
        the same 404 or 503 a check here would have.

        @raise PermissionError If the path left the configured folders.
        @raise OSError If the file is gone or cannot be measured.
        """
        if not self._storage.within_roots(track_path, self._music_folders):
            raise PermissionError(
                f"Track path is outside the configured music folders: {track_path}"
            )
        return self._storage.for_path(track_path).stat(track_path)

    async def get_content_info(self, asset_id: str) -> Optional[ContentInfo]:
        """Resolve a track id to the file the server serves for it.

        Re-runs the access check the source retriever made, because a folder
        can leave the configuration between the two. A file outside the
        boundary is reported as absent, never as forbidden.

        A track its storage keeps open for streaming skips the folder probe
        and the measurement: a renderer asks for one range after another,
        and the first made both. The boundary is still checked, which on a
        share is a comparison of paths rather than a round trip. The storage
        stops vouching for a length after a couple of minutes however busy
        the track is, and both run again. A changed source replaces the
        storage, and what it kept open closes with it. A share that went
        away meanwhile still earns a 503, because the server reads the
        range's first bytes before it answers.

        A local track cleared in full in the last couple of minutes skips the
        lookup, the folder probe and the mount identity check too, once the
        boundary holds and the file at its path is still the one cleared, by
        device and inode. Any other file there, a stray one behind a lost
        mount included, goes back to the full checks, so a lost mount still
        earns a 503.
        """
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return None

        vouched = self._vouched.get(asset_id)
        if vouched is not None:
            try:
                identity = await self._bounded(
                    self._cleared_identity, vouched.track_path, vouched.local_path
                )
            except OSError:
                identity = None
            if identity == vouched.identity:
                return ContentInfo(
                    mime_type=vouched.mime_type,
                    local_path=vouched.local_path,
                    cacheable=True,
                )
            self._vouched.forget(asset_id)

        track = (
            self.db_manager.get_cue_image(asset_id.removeprefix("image_"))
            if asset_id.startswith("image_")
            else self.db_manager.get_track_by_id(asset_id)
        )
        track_path = (track or {}).get("file_path")
        if not track_path:
            return None
        mime_type = media_type_of(track_path) or "application/octet-stream"
        storage = self._storage.for_path(track_path)
        if track.get("cue_segment"):
            segment = CueSegment.decode(track["cue_segment"])
            pool = storage.cue_readers
            size = pool.size_of(track_path)
            measured = size is None
            if not measured and not await self._bounded(
                storage.contains, track_path, self._music_folders
            ):
                return None
            if measured:
                await self._require_root_available(track_path)
                try:
                    stat = await self._bounded(self._measure_servable, track_path)
                except OSError:
                    return None
                size = stat.size
            layout = segment.wave_layout(track.get("source_bits"))
            return ContentInfo(
                mime_type="audio/wav", size=layout.size,
                reader=lambda: pool.wave(track_path, size, segment, measured, layout),
                cacheable=True,
            )

        kept_size = storage.readers.size_of(track_path)
        # The pool outlives a re-setup that narrows the folders.
        if kept_size is not None and storage.contains(track_path, self._music_folders):
            return self._streamed(
                storage, track_path, kept_size, mime_type, measured=False
            )

        await self._require_root_available(track_path)
        local_path = storage.local_path(track_path)
        if local_path is not None:
            # FileResponse has no answer for a file it cannot read, so the
            # readability check stays on the path the server opens itself.
            try:
                identity = await self._bounded(
                    self._cleared_identity, track_path, local_path
                )
            except OSError as e:
                logger.warning("Refusing content for track %s: %s", asset_id, e)
                return None
            self._vouched.put(
                asset_id, VouchedTrack(track_path, local_path, mime_type, identity)
            )
            return ContentInfo(
                mime_type=mime_type, local_path=local_path, cacheable=True
            )

        # Storage only this module can reach: the server streams it instead,
        # and needs the length up front because a renderer seeks by byte
        # range and reads the stream size out of Content-Range.
        try:
            measured = await asyncio.wait_for(
                asyncio.to_thread(self._measure_servable, track_path),
                STAT_TIMEOUT_S,
            )
        except (asyncio.TimeoutError, TimeoutError):
            # Bounded like every other stat on this path: an SMB client waits
            # ten minutes for a quiet server by default, which would pin the
            # request and its worker for as long.
            raise SourceUnavailableError(
                "Music storage did not respond while measuring the track"
            )
        except OSError as e:
            logger.warning("Refusing content for track %s: %s", asset_id, e)
            return None
        return self._streamed(storage, track_path, measured.size, mime_type)

    @staticmethod
    def _streamed(
        storage: FileStorage,
        track_path: str,
        size: int,
        mime_type: str,
        *,
        measured: bool = True,
    ) -> ContentInfo:
        """Content the server streams out of this module, read through the
        files its storage keeps open between ranges.

        @param measured Whether ``size`` was just measured, rather than taken
            from what the storage keeps (see :meth:`ReaderPool.lend`).
        """
        return ContentInfo(
            mime_type=mime_type,
            reader=lambda: storage.readers.lend(track_path, size, measured=measured),
            size=size,
            smb=storage.smb_url(track_path),
            cacheable=True,
        )

    async def list_favorite(
        self, type: SearchType, filter: str, offset: int = 0, limit: int = 50
    ) -> BrowseItemList:
        """One kind of favourite, the most recently marked first."""
        self._require_library()
        return await self._reads.run(
            self._browse_favourites,
            (type.value,),
            offset,
            limit,
            ListingFilter(text=filter),
        )

    async def get_favorite_ids(self) -> FavoriteIds:
        """Every favourite the library holds, by kind."""
        self._require_library()
        held = await self._reads.run(self.db_manager.favorite_ids)
        return FavoriteIds(
            tracks=[track_id(id) for id in held["track"]],
            albums=[album_id(id) for id in held["album"]],
            artists=[artist_id(id) for id in held["artist"]],
            playlists=[playlist_id(id) for id in held["playlist"]],
        )

    async def add_to_favorite(self, id: str):
        kind, item = self._favourite_of(id)
        marked = await asyncio.to_thread(
            self.db_manager.add_favorite, kind, item, time.time_ns() // 1_000_000
        )
        self._reads.forget()
        if not marked:
            raise LookupError(f"{self.display_name()} has no {kind} {item}")

    async def remove_from_favorite(self, id: str):
        kind, item = self._favourite_of(id)
        await asyncio.to_thread(self.db_manager.remove_favorite, kind, item)
        self._reads.forget()

    def _favourite_of(self, id: str) -> Tuple[str, str]:
        """The kind and library id of the item ``id`` names, refusing what
        cannot be a favourite."""
        self._require_library()
        entity = EntityId.from_string(id)
        if entity.id == LOOSE_TRACKS_ID:
            raise ValueError(f"{SINGLES_TITLE} cannot be a favourite")
        return entity.type.value, entity.id

    def _require_library(self) -> None:
        if not self.db_manager.is_good():
            raise SourceUnavailableError(f"{self.display_name()} is not ready yet")

    async def letter_index(
        self, catalog_id: EntityId, filter: Optional[FilterQuery] = None
    ) -> Optional[LetterIndex]:
        """Where each letter starts in Albums, Artists, Tracks or a folder."""
        endpoint = catalog_id.id
        section = SECTION_BY_ENDPOINT.get(endpoint)
        if endpoint == FILES_ENDPOINT or endpoint.startswith(FOLDER_ENDPOINT_PREFIX):
            listing = _listing_filter(or_unfiltered(filter), FOLDER_FILTERS)
            self._require_library()
            return await self._reads.run(self._folder_letters, endpoint, listing)
        if section is None or not section.letter_index:
            return None
        listing = _listing_filter(or_unfiltered(filter), section.filters)
        self._require_library()
        return _letter_index(
            await self._reads.run(self.db_manager.count_letters, section.kind, listing)
        )

    def _folder_letters(
        self, endpoint: str, filter: ListingFilter
    ) -> Optional[LetterIndex]:
        """The index of what :meth:`_folder_listing` lists; None for a folder
        outside the library, and for several music sources, which are listed
        as configured."""
        if endpoint == FILES_ENDPOINT:
            roots = self._library_roots()
            path = roots[0][0] if len(roots) == 1 else None
        else:
            path = self._library_folder(endpoint[len(FOLDER_ENDPOINT_PREFIX) :])
        if path is None:
            return None
        root = root_of(path, self._music_folders)
        return _letter_index(
            self.db_manager.count_folder_letters(path, filter, root),
            tracks=self.db_manager.list_folder_tracks(path, 0, 0, filter, root)[1],
        )

    async def list_filter_values(
        self,
        catalog_id: EntityId,
        field: str,
        offset: int = 0,
        limit: int = 50,
        q: str = "",
    ) -> FilterValueList:
        """The vocabulary of one of this catalog's VALUES fields."""
        declared = {spec.id for spec in _declared_filters(catalog_id.id)}
        if field not in declared:
            raise UnsupportedFilter(field, "not filterable here")

        if field == TYPE_FIELD:
            return await self._reads.run(
                self._type_values, offset, limit, q, catalog_id.id
            )
        if field == GENRE_FILTER.id:
            # A folder offers the genres found in it.
            folder = None
            if catalog_id.id.startswith(FOLDER_ENDPOINT_PREFIX):
                folder = self._library_folder(
                    catalog_id.id[len(FOLDER_ENDPOINT_PREFIX) :]
                )
                if folder is None:
                    return FilterValueList(
                        offset=offset, limit=limit, total=0, items=[]
                    )
            return await self._reads.run(self._genre_values, offset, limit, q, folder)
        if field == DECADE_FILTER.id:
            return await self._reads.run(self._decade_values, offset, limit, q)
        raise UnsupportedFilter(field, "has no vocabulary")

    def _decade_values(self, offset: int, limit: int, q: str) -> FilterValueList:
        wanted = q.strip().casefold()
        values = [
            FilterValue(id=str(decade), name=decade_label(decade), count=albums)
            for decade, albums in self.db_manager.list_album_decades()
            if wanted in decade_label(decade).casefold()
        ]
        return FilterValueList(
            offset=offset, limit=limit, total=len(values), items=values[offset : offset + limit]
        )

    def _genre_values(
        self, offset: int, limit: int, q: str, folder: Optional[str] = None
    ) -> FilterValueList:
        values, total = self.db_manager.list_album_genres(offset, limit, q, folder)
        return FilterValueList(
            offset=offset,
            limit=limit,
            total=total,
            items=[
                FilterValue(id=id, name=name, count=count)
                for id, name, count in values
            ],
        )

    def _type_values(
        self,
        offset: int,
        limit: int,
        q: str,
        endpoint: str,
    ) -> FilterValueList:
        """The kinds a catalog of several lists, in the order its sections appear.

        A kind holding nothing is left out, so the vocabulary and the sections
        agree on what the library contains.
        """
        wanted = q.strip().casefold()
        listed = {
            RECENT_ENDPOINT: RECENT_SECTIONS,
            FAVOURITES_ENDPOINT: FAVOURITE_SECTIONS,
        }.get(endpoint, LIBRARY_SECTIONS)
        sections = tuple(s for s in listed if wanted in s.title.casefold())
        totals = self._section_totals(sections)
        values = []
        for section in sections:
            total = totals[section.endpoint]
            if total:
                values.append(
                    FilterValue(id=section.kind, name=section.title, count=total)
                )
        return FilterValueList(
            offset=offset,
            limit=limit,
            total=len(values),
            items=values[offset : offset + limit],
        )

    async def tracks_to_add(
        self, entity_id: EntityId, limit: int
    ) -> Optional[List[EntityId]]:
        """A folder adds everything below it, though its listing shows only
        the level it is on. The library as a whole adds nothing: every
        source at once is more than one add should take."""
        if entity_id.type != EntityType.CATALOG:
            return None
        if entity_id.id == FILES_ENDPOINT:
            return []
        if not entity_id.id.startswith(FOLDER_ENDPOINT_PREFIX):
            return None
        path = self._library_folder(entity_id.id[len(FOLDER_ENDPOINT_PREFIX) :])
        if path is None:
            return []
        ids = await self._reads.run(self.db_manager.list_track_ids_under, path, limit)
        return [track_id(id) for id in ids]

    async def get(self, entity_id: EntityId) -> BrowseItem:
        """Get details for a specific entity by ID"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        return await self._reads.run(self._get, entity_id.type, entity_id.id)

    async def get_all(self, entity_ids: List[EntityId]) -> List[BrowseItem]:
        """Resolve many entities in one read: a queue is filled through here,
        and a read each would soon be refused as too many."""
        if not self.db_manager.is_good():
            raise SourceUnavailableError("The library is not available")
        return await self._reads.run(
            self._get_all, tuple((id.type, id.id) for id in entity_ids)
        )

    def _get_all(self, wanted: Tuple[Tuple[EntityType, str], ...]) -> List[BrowseItem]:
        tracks = {
            row["id"]: row
            for row in self.db_manager.get_tracks_by_ids(
                [id for type, id in wanted if type == EntityType.TRACK]
            )
        }
        items = []
        for type, id in wanted:
            try:
                if type != EntityType.TRACK:
                    items.append(self._get(type, id))
                elif id in tracks:
                    items.append(self._create_track_browse_item(tracks[id]))
            except HTTPException:
                pass  # No such entity: left out, as the contract has it.
            except ValidationError as e:
                logger.warning("Left out %s %s: %s", type.value, id, e)
        return items

    def _get(self, type: EntityType, id: str) -> BrowseItem:
        if type == EntityType.ALBUM:
            return self._album_get(id)
        elif type == EntityType.ARTIST:
            return self._artist_get(id)
        elif type == EntityType.TRACK:
            return self._track_get(id)
        elif type == EntityType.PLAYLIST:
            return self._playlist_get(id)
        elif type == EntityType.CATALOG and id.startswith(
            FOLDER_ENDPOINT_PREFIX
        ):
            return self._folder_get(id[len(FOLDER_ENDPOINT_PREFIX) :])
        else:
            logger.warning(f"Unsupported entity type: {type}")
            raise HTTPException(status_code=404, detail="Entity not found")

    def _folder_get(self, local_id: str) -> BrowseItem:
        """A folder of the library, as its parent lists it."""
        path = self._library_folder(local_id)
        if path is None:
            raise HTTPException(status_code=404, detail="Folder not found")
        summary = self.db_manager.get_folder_summary(path)
        return self._create_folder_browse_item(
            path,
            _root_name(path),
            summary,
            self.db_manager.get_folder_covers(path, COVER_CANDIDATES),
            self._contents_of([(path, summary)]).get(path),
        )

    def _album_get(self, id: str) -> BrowseItem:
        """Get album details"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        album = self.db_manager.get_album_by_id(id)
        if not album:
            logger.warning(f"Album not found: {id}")
            raise HTTPException(status_code=404, detail=f"Album not found: {id}")

        return self._create_album_browse_item(album)

    def _artist_get(self, id: str) -> BrowseItem:
        """Get artist details"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        artist = self.db_manager.get_artist_by_id(id)
        if not artist:
            logger.warning(f"Artist not found: {id}")
            raise HTTPException(status_code=404, detail=f"Artist not found: {id}")

        return self._create_artist_browse_item(artist)

    def _track_get(self, id: str) -> BrowseItem:
        """Get track details"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        track = self.db_manager.get_track_by_id(id)
        if not track:
            logger.warning(f"Track not found: {id}")
            raise HTTPException(status_code=404, detail=f"Track not found: {id}")

        return self._create_track_browse_item(track)

    def _playlist_get(self, id: str) -> BrowseItem:
        """Get playlist details"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        if id == LOOSE_TRACKS_ID:
            return self._loose_tracks_item()
        playlist = self.db_manager.get_playlist_by_id(id)
        if not playlist:
            logger.warning(f"Playlist not found: {id}")
            raise HTTPException(status_code=404, detail=f"Playlist not found: {id}")

        return self._create_playlist_browse_item(playlist)

    async def playlist_user_list(
        self, offset: int = 0, limit: int = 25
    ) -> BrowseItemList:
        """List user playlists"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return EmptyList(0, 0)

        return await self._reads.run(self._list_playlists, offset, limit)

    def _list_playlists(self, offset: int, limit: int) -> BrowseItemList:
        playlists, total = self.db_manager.list_kind("playlist", offset, limit)

        items = []
        for playlist in playlists:
            items.append(self._create_playlist_browse_item(playlist))

        return BrowseItemList(offset=offset, limit=limit, total=total, items=items)

    async def playlist_create(self, name: str, description: str) -> Playlist:
        """Create playlist"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")
        # Generate playlist ID using the name and system as creator
        playlist_id_str = generate_playlist_id(name, "localfiles_system")
        # Create the playlist record
        self.db_manager.create_playlist(
            playlist_id_str, name, description, "localfiles_system"
        )
        self._reads.forget()

        # Get the created playlist
        playlist = self.db_manager.get_playlist_by_id(playlist_id_str)
        if not playlist:
            logger.error(f"Failed to retrieve created playlist: {playlist_id_str}")
            raise HTTPException(status_code=500, detail="Failed to create playlist")

        owner = Owner(name="Local System", id=user_id("localfiles_system"))

        return Playlist(
            id=playlist_id(playlist_id_str),
            name=name,
            description=description,
            track_count=playlist.get("track_count", 0),
            # last_updated=playlist["last_updated"],
            owner=owner,
        )

    async def playlist_update(
        self, id: str, name: Optional[str], description: Optional[str]
    ) -> Playlist:
        """Update playlist"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        id = EntityId.from_string(id).id
        _check_playlist_writable(id)

        self.db_manager.update_playlist(id, name, description)
        self._reads.forget()
        playlist = self.db_manager.get_playlist_by_id(id)

        if not playlist:
            logger.warning(f"Playlist not found: {id}")
            raise HTTPException(status_code=404, detail=f"Playlist not found: {id}")

        owner = Owner(name="Local System", id=user_id("localfiles_system"))

        playlist_obj = Playlist(
            id=playlist_id(playlist["id"]),
            name=playlist["name"],
            description=playlist["description"],
            track_count=playlist.get("track_count", 0),
            # last_updated=playlist["last_updated"],
            owner=owner,
        )

        # Add image if available
        image_path = self._get_playlist_image_urls(playlist["id"])
        if image_path:
            playlist_obj.image = image_path

        return playlist_obj

    async def playlist_delete(self, id: str):
        """Delete playlist"""
        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            return

        id = EntityId.from_string(id).id
        _check_playlist_writable(id)

        self.db_manager.delete_playlist(id)
        self._reads.forget()

    async def playlist_add_tracks(
        self, id: str, track_ids: List[str], allow_duplicates: bool = False
    ) -> Playlist:
        """Add tracks to playlist"""

        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        id = EntityId.from_string(id).id
        _check_playlist_writable(id)

        # Add tracks to the playlist
        tracks_added = self.db_manager.add_tracks_to_playlist(
            id,
            [EntityId.from_string(track_id).id for track_id in track_ids],
            allow_duplicates,
        )

        # Generate playlist cover image if tracks were added
        if tracks_added > 0:
            image_url = self._generate_playlist_cover(id)
            if image_url:
                self.db_manager.update_playlist_image(id, image_url)
        self._reads.forget()

        # Get updated playlist
        playlist = self.db_manager.get_playlist_by_id(id)

        if not playlist:
            logger.warning(f"Playlist not found: {id}")
            raise HTTPException(status_code=404, detail=f"Playlist not found: {id}")

        owner = Owner(name="Local System", id=user_id("localfiles_system"))

        # Create Playlist object
        playlist_obj = Playlist(
            id=playlist_id(playlist["id"]),
            name=playlist["name"],
            description=playlist["description"],
            track_count=playlist.get("track_count", 0),
            # duration=playlist.get("duration", 0),
            # last_updated=playlist["last_updated"],
            owner=owner,
        )

        # Add image if available
        image_path = self._get_playlist_image_urls(playlist["id"])
        if image_path:
            playlist_obj.image = image_path

        return playlist_obj

    def _generate_playlist_cover(self, playlist_id: str) -> Optional[str]:
        """Compose a playlist's cover from its first albums' covers, saved
        under the playlist's id.

        @return The playlist id the cover is saved under, or None when none
            of those albums has a cover to compose from.
        """
        album_ids = self.db_manager.get_playlist_track_album_ids(
            playlist_id, limit=COVER_CANDIDATES
        )
        sources = [
            artwork_file(self.artwork_path, "album", album_id, "large")
            for album_id in album_ids
        ]
        cover = compose_cover([source for source in sources if source.exists()])
        if cover is None:
            logger.warning(f"No album covers in playlist {playlist_id} to compose")
            return None
        saved = store_decoded_image(cover, self.artwork_path, playlist_id, "playlist")
        return playlist_id if saved is ArtworkSave.SAVED else None

    async def playlist_remove_tracks(
        self, id: str, playlist_track_ids: List[str]
    ) -> Playlist:
        """Remove tracks from playlist"""

        if not self.db_manager.is_good():
            logger.warning("Database is not initialized or corrupted")
            raise HTTPException(status_code=503, detail="Database service unavailable")

        _check_playlist_writable(id)
        self.db_manager.remove_tracks_from_playlist(id, playlist_track_ids)
        self._reads.forget()
        playlist = self.db_manager.get_playlist_by_id(id)

        if not playlist:
            logger.warning(f"Playlist not found: {id}")
            raise HTTPException(status_code=404, detail=f"Playlist not found: {id}")

        owner = Owner(name="Local System", id=user_id("localfiles_system"))

        playlist_obj = Playlist(
            id=playlist_id(playlist["id"]),
            name=playlist["name"],
            description=playlist["description"],
            track_count=playlist.get("track_count", 0),
            # duration=playlist.get("duration", 0),
            # last_updated=playlist["last_updated"],
            owner=owner,
        )

        # Add image if available
        image_path = self._get_playlist_image_urls(playlist["id"])
        if image_path:
            playlist_obj.image = image_path

        return playlist_obj

    def _create_track_metadata(self, track: Dict) -> Track:
        """Create a Track object from database data"""
        loose = track["album_id"] == LOOSE_TRACKS_ID
        # Create album object
        album = Album(
            id=album_id(track["album_id"]),
            title=SINGLES_TITLE if loose else track["album_title"],
            year=plausible_year(track.get("album_year")),
            artist=Artist(
                id=artist_id(track["artist_id"]),
                name=artist_display_name(track["artist_name"]),
            ),
        )

        # Enriched genres, when the query joined them in (album_genre). Carried
        # on the card so clients — and the server's suggestion attestation —
        # can see what the track is without another lookup.
        album.genres = [
            Genre(id=genre_id(fold_for_match(part)), name=part)
            for part in genre_parts(track.get("album_genre"))
        ]

        if "album_image_url" in track:
            album_cover = self._resource_image_urls("album", track["album_image_url"])
        else:
            album_cover = self._get_album_image_urls(track["album_id"])
        own_cover = self._get_track_image_urls(track)
        # A single has no album cover; older clients read its own from there.
        if loose:
            album_cover = album_cover or own_cover
        if album_cover:
            album.image = album_cover

        # Create Track object
        track_obj = Track(
            id=track_id(track["id"]),
            title=track["title"],
            duration=track["duration"],
            track_number=track.get("track_number"),
            disc_number=track.get("disc_number"),
            album=album,
            image=own_cover or album_cover,
            **stored_format(track),
            **self._file_of(track),
        )

        # Add performer if available
        track_obj.performer = Artist(
            id=artist_id(track["artist_id"]),
            name=artist_display_name(track["artist_name"]),
        )

        for field in (
            "replaygain_gain",
            "replaygain_peak",
            "replaygain_album_gain",
            "replaygain_album_peak",
        ):
            if track.get(field) is not None:
                setattr(track_obj, field, track[field])

        # Add playlist track ID if available (for playlist contexts)
        if track.get("playlist_track_id"):
            track_obj.playlist_track_id = track["playlist_track_id"]

        return track_obj

    def _file_of(self, track: Dict) -> Dict[str, Any]:
        """The track's file, and the library folder listing it, as ``Track``
        takes them; the folder only while a music source still holds it."""
        path = track.get("file_path")
        if not path:
            return {}
        folder = os.path.dirname(path)
        if root_of(folder, self._music_folders) is None:
            return {"file_path": path}
        return {"file_path": path, "folder_id": folder_id(folder)}

    def _create_track_browse_item(self, track: Dict) -> BrowseItem:
        """Create a BrowseItem for a track"""
        track_metadata = self._create_track_metadata(track)

        return BrowseItem(
            id=track_id(track["id"]),
            name=track["title"],
            can_browse=False,
            can_add=True,
            subname=track["artist_name"],
            track=track_metadata,
        )

    def _loose_tracks_item(self) -> BrowseItem:
        count, duration = self.db_manager.get_album_track_totals(LOOSE_TRACKS_ID)
        subtitle = _counted(count, "loose track")
        item = self._create_playlist_browse_item(
            {
                "id": LOOSE_TRACKS_ID,
                "name": SINGLES_TITLE,
                "description": subtitle,
                "track_count": count,
                "last_updated": 0,
            }
        )
        square = catalog_image("tracks").thumbnail
        item.playlist.image = CoverImage(
            thumbnail=square, small=square, large=square, aspect_ratio=1.0
        )
        item.playlist.duration = duration
        item.subname = subtitle
        item.can_add = count > 0
        return item

    def _create_album_browse_item(self, album: Dict) -> BrowseItem:
        """Create a BrowseItem for an album"""
        if album["id"] == LOOSE_TRACKS_ID:
            return self._loose_tracks_item()
        title = album["title"]
        # Create album object
        album_obj = Album(
            id=album_id(album["id"]),
            title=title,
            duration=album.get("duration", 0),
            track_count=album.get("track_count", 0),
            year=plausible_year(album.get("year")),
            artist=Artist(
                id=artist_id(album["artist_id"]),
                name=artist_display_name(album["artist_name"]),
            ),
        )

        # Add image if available
        cover_path = self._get_album_image_urls(album["id"])
        if cover_path:
            album_obj.image = cover_path

        sections_obj = [
            BrowseItem(
                id=album_id(album["id"]),
                name="Tracks",
                can_browse=True,
                can_add=False,
                catalog=Catalog(
                    id=album_id(album["id"]),
                    title=title,
                    preview_config=Preview(
                        type=PreviewType.TILE_NUMBERED,
                        content_type=PreviewContentType.TRACK,
                        items_count=15,
                        rows_count=1,
                        card_size=CardSize.SMALL,
                    ),
                ),
            )
        ]

        return BrowseItem(
            id=album_id(album["id"]),
            name=title,
            can_browse=True,
            can_add=True,
            subname=album["artist_name"],
            album=album_obj,
            sections=sections_obj,
        )

    def _create_folder_browse_item(
        self,
        path: str,
        name: str,
        summary: FolderSummary,
        covers: List[Tuple[str, str]],
        contents: Optional[CatalogContents],
        subname: Optional[str] = None,
    ) -> BrowseItem:
        """A folder as a catalog in the folder layout. Adding it takes
        every track below it, subfolders included.

        @param subname In place of how many tracks are under it."""
        id = folder_id(path)
        return BrowseItem(
            id=id,
            name=name,
            can_browse=True,
            can_add=summary.total_tracks > 0,
            subname=subname or _counted(summary.total_tracks, "track"),
            catalog=Catalog(
                id=id,
                title=name,
                image=self._folder_covers.cover_of(path, covers),
                description=_folder_description(summary),
                filters=FOLDER_FILTERS,
                preview_config=_folder_preview(),
                letter_index=True,
                contents=contents,
            ),
        )

    def _create_artist_browse_item(self, artist: Dict) -> BrowseItem:
        """Create a BrowseItem for an artist"""
        artist_obj = Artist(
            id=artist_id(artist["id"]),
            name=artist_display_name(artist["name"]),
            album_count=artist.get("album_count") or None,
            loose_track_count=artist.get("loose_track_count") or None,
            image=self._get_artist_image_urls(artist),
        )

        sections_obj = [
            BrowseItem(
                id=catalog_id(f"tracks-{artist['id']}"),
                name="Recent Tracks",
                can_browse=True,
                can_add=False,
                catalog=Catalog(
                    id=catalog_id(f"tracks-{artist['id']}"),
                    title=artist["name"],
                    preview_config=Preview(
                        type=PreviewType.TILE,
                        content_type=PreviewContentType.TRACK,
                        items_count=15,
                        rows_count=1,
                        card_size=CardSize.SMALL,
                    ),
                ),
            ),
            BrowseItem(
                id=artist_id(artist["id"]),
                name="Albums",
                can_browse=True,
                can_add=False,
                catalog=Catalog(
                    id=artist_id(artist["id"]),
                    title=artist["name"],
                    preview_config=Preview(
                        type=PreviewType.IMAGE_TEXT,
                        content_type=PreviewContentType.ALBUM,
                        items_count=10,
                        rows_count=1,
                        card_size=CardSize.SMALL,
                    ),
                ),
            ),
        ]

        return BrowseItem(
            id=artist_id(artist["id"]),
            name=artist["name"],
            can_browse=True,
            can_add=False,
            artist=artist_obj,
            sections=sections_obj,
        )

    def _create_playlist_browse_item(self, playlist: Dict) -> BrowseItem:
        """Create a BrowseItem for a playlist"""

        owner = Owner(name="Local System", id=user_id("localfiles_system"))

        # Create playlist object
        playlist_obj = Playlist(
            id=playlist_id(playlist["id"]),
            name=playlist["name"],
            description=playlist["description"],
            track_count=playlist.get("track_count", 0),
            owner=owner,
        )

        # Add image if available
        image_path = self._get_playlist_image_urls(playlist["id"])
        if image_path:
            playlist_obj.image = image_path

        sections_obj = [
            BrowseItem(
                id=playlist_id(playlist["id"]),
                name="Tracks",
                can_browse=True,
                can_add=False,
                catalog=Catalog(
                    id=playlist_id(playlist["id"]),
                    title=playlist["name"],
                    preview_config=Preview(
                        type=PreviewType.TILE,
                        content_type=PreviewContentType.TRACK,
                        items_count=15,
                        rows_count=1,
                        card_size=CardSize.SMALL,
                    ),
                ),
            )
        ]

        return BrowseItem(
            id=playlist_id(playlist["id"]),
            name=playlist["name"],
            can_browse=True,
            can_add=True,
            subname=f"{playlist.get('track_count', 0)} tracks",
            timestamp=playlist["last_updated"],
            playlist=playlist_obj,
            sections=sections_obj,
        )

    def _resource_image_urls(
        self, entity_type: str, image_url: Optional[str]
    ) -> Optional[CoverImage]:
        """/resource/ URLs for a saved image set, or None if it doesn't exist."""
        if not image_url:
            return None
        image_base = image_url.replace(".jpg", "")
        # The largest size is written last, so its time stands for the set.
        large = artwork_file(self.artwork_path, entity_type, image_base, "large")
        try:
            written = large.stat().st_mtime_ns
        except OSError:
            return None
        return served_cover(entity_type, image_base, written)

    def _get_album_image_urls(self, album_id: str) -> Optional[CoverImage]:
        """Get image URLs for an album"""
        album = self.db_manager.get_album_by_id(album_id)
        return self._resource_image_urls(
            "album", album.get("image_url") if album else None
        )

    def _get_track_image_urls(self, track: Dict) -> Optional[CoverImage]:
        """Track-level cover: a single on unknown_album carries its own art."""
        return self._resource_image_urls("track", track.get("image_url"))

    def _get_artist_image_urls(self, artist: Dict) -> Optional[CoverImage]:
        """An artist's picture, or a mosaic of its covers when no source had
        one."""
        own = self._resource_image_urls("artist", artist.get("image_url"))
        if own is not None:
            return own
        artist_id = artist["id"]
        covers = self._covers_of_artist(artist_id)
        return self._artist_covers.cover_of(artist_id, covers) if covers else None

    def _get_playlist_image_urls(self, playlist_id: str) -> Optional[CoverImage]:
        """Get image URLs for a playlist"""
        playlist = self.db_manager.get_playlist_by_id(playlist_id)
        return self._resource_image_urls(
            "playlist", playlist.get("image_url") if playlist else None
        )

    async def get_resource_path(self, id: str) -> str | None:
        """Get full path to a resource"""
        if id.startswith(ART_PREFIX):
            return catalog_art_path(id)
        if id.startswith(f"{FOLDER_ART}/"):
            return await self._folder_covers.path_of(id)
        if id.startswith(f"{ARTIST_ART}/"):
            return await self._artist_covers.path_of(id)
        resource_path = (self.artwork_path / id).resolve()
        if not resource_path.is_relative_to(self.artwork_path):
            return None
        if resource_path.exists():
            return resource_path.as_posix()
        return await asyncio.to_thread(self._current_cover, id)

    def _current_cover(self, resource: str) -> Optional[str]:
        """What a link kept in the queue or a collection shows once its
        cover is gone: the cover its album or track shows now."""
        match = _COVER_RESOURCE.fullmatch(resource)
        if match is None:
            return None
        kind, entity_id, size = match.groups()
        current = self.db_manager.current_cover_of(kind, entity_id)
        if current is None:
            return None
        path = artwork_file(self.artwork_path, *current, size)
        return path.as_posix() if path.exists() else None

    async def request_rescan(self) -> None:
        """Ask the existing librarian to perform its normal folder check."""
        if self._scan_control is None or not self._librarian_alive():
            raise RuntimeError("The library indexer is unavailable")
        self._scan_control.request()

    async def get_indexer_status(self) -> dict:
        """Return pipeline counters and the indexing stage's folder-check state."""
        from .embedder.embedder_db import AsyncEmbedderDb
        from .enricher.enricher_db import AsyncEnricherDb
        from .indexer.indexer_db import AsyncIndexerDb
        from .worker_utils import stage_status

        result: dict = {}

        try:
            scan = await AsyncIndexerDb(self.config).get_scan_progress()
        except Exception as e:
            logger.warning("get_indexer_status: scan progress failed: %s", e)
            scan = None
        control = self._scan_control
        available = bool(
            control and control.available.is_set() and self._librarian_alive()
        )
        scanning = bool(available and control.scanning.is_set())
        scan = scan or {}
        # Checking unchanged paths is activity, but creates no indexing work.
        total = scan.get("total", 0) if scanning and scan.get("changed", 0) else 0
        result["indexing"] = {
            **stage_status(total, done=min(scan.get("processed", 0), total)),
            "available": available,
            "scan_pending": bool(available and control.pending.is_set()),
            "scanning": scanning,
            "last_scan_at": scan.get("last_scan_at"),
        }
        # Zero between scans, so a settled library's counts stay as they are.
        organizing = scan.get("organizing") or {}
        organizing_total = organizing.get("total", 0) if scanning else 0
        result["organizing"] = stage_status(
            organizing_total, done=min(organizing.get("done", 0), organizing_total)
        )

        if self.config.enricher.enabled:
            try:
                result["enrichment"] = await AsyncEnricherDb(
                    self.config
                ).get_enrichment_coverage()
            except Exception as e:
                logger.warning("get_indexer_status: enrichment failed: %s", e)

        # Only when embedding jobs actually drain: with AI search off there
        # is no embedder at all, so leftover jobs would report as pending
        # forever — a never-finishing "Preparing AI search" stage that also
        # blocks suggestion attestation.
        if self.config.ai_search.enabled:
            try:
                result.update(
                    await AsyncEmbedderDb(self.config).get_embedding_coverage()
                )
            except Exception as e:
                logger.warning(
                    "get_indexer_status: embedding coverage failed: %s", e
                )

        return result
