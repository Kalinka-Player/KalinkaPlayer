import asyncio

from pydantic import BaseModel, PositiveInt, NonNegativeInt, ConfigDict, Field, model_validator
from enum import Enum
from typing import (
    Awaitable,
    BinaryIO,
    Callable,
    FrozenSet,
    List,
    Optional,
    Protocol,
    runtime_checkable,
)

from .datamodel import (
    BrowseItem,
    EntityId,
    Playlist,
    Track,
    BrowseItemList,
    FavoriteIds,
    LetterIndex,
    EmptyList,
    Preview,
)
from .filters import FilterQuery, FilterValueList
from .live_content import LiveContent
from .live_audio import LiveAudioRef, LivePolicy
from .transcoder import SmbAccount

class SourceUnavailableError(RuntimeError):
    """A track's backing storage is temporarily unreachable.

    Raised by :meth:`InputModule.get_track_source`,
    :meth:`InputModule.get_content_info` or a track's ``source_retriever``
    when the content exists but cannot be served right now — an unmounted
    network share, an offline backend, a service still signing in. Distinct
    from a missing asset: callers should surface it as a transient condition (the
    server answers a content fetch with 503 rather than 404). The message is
    shown to users, so keep it presentable.
    """


class ModuleAsset(BaseModel):
    """
    Content the server fetches from the module and serves on its behalf.

    The module names an asset; the server owns the URL clients and renderers
    are given, and binds it to an address the fetcher can actually reach. A
    module must never build that URL itself — it cannot know which of the
    server's interfaces the fetcher is on.

    The module must be able to resolve ``asset_id`` through
    :meth:`InputModule.get_content_info`.

    Attributes:
        module (str): The owning module's :meth:`InputModule.module_name`
        asset_id (str): Module-minted id, opaque to the server and usable as a
                        single URL path segment
    """

    module: str
    asset_id: str


class DirectUrl(BaseModel):
    """
    An absolute URL the fetcher retrieves for itself, untouched by the server.

    For content already served somewhere reachable — a CDN, a public stream.
    The URL must be absolute and Range-capable, since a renderer seeks by
    asking for byte ranges.

    Attributes:
        url (str): The absolute streaming URL
    """

    url: str


class SmbUrl(BaseModel):
    """SDK 3.30: a file on an SMB share, ``smb://host[:port]/share/path``.

    No renderer reads one, so the server hands it to its transcoder, and a
    track that has nothing else plays only while that is running. A module that
    can read the share itself offers it in ``ContentInfo.smb`` instead, beside
    a reader. The path is as the share spells it, never percent-encoded.
    """

    # A refused URL may carry a password, and the error is logged.
    model_config = ConfigDict(hide_input_in_errors=True)

    url: str = Field(pattern=r"^smb://[^/@]+/[^/]+/.+")
    #: None reads the share as a guest. Never written out with the model.
    account: Optional[SmbAccount] = Field(default=None, exclude=True)


class DiscImage(BaseModel):
    """An original file and the track's half-open interval of decoded frames."""

    asset: ModuleAsset
    format: str
    audio_codec: Optional[str] = None
    start_frame: NonNegativeInt
    # The renderer protocol encodes frames as uint64 and the rate as uint32.
    end_frame: PositiveInt = Field(lt=1 << 64)
    sample_rate_hz: PositiveInt = Field(lt=1 << 32)

    @model_validator(mode="after")
    def _check_frames(self) -> "DiscImage":
        if self.end_frame <= self.start_frame:
            raise ValueError("A track must contain at least one frame")
        return self


class TrackSource(BaseModel):
    """
    Where a track's audio comes from, and in what format.

    Attributes:
        source (ModuleAsset | DirectUrl | SmbUrl): Server-proxied asset, an
            absolute URL, or (SDK 3.30) a file on a share
        format (str): Source format used to select the renderer decoder (e.g.,
            "flac", "audio/mp4", "application/dash+xml").
        audio_codec (Optional[str]): SDK 3.19. Encoded audio codec for display
            (e.g., "flac", "aac"), independent of the container or transport.
            Omit when unknown; never change format just to alter a label.
        sequential (bool): SDK 3.5. The resource plays from its first byte
            only and cannot be reopened at another offset: after a seek or a
            lost renderer the plugin makes a new one. Plays only through
            DirectPlayback, which never seeks it; the play queue refuses it.
        timeline_offset_ms (int): SDK 3.5. Where a sequential resource starts
            in its track, added to the position clients are shown. Only for a
            sequential source.
        disc_image (DiscImage): SDK 3.29. An alternative for renderers that can
            seek and stop at exact frame boundaries. The ordinary source
            must still play just this track on older renderers.
        sample_rate (Optional[int]): SDK 3.30. In Hz. When left out, the play
            queue takes the Track's if the module has ``FIXED_TRACK_FORMAT``.
    """

    source: ModuleAsset | DirectUrl | SmbUrl | LiveAudioRef
    format: str
    audio_codec: Optional[str] = None
    sequential: bool = False
    timeline_offset_ms: NonNegativeInt = 0
    live_policy: Optional[LivePolicy] = None
    disc_image: Optional[DiscImage] = None
    sample_rate: Optional[PositiveInt] = None

    @model_validator(mode="after")
    def _offset_only_when_sequential(self) -> "TrackSource":
        if self.disc_image is not None and self.sequential:
            raise ValueError("A disc image requires seekable playback")
        if isinstance(self.source, LiveAudioRef):
            if not self.sequential or self.timeline_offset_ms:
                raise ValueError(
                    "live audio is sequential and always starts at the live edge"
                )
            if self.live_policy is None:
                raise ValueError("live audio requires an explicit latency policy")
        elif self.live_policy is not None:
            raise ValueError("live_policy applies only to a live audio source")
        if self.timeline_offset_ms and not self.sequential:
            raise ValueError("timeline_offset_ms applies only to a sequential source")
        return self


class ContentInfo(BaseModel):
    """
    What the server needs to serve one asset of a module's content.

    The module says how the bytes can be reached, in one of two ways, and
    the server answers byte-range requests either way. ``local_path`` is
    preferred where it applies: the kernel serves the file and nothing is
    copied through this process. ``reader`` is for content only the module
    can reach — a share it speaks to itself, an object store — and needs
    ``size``, because a renderer reads the stream length out of
    ``Content-Range`` and cannot seek without it.

    Attributes:
        mime_type (str): Content-Type to serve the asset as
        local_path (Optional[str]): A file the server may read directly.
        reader (Optional[Callable[[], BinaryIO]]): Opens the asset for
            reading. Called once per request and given back a fresh,
            seekable, binary stream each time; the server closes it. A read
            may return fewer bytes than asked for; only an empty one is the
            end. Ignored when ``local_path`` is set.
        size (Optional[int]): Byte length. Required alongside ``reader``;
            the server measures a local file for itself.
        smb (Optional[SmbUrl]): SDK 3.30. Where the same file is on a share,
            for the transcoder to read without going through the module. Only
            ever beside ``reader``, which everything else is served from.
        cacheable (bool): Whether the server may hold on to these bytes.
        live (Optional[LiveContent]): SDK 3.5. A resource still being
            produced, read through asynchronous readers outside the module
            call budget. Takes precedence over ``local_path`` and ``reader``.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    mime_type: str
    local_path: Optional[str] = None
    reader: Optional[Callable[[], BinaryIO]] = None
    size: Optional[int] = None
    smb: Optional[SmbUrl] = None
    cacheable: bool = False
    live: Optional[LiveContent] = None


class TrackInfo(BaseModel):
    """
    Complete track information including metadata and source retrieval.

    This class provides all the information needed to play a track, including
    a callable that can retrieve the actual audio source when needed.

    Attributes:
        id (EntityId): Unique identifier for the track
        source_retriever: Callable[[], Awaitable[TrackSource]]: Function that returns the track's audio source
        metadata (Optional[Track]): Track metadata (title, artist, album, etc.)
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: EntityId
    source_retriever: Callable[[], Awaitable[TrackSource]]
    metadata: Optional[Track]


class SearchType(str, Enum):
    """
    Enumeration of searchable content types within input modules.

    Values:
        album: Search for albums
        track: Search for individual tracks
        playlist: Search for playlists
        artist: Search for artists
    """

    album = "album"
    track = "track"
    playlist = "playlist"
    artist = "artist"


class ModuleCapability(str, Enum):
    """
    Optional calls an input module answers, and promises it makes about the
    calls every module answers, as :meth:`InputModule.capabilities` reports
    them. Browsing and name search are what make a module a module, so they
    are not listed. The value is the name clients read in ``/server/modules``.

    Values:
        AI_SEARCH: :meth:`InputModule.ai_search` answers natural-language queries
        CATALOGS: SDK 3.14. The module's root, listed by the server's browse
            root, leads to catalogs a client may offer on its home screen and
            pin with filters. Never inferred from :meth:`InputModule.browse`,
            which a receiver implements without having a catalog to show.
        RANKED_SEARCH: SDK 3.22. :meth:`InputModule.search` returns each kind's
            hits best first, by the source's own relevance, so the server keeps
            that order. Without it the server orders hits by how their names
            answer the query, which suits a source listing them alphabetically.
        CONTINUATION: SDK 3.24. :meth:`InputModule.continue_queue` proposes
            tracks that carry on from the module's queued ones, for the
            server's Keep playing and for a listener's "more like this".
        FAVORITES: SDK 3.24. The module keeps the listener's favourite tracks,
            albums, artists and playlists: :meth:`InputModule.add_to_favorite`
            and :meth:`InputModule.remove_from_favorite` change them, and
            :meth:`InputModule.get_favorite_ids` and
            :meth:`InputModule.list_favorite` read them back. Report it only
            while marking sticks, as while an account is signed in: a client
            offers to mark an item only of a source that does, and the server
            asks no other.
        FIXED_TRACK_FORMAT: SDK 3.28. The format the module's tracks state
            (``Track.mime_type`` and the three fields beside it) is each
            track's own, as a file's is, and holds for as long as the track
            does, so the server keeps it with a track it queues or collects.
            Without it a format is taken to follow the module's settings or
            the listener's account, as a streaming service's does: the server
            passes it on in listings and drops it from a track it keeps,
            where it would outlive the setting that chose it.
    """

    AI_SEARCH = "ai_search"
    CATALOGS = "catalogs"
    RANKED_SEARCH = "ranked_search"
    CONTINUATION = "continuation"
    FAVORITES = "favorites"
    FIXED_TRACK_FORMAT = "fixed_track_format"


class ContinuationRequest(BaseModel):
    """
    SDK 3.24. What :meth:`InputModule.continue_queue` is asked to carry on
    from. Every id is one of the asked module's own track ids
    (``EntityId.id``); the server never passes another source's tracks.

    Attributes:
        seeds: The module's tracks the listener heard last, oldest first and
            the one playing now last. What to continue from.
        avoid: Tracks the listener turned down this session. Never propose
            them, and prefer tracks that do not sound like them.
        exclude: Tracks already in the queue. Never propose them.
        count: The most tracks to propose.
    """

    model_config = ConfigDict(frozen=True)

    seeds: List[str]
    avoid: List[str] = []
    exclude: List[str] = []
    count: PositiveInt = 1


@runtime_checkable
class InputModule(Protocol):
    """
    Protocol for Kalinka audio input modules.

    This protocol defines the interface that all input modules must implement to provide
    audio content to the Kalinka player system. Input modules can represent various
    audio sources such as streaming services, local files, radio stations, etc.

    Each input module is responsible for:
    - Browsing and searching audio content
    - Keeping the listener's favourites, where it reports that it does
    - Handling playlists
    - Providing track metadata and playback sources
    - Declaring what its catalogs can be filtered by, and honouring it

    Implementations subclass this protocol rather than matching it
    structurally: methods added in later 3.x releases ship a default body,
    which only a subclass inherits.

    The server allows three seconds per call. It allows eight seconds for
    :meth:`get_track_source` and for My Library's :meth:`search` and
    :meth:`ai_search`. It cancels any call that overruns its deadline and
    treats it as failed.
    Implementations must return within that budget: configure backend HTTP
    timeouts to fail fast, don't retry requests that already timed out, and
    never run provisioning or other long work inline in a request path
    (start it in the background and return what is available).
    """

    def module_name(self) -> str:
        """
        Return the unique name identifier for this input module.

        Returns:
            str: A unique string identifier for this module (e.g., "spotify", "localfiles")
        """
        ...

    def display_name(self) -> str:
        """
        Return a short, human-friendly name for this source, shown in section
        headers (e.g. "My Library", "Jamendo"). Defaults to module_name().

        Returns:
            str: The display name for this source
        """
        return self.module_name()

    async def ai_search(self, query: str, offset: int = 0, limit: int = 50) -> BrowseItemList:
        """
        Search using natural language / AI / semantic interpretation.

        Unlike search(), no content type is specified — the module decides
        what kinds of results are relevant. Default returns an empty list.

        Args:
            query (str): A natural language query (e.g. "upbeat 90s rock for a road trip")
            offset (int): Pagination offset. Defaults to 0.
            limit (int): Max results to return. Defaults to 50.

        Returns:
            BrowseItemList: Matching items, possibly mixed types via .sections

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        return EmptyList(offset, limit)

    async def continue_queue(self, request: ContinuationRequest) -> List[str]:
        """
        SDK 3.24. Propose tracks that carry playback on from ``request.seeds``.

        The server asks when the queue reaches its last track while its
        Keep playing setting is on, and when a listener asks for more like the
        current track. It resolves the ids, drops any already queued, and
        appends the rest itself: the module never adds to the queue. Asked
        only of a module that reports :attr:`ModuleCapability.CONTINUATION`.
        Default proposes nothing.

        Args:
            request (ContinuationRequest): The module's own queued tracks to
                continue from, those to steer away from, and how many to give.

        Returns:
            List[str]: Track ids of this module, best first, at most
            ``request.count``; empty when nothing fits.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        return []

    def capabilities(self) -> FrozenSet[ModuleCapability]:
        """
        The optional calls this module answers as it runs now.

        Report a capability only while its call can answer: a module that
        implements ai_search behind a setting leaves AI_SEARCH out while the
        setting is off. Read when the server lists the modules anew — after
        a health check finds a change, or a setting is saved — not on each
        listing request, so a capability that changes on its own shows with
        the module's next state change. Keep it cheap.

        The default reports AI_SEARCH when the module overrides
        :meth:`ai_search`, which is what servers before SDK 3.13 inferred,
        and never CATALOGS: a module that has catalogs to show says so.
        """
        if type(self).ai_search is not InputModule.ai_search:
            return frozenset({ModuleCapability.AI_SEARCH})
        return frozenset()

    def root_preview(self) -> Optional[Preview]:
        """
        SDK 3.22. How a client lays out this module's root, sent as the
        ``preview_config`` of its entry in the server's browse root: an
        ``IMAGE_TEXT`` preview opens it as cards, say. Asked each time the
        browse root is listed, so keep it cheap.

        Returns:
            Optional[Preview]: The root's layout; None, the default, leaves
            it to the client.
        """
        return None

    async def search(
        self, type: SearchType, query: str, offset=0, limit=50
    ) -> BrowseItemList:
        """
        Search for content within this input module.

        Args:
            type (SearchType): The type of content to search for (album, track, playlist, artist)
            query (str): The search query string
            offset (int, optional): Number of results to skip for pagination. Defaults to 0.
            limit (int, optional): Maximum number of results to return. Defaults to 50.

        Returns:
            BrowseItemList: A list of matching items found by the search

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        ...

    async def browse(
        self,
        entity_id: EntityId,
        offset: PositiveInt = 0,
        limit: PositiveInt = 50,
        filter: Optional[FilterQuery] = None,
    ) -> BrowseItemList:
        """
        Browse content within a specific entity (e.g., album contents, artist's albums).

        Args:
            entity_id (EntityId): The ID of the entity to browse into. Use "kalinka:<device_name>:catalog:root"
                                 to access the root level of the module.
            offset (PositiveInt, optional): Number of results to skip for pagination. Defaults to 0.
            limit (PositiveInt, optional): Maximum number of results to return. Defaults to 50.
            filter (FilterQuery, optional): Constraints to satisfy, addressed by
                the field ids this entity's Catalog declared in ``filters``.
                None is the unconstrained listing.

        Returns:
            BrowseItemList: A list of items contained within the specified entity,
                narrowed by ``filter``. ``total`` counts the filtered listing, so
                pagination stays meaningful under a filter.

        Raises:
            UnsupportedFilter: If ``filter`` carries a field this entity did not
                declare, or an operation this source cannot honour. Never drop a
                constraint instead — a listing that looks filtered but is not is
                worse than an error.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        ...

    async def get_track_info(self, track_ids: List[str]) -> List[TrackInfo]:
        """
        Retrieve detailed track information including playback sources.

        Provides both metadata and a callable to get the audio source. The
        default :meth:`get_track_source` plays a track through this, so a
        module that does not override that must answer here for every track
        it can play.

        Args:
            track_ids (List[str]): List of track IDs to get information for

        Returns:
            List[TrackInfo]: List of track information objects containing
                     metadata and source retrievers for each requested track, suitable to insert into the play queue.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        ...

    async def get_track_source(self, track_id: str) -> TrackSource:
        """
        Resolve where one of this module's tracks plays from (SDK 3.8+).

        The server asks each time the track is about to play — never when it
        is queued or restored — so the play queue holds a track while its
        module is still starting, offline or switched off, and a source that
        expires is fetched afresh for every play.

        The default looks the track up through :meth:`get_track_info` and
        calls its ``source_retriever``, so a module written for an earlier
        SDK plays as before. Override it to answer from the id alone.

        Args:
            track_id (str): The track's id within this module

        Returns:
            TrackSource: Where the track's audio is, and in what format

        Raises:
            SourceUnavailableError: The track exists but cannot be served
                right now; the server shows the message to the user.
            LookupError: This module has no such track.

        Must complete within 8 seconds, longer than the other calls: it may
        wait on storage or a backend, and allows one retry in the module.
        """
        for info in await self.get_track_info([track_id]):
            if info.id.id == track_id:
                return await info.source_retriever()
        raise LookupError(f"Track {track_id} not found in {self.module_name()}")

    async def get_content_info(self, asset_id: str) -> Optional[ContentInfo]:
        """
        Resolve an asset this module asked the server to serve for it.

        Called on every fetch of a :class:`ModuleAsset` this module named — so
        this is where access is granted or refused, not only where the source
        was first handed out. Return None for an id that is unknown, gone, or
        no longer permitted; the server answers 404 and never learns why.

        Modules that hand out only :class:`DirectUrl` need not implement this.

        Args:
            asset_id (str): The id from the ModuleAsset

        Returns:
            Optional[ContentInfo]: How to serve the asset, or None

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract) — it answers metadata, while
        the bytes are served by the server afterwards.
        """
        return None

    async def list_favorite(
        self, type: SearchType, filter: str, offset: int = 0, limit: int = 50
    ) -> BrowseItemList:
        """
        List the listener's favourites of one kind, most recently marked first.

        Asked only of a module that reports
        :attr:`ModuleCapability.FAVORITES`. Default lists nothing.

        Args:
            type (SearchType): The kind to list: track, album, artist or playlist
            filter (str): Text an item's name must contain, whatever its case.
                Empty lists everything.
            offset (int, optional): Number of results to skip for pagination. Defaults to 0.
            limit (int, optional): Maximum number of results to return. Defaults to 50.

        Returns:
            BrowseItemList: One page; ``total`` counts the whole filtered
            list. Each item's ``timestamp`` is when it was marked, in Unix
            seconds, or 0 where the source does not say: the server merges
            several sources' favourites by it.

        Raises:
            UnsupportedFilter: ``filter`` is not empty and the source cannot
                search its favourites. Never list unfiltered instead.
            SourceUnavailableError: The source cannot answer now. Never answer
                an empty or part-filled page in its place.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        return EmptyList(offset, limit)

    async def get_favorite_ids(self) -> FavoriteIds:
        """
        Every favourite the listener has, by id, in one answer.

        A client fills its hearts from it, so it is whole or it fails, and a
        change made through :meth:`add_to_favorite` or
        :meth:`remove_from_favorite` shows in the next answer. Asked only of
        a module that reports :attr:`ModuleCapability.FAVORITES`. Default has
        none.

        Returns:
            FavoriteIds: The id of every favourite, grouped by kind

        Raises:
            SourceUnavailableError: The source cannot answer now, or not all
                of it in time.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        return FavoriteIds()

    async def add_to_favorite(self, id: str):
        """
        Mark one of this module's items a favourite. Marking one that already
        is succeeds.

        Asked only of a module that reports
        :attr:`ModuleCapability.FAVORITES`, which must override it.

        Args:
            id (str): The item's full entity id, ``kalinka:{source}:{type}:{id}``,
                of type track, album, artist or playlist

        Raises:
            ValueError: The item can never be a favourite here: a kind the
                source keeps none of, or a playlist it will not mark, such as
                one the listener owns. The message is shown to users.
            LookupError: The source has no such item.
            SourceUnavailableError: The source could not be reached or
                refused, and nothing is known to have changed. The message is
                shown to users.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        raise NotImplementedError(f"{self.module_name()} keeps no favourites")

    async def remove_from_favorite(self, id: str):
        """
        Make one of this module's items no longer a favourite. Removing one
        that is not a favourite succeeds.

        Takes and raises what :meth:`add_to_favorite` does, and is asked of
        the same modules.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        raise NotImplementedError(f"{self.module_name()} keeps no favourites")

    async def list_filter_values(
        self,
        catalog_id: EntityId,
        field: str,
        offset: int = 0,
        limit: int = 50,
        q: str = "",
    ) -> FilterValueList:
        """
        List the vocabulary of one VALUES field of one catalog.

        Called when a filter control is opened, not when a catalog is listed —
        a vocabulary may run to hundreds of entries, so it is fetched only when
        something is about to show it.

        Args:
            catalog_id (EntityId): The catalog whose field is being filled. A
                module with one vocabulary may ignore it.
            field (str): The field id, as declared in that catalog's ``filters``.
            offset (int, optional): Number of values to skip. Defaults to 0.
            limit (int, optional): Maximum number of values to return. Defaults to 50.
            q (str, optional): Narrows the vocabulary by label, for type-ahead
                over a large one. Defaults to no narrowing.

        Returns:
            FilterValueList: One page of the field's vocabulary

        Raises:
            UnsupportedFilter: If the catalog declares no such VALUES field.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        ...

    async def letter_index(
        self, catalog_id: EntityId, filter: Optional[FilterQuery] = None
    ) -> Optional[LetterIndex]:
        """
        SDK 3.30. Where each letter starts in one of this module's catalogs,
        for a client to jump through a long listing without paging to it.

        Asked of a catalog that declares ``Catalog.letter_index``. Its offsets
        must be those :meth:`browse` lists the items at under the same filter.

        Args:
            catalog_id (EntityId): The catalog to index.
            filter (FilterQuery, optional): What the listing is narrowed to,
                as :meth:`browse` takes it.

        Returns:
            Optional[LetterIndex]: The index; None, the default, for a catalog
            that has none.

        Raises:
            UnsupportedFilter: As :meth:`browse` raises it.

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        return None

    async def get(self, entity_id: EntityId) -> BrowseItem:
        """
        Get detailed information about a specific entity.

        Args:
            entity_id (EntityId): The ID of the entity to retrieve

        Returns:
            BrowseItem: Detailed information about the requested entity

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        ...

    async def get_all(self, entity_ids: List[EntityId]) -> List[BrowseItem]:
        """Resolve many entities at once (SDK 1.3+).

        Default implementation: concurrent ``get()`` per id. Override when
        the backend supports batch lookup — e.g. one API request resolving
        N ids — to save per-id round-trips (the server resolves Related
        Artists through this).

        Ids that fail to resolve are omitted from the result, so callers
        must match returned items to requests by ``item.id``, never by
        position.

        Args:
            entity_ids (List[EntityId]): The IDs of the entities to retrieve

        Returns:
            List[BrowseItem]: The entities that resolved, in request order

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        results = await asyncio.gather(
            *(self.get(eid) for eid in entity_ids), return_exceptions=True
        )
        return [r for r in results if isinstance(r, BrowseItem)]

    async def tracks_to_add(
        self, entity_id: EntityId, limit: int
    ) -> Optional[List[EntityId]]:
        """The tracks adding a container takes, in play order (SDK 3.9+).

        Adding a container to the queue or to a collection otherwise takes the
        tracks among its listing's items. Override where adding means more
        than that listing shows: a folder lists only its own level, yet adding
        it takes everything below it.

        Args:
            entity_id (EntityId): The container being added
            limit (int): The most tracks the caller will take

        Returns:
            Optional[List[EntityId]]: At most ``limit`` track ids, or None to
            leave it to the container's listing

        Must complete within the server's per-call timeout (see the
        class docstring's latency contract).
        """
        return None

    async def playlist_user_list(
        self, offset: int = 0, limit: int = 25
    ) -> BrowseItemList:
        """
        List user-created playlists.

        Args:
            offset (int, optional): Number of results to skip for pagination. Defaults to 0.
            limit (int, optional): Maximum number of results to return. Defaults to 25.

        Returns:
            BrowseItemList: A list of user-created playlists
        """
        ...

    async def playlist_create(self, name: str, description: str) -> Playlist:
        """
        Create a new playlist.

        Args:
            name (str): The name for the new playlist
            description (str): A description for the new playlist

        Returns:
            Playlist: The newly created playlist object
        """
        ...

    async def playlist_update(
        self, id: str, name: Optional[str], description: Optional[str]
    ) -> Playlist:
        """
        Update an existing playlist's metadata.

        Args:
            id (str): The ID of the playlist to update
            name (Optional[str]): New name for the playlist (None to keep unchanged)
            description (Optional[str]): New description for the playlist (None to keep unchanged)

        Returns:
            Playlist: The updated playlist object
        """
        ...

    async def playlist_delete(self, id: str):
        """
        Delete a playlist.

        Args:
            id (str): The ID of the playlist to delete
        """
        ...

    async def playlist_add_tracks(
        self, id: str, track_ids: List[str], allow_duplicates: bool
    ) -> Playlist:
        """
        Add tracks to an existing playlist.

        Args:
            id (str): The ID of the playlist to add tracks to
            track_ids (List[str]): List of track IDs to add to the playlist
            allow_duplicates (bool): Whether to allow duplicate tracks in the playlist

        Returns:
            Playlist: The updated playlist object with new tracks added
        """
        ...

    async def playlist_remove_tracks(
        self, id: str, playlist_track_ids: List[str]
    ) -> Playlist:
        """
        Remove tracks from an existing playlist.

        Args:
            id (str): The ID of the playlist to remove tracks from
            playlist_track_ids (List[str]): List of playlist track IDs to remove
                                          (these are playlist-specific IDs, not track IDs)

        Returns:
            Playlist: The updated playlist object with tracks removed
        """
        ...

    async def get_resource_path(self, id: str) -> str | None:
        """
        Get the file system path for a local resource.

        This method is primarily used by local file input modules to provide
        direct file system access to audio files.

        Args:
            id (str): The ID of the resource to get the path for

        Returns:
            str | None: The file system path to the resource, or None if not available
        """
        ...
