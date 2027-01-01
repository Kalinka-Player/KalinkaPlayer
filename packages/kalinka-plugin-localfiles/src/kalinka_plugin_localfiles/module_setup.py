import asyncio
import importlib.util
import itertools
import logging
import logging.handlers
import multiprocessing
import os
import shutil
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, ClassVar, Mapping, Optional, cast

from kalinka_plugin_sdk import (
    ConfigIssue,
    ConfigOption,
    DynamicFieldDecl,
    IssueSeverity,
    ModuleConfig,
    ModuleHealthState,
    ModuleState,
    OptionalPackageSpec,
    wheel_architecture,
)
from kalinka_plugin_sdk.plugin import InputPluginContext, InputModulePlugin
from kalinka_plugin_sdk.inputmodule import InputModule
from kalinka_plugin_sdk.storage import LocationStatus, SourcesChange, StorageLocation

from .acoustid_link import ACCOUNT, APP_KEY, PENDING, USER_KEY, AcoustIDAccount
from .config_model import (
    AccountSignIn,
    AcoustIDAction,
    LocalFilesConfig,
    MusicBrainzSource,
    LocalLocation,
    LocalSource,
    MusicSource,
    SmbSource,
)
from .db_schema import init_db
from .enricher.acoustid_keys import AcoustIdRefusal, clean_key
from .storage import (
    FILE_SCHEME,
    FileStorage,
    LocatorError,
    RootStatus,
    StorageResolver,
    build_resolver,
    library_locations,
    parse,
    scheme_of,
    share_logins,
    source_location,
)
from .storage.adoption import SmbFolder, folder_status
from .utils.mount_status import temporary_smb_path
from .suggest import (
    LocalMountSuggester,
    RootSuggester,
    SmbHostDiscovery,
    SmbHostSuggester,
)
from .input_module_db import LocalFilesInputModuleDb
from .scan_control import ScanControl, SharedFlag
from .localfiles import LocalFilesInputModule
from .play_history import PlayHistoryRecorder
from .playback import PlaybackMarker
from .transcoded_audio import FragmentServer
from .optional_packages import OPTIONAL_PACKAGES
from .enricher.mb_copy_state import CopyState, CopyStatus
from . import librarian
from . import embedder
from . import searcher


logger = logging.getLogger(__name__.split(".")[-1])

_SUGGESTED_FIELDS = (
    "music_folders",
    "music_sources.location.path",
    "music_sources.location.host",
)

#: How long one music folder may take to answer before the settings page
#: gives up on it. Short, because every folder is probed on every poll and
#: the page waits for the slowest of them.
_PROBE_TIMEOUT_S = 2.0
#: How long "the library holds no tracks" is answered without asking again.
_EMPTINESS_TTL_S = 30.0


@dataclass
class _SubfeatureBookkeeping:
    """Internal-to-the-plugin record of one sub-feature's runtime state.

    Not exposed on any API; rolled up into ModuleState by get_state().
    """

    title: str
    required: bool
    state: ModuleHealthState = ModuleHealthState.READY
    message: str = ""
    # Optional-package keys this sub-feature would have needed but couldn't
    # find — surfaced in the status message and used to suggest installs.
    missing_packages: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class _FolderCheck:
    """One probe of the music folders: which locations, when, and what it
    found for each."""

    locations: tuple[str, ...]
    at: float
    statuses: list[tuple[RootStatus, Optional[str]]]


# Health is polled every few seconds, and each check contacts every share.
FOLDER_CHECK_LIFETIME_S = 15 * 60


def _report_check_failure(check: "asyncio.Task") -> None:
    if check.cancelled() or check.exception() is None:
        return
    # The type only: a share's error text may carry its address or login.
    logger.warning(
        "Checking the music folders failed (%s)", type(check.exception()).__name__
    )


def _is_importable(import_name: str) -> bool:
    try:
        return importlib.util.find_spec(import_name) is not None
    except (ImportError, ValueError):
        return False


# CLAP needs these; each key is also its import name.
_AI_SEARCH_PACKAGES = ("numpy", "onnxruntime", "soundfile", "soxr", "tokenizers")


def _without_wheels(keys) -> list[str]:
    """The optional-package keys with no wheel for this box, which no
    install could bring."""
    architecture = wheel_architecture()
    return [
        key for key in keys if not OPTIONAL_PACKAGES[key].has_wheels_for(architecture)
    ]


_ACOUSTID_REFUSAL_MESSAGES = {
    AcoustIdRefusal.USER_KEY_REQUIRED: (
        "Choose **Connect to AcoustID** to identify tracks by sound."
    ),
    AcoustIdRefusal.USER_KEY_REJECTED: (
        "AcoustID does not accept the user key. Choose **Switch account** "
        "to reconnect."
    ),
    AcoustIdRefusal.APPLICATION_KEY_REJECTED: (
        "AcoustID does not accept the application key, so tracks are not "
        "identified by their audio. Check it, or [register a new application]"
        "(https://acoustid.org/new-application)."
    ),
}


def _format_musicbrainz_status(copy: Optional[CopyStatus], path: Path) -> str:
    """Say where MusicBrainz matches come from, and why not from a copy at
    ``path`` when the settings allow one."""
    web = "Matching uses musicbrainz.org"
    if copy is None:
        return f"{web}."
    if copy.state is CopyState.IN_USE:
        return f"**Ready** — matching uses the local copy of {copy.version}."
    if copy.state is CopyState.DOWNLOADING:
        if copy.received == copy.size:
            return f"**Checking** — the local copy has arrived. {web} until it is checked."
        return f"**Downloading** — {copy.progress}. {web} until it is complete."
    if copy.state is CopyState.NO_ROOM:
        try:
            free = f" and {shutil.disk_usage(path.parent).free / 1e9:.1f} GB are"
        except OSError:
            free = ""
        return (
            f"**Not enough space** — the local copy needs {copy.size / 1e9:.1f} GB "
            f"free{free}. {web}."
        )
    if copy.state is CopyState.WRONG_PATH:
        return (
            f"**Not available** — `{path}` is a folder or another kind of file, so "
            f"the local copy cannot be kept there. {web}."
        )
    return f"**Not available** — the local copy cannot be downloaded or read now. {web}."


def _format_subfeature_status(sf: "_SubfeatureBookkeeping") -> str:
    """Render a sub-feature's state as the markdown the UI displays."""
    if sf.state == ModuleHealthState.READY:
        return f"**Ready** — {sf.title.lower()} is running normally."
    if sf.state == ModuleHealthState.DISABLED:
        msg = sf.message or "Disabled in configuration."
        return f"**Disabled** — {msg}"
    if sf.state == ModuleHealthState.WARNING:
        return f"**Warning** — {sf.message or 'Degraded operation.'}"
    if sf.state == ModuleHealthState.ERROR:
        return f"**Not available** — {sf.message or 'Unknown error.'}"
    return sf.message or ""


def _quiet_share_protocol_logs() -> None:
    """Keep ``smbprotocol``'s narration out of an ordinary service log.

    It reports every negotiate, tree connect and file open at INFO, which is
    most of the log once a share is indexed. ``smbclient`` warns, with a
    traceback, about each connection it fails to close — and the only ones
    it closes here are a replaced login's, whose server may already be gone.
    A debug run is left alone, since that is where the detail is wanted.
    """
    if not logging.getLogger().isEnabledFor(logging.DEBUG):
        logging.getLogger("smbprotocol").setLevel(logging.WARNING)
        logging.getLogger("smbclient").setLevel(logging.ERROR)


def _mount_mismatch(status: RootStatus, stored_signature: Optional[str]) -> bool:
    """True when the folder's current mount is not the one the library was
    indexed from — a static share silently gave way to the local directory
    underneath it."""
    return status.available and not status.matches(stored_signature)


def _format_root_status(
    status: RootStatus,
    stored_signature: Optional[str],
    daily_rescan: bool,
    file_watch_enabled: bool = True,
    held_tracks: int = 0,
) -> str:
    """Render one music folder's mount status as the markdown the UI displays.

    @param held_tracks Tracks kept although their files are missing, as the
        folder reported most of its music missing at once.
    """
    if _mount_mismatch(status, stored_signature):
        text = (
            f"**Not available** — `{status.root}`: the filesystem the library "
            f"was indexed from ({stored_signature}) is not mounted."
        )
    elif status.available:
        kind = (
            f"{status.fs_type} network share" if status.is_network else "local folder"
        )
        if status.is_autofs:
            kind += ", automounted"
        text = f"**Available** — `{status.root}` ({kind})."
    else:
        text = f"**Not available** — `{status.root}`: {status.reason}."
    if held_tracks:
        text += (
            f"\n**{held_tracks} missing track(s) kept** — the folder reported "
            "most of its music missing at once, which a failing drive or server "
            "causes more often than deleting it. They stay in the library until "
            "their files return. If you deleted them, switch on Rebuild library."
        )
    notes = []
    if status.is_autofs:
        notes.append(
            "autofs mounts on demand and unmounts when idle, which can delay "
            "or fail the first playback after a pause. A static mount (or an "
            "autofs idle timeout of 0) avoids this."
        )
    if status.is_network:
        when = (
            "by the nightly rescan" if daily_rescan else "when you rescan the library"
        )
        if status.fs_type == "smb" and file_watch_enabled:
            notes.append(
                "Changes are watched when the SMB server supports notifications. "
                f"Missed changes are picked up {when}."
            )
        else:
            notes.append(
                f"Changes made to the share by other machines are picked up {when}, "
                "not instantly."
            )
    if notes:
        text += "\n" + "\n".join(f"- {note}" for note in notes)
    return text


async def _probe_roots(
    roots: list[str], storage_of: Callable[[str], FileStorage]
) -> list[RootStatus]:
    """Every root's availability, asked for at once.

    Serially would make the page wait for the sum of the timeouts, and an
    unreachable share is exactly the case where that is worst.
    """
    return await asyncio.gather(
        *(
            storage_of(root).probe_root(root, timeout=_PROBE_TIMEOUT_S)
            for root in roots
        )
    )


_NOT_A_FOLDER = (
    "only folders on this streamer go here; add a network share as a music "
    "source in an up-to-date Kalinka app"
)


@dataclass(frozen=True)
class _Where:
    """Where to say something about one music source.

    An app that wrote the music folders knows a local source only as its
    folder, so it hears about one against that folder: ``folder`` is then
    its index in the list, and a part of the source is not named.
    """

    path: str
    folder: Optional[int] = None

    def issue(
        self,
        message: str,
        part: str = "",
        severity: IssueSeverity = IssueSeverity.ERROR,
    ) -> ConfigIssue:
        if self.folder is not None:
            return ConfigIssue(
                path=self.path, index=self.folder, message=message, severity=severity
            )
        path = f"{self.path}.{part}" if part else self.path
        return ConfigIssue(path=path, message=message, severity=severity)

    def repeating(self, first: "_Where") -> ConfigIssue:
        if self.folder is not None and first.folder is not None:
            return self.issue(f"the same folder as entry {first.folder + 1}")
        return self.issue("the same place as another source")


def _where(
    source: MusicSource,
    folder: Optional[int],
    folders_edited: bool,
    sources_edited: bool,
) -> Optional[_Where]:
    if folders_edited and folder is not None:
        return _Where("music_folders", folder)
    if sources_edited:
        return _Where(f"music_sources.{source.id}")
    return None


def _misspelling(
    source: MusicSource, as_folder: bool
) -> Optional[tuple[str, str]]:
    """The part of ``source`` that cannot be right as written, and why."""
    if isinstance(source, LocalSource):
        path = source.location.path.strip()
        if not path:
            return "location.path", "name the folder"
        if scheme_of(path) != FILE_SCHEME or path.startswith("\\\\"):
            return "location.path", (
                _NOT_A_FOLDER
                if as_folder
                else "a local source is a folder on this streamer"
            )
        return None

    location = source.location
    host = location.host.strip()
    if not host:
        return "location.host", "name the server"
    # One colon is a port, not an IPv6 address: that has two at least.
    if any(c in host for c in "/\\@") or host.count(":") == 1:
        return "location.host", "a server is a name or an address, nothing more"
    parts = location.parts()
    if not parts:
        return "location.path", "name the share, then any folder inside it"
    if ".." in parts:
        return (
            "location.path",
            "'..' does not belong in a share path; name the folder directly",
        )
    sign_in = source.authentication
    if isinstance(sign_in, AccountSignIn) and not sign_in.username.strip():
        return (
            "authentication.username",
            "name the account, or sign in as a guest",
        )
    if not isinstance(sign_in, AccountSignIn) and source.options.require_encryption:
        return (
            "options.require_encryption",
            "a guest cannot encrypt; sign in with an account, or turn this off",
        )
    return None


def _judge_locations(
    config: LocalFilesConfig,
    folders_edited: bool,
    sources_edited: bool,
    saved: Mapping[str, MusicSource],
) -> tuple[list[ConfigIssue], list[tuple[str, _Where]]]:
    """What is wrong with how each source is written, and the roots to probe.

    Off the event loop, because canonicalising a local folder resolves it and
    one on a hung mount would hold up every request behind it.

    @param folders_edited Whether the local sources were just written as the
        music folders an older app edits. What is wrong with one is then
        said against its folder, and the shares that app cannot see are
        left out.
    @param sources_edited Whether the sources were just written as they are.
    @param saved The sources as they are saved, by id. One written back as it
        was is only warned about, however it is spelt, so an entry already
        wrong never keeps the rest of the list from being saved.
    @note A source nobody has just written is left alone: one that was
        already wrong would refuse a save that has nothing to do with it.
    """
    issues: list[ConfigIssue] = []
    places: list[tuple[str, _Where]] = []
    first: dict[str, _Where] = {}
    folders = itertools.count()

    for source in config.music_sources:
        folder = next(folders) if isinstance(source, LocalSource) else None
        where = _where(source, folder, folders_edited, sources_edited)
        if where is None:
            continue
        refusal = _misspelling(source, as_folder=where.folder is not None)
        if refusal is None:
            try:
                root = str(parse(source_location(source)))
                if isinstance(source, LocalSource) and temporary_smb_path(root):
                    refusal = "location.path", "Add this folder from Drives & shares or enter its SMB address"
            except LocatorError as e:
                refusal = "", str(e)
        if refusal is not None:
            part, message = refusal
            severity = (
                IssueSeverity.WARNING
                if saved.get(source.id) == source
                else IssueSeverity.ERROR
            )
            issues.append(where.issue(message, part, severity))
            continue
        if root in first:
            issues.append(where.repeating(first[root]))
            continue
        first[root] = where
        places.append((root, where))
    return issues, places


class _ResolverCache:
    """One storage resolver per set of share logins, kept rather than rebuilt.

    The registry that holds a hung folder to a single blocked worker thread
    lives on the storage instances, so a resolver built per call brings an
    empty one with it and strands a thread on every poll.

    @note One cache per purpose, never one shared: the resolver playback
        reads must not be swapped for one built from credentials the user
        has typed but not saved. Each keeps its own logins, so neither can
        answer for the other's password.

    @param release_replaced Whether a resolver being swapped out can have
        its connections taken away at once. True where nothing reads
        through it — each password typed into the settings page is a
        credential set of its own, and every one of them would otherwise
        leave a connection and the thread reading it behind. False where a
        track may still be streaming from it: a saved credential change is
        followed by a restart within seconds, which is a cheaper way to
        release those than closing a file somebody is reading. Only the
        files it keeps open between ranges are closed then, each one lent
        out as its response ends, so none outlives the source it came from.
    """

    def __init__(self, release_replaced: bool) -> None:
        self._release_replaced = release_replaced
        self._resolver: Optional[StorageResolver] = None
        self._key: Optional[dict] = None

    def get(self, config: LocalFilesConfig) -> StorageResolver:
        key = share_logins(config)
        if self._resolver is None or key != self._key:
            self._release(self._resolver, connections=self._release_replaced)
            self._resolver = build_resolver(config)
            self._key = key
        return self._resolver

    def close(self) -> None:
        self._release(self._resolver, connections=True)
        self._resolver = None
        self._key = None

    @staticmethod
    def _release(resolver: Optional[StorageResolver], connections: bool) -> None:
        """Hand a replaced resolver's connections back, or only the files it
        keeps open for streaming.

        On a thread of its own: this is reached from the event loop while
        the user edits a password, and disconnecting from a server that has
        stopped answering takes as long as the protocol allows.
        """
        if resolver is None:
            return
        threading.Thread(
            target=resolver.close if connections else resolver.close_readers,
            name="storage-release",
            daemon=True,
        ).start()


class KalinkaPluginLocalFiles(InputModulePlugin):
    REQUIRES_SDK = ">=3.31,<4"
    PLUGIN_ID = "localfiles"
    CONFIG_MODEL = LocalFilesConfig
    OPTIONAL_PACKAGES: ClassVar[dict[str, OptionalPackageSpec]] = OPTIONAL_PACKAGES

    # Dynamic-field declarations consumed by the server's schema builder.
    # Paths here are the keys passed to resolve_dynamic_field(). Section
    # ids are relative to the module — the server prepends the module's
    # full path prefix when locating the target section in the schema.
    DYNAMIC_FIELDS: ClassVar[dict[str, DynamicFieldDecl]] = {
        "enricher.status_view": DynamicFieldDecl(
            section_id="enricher",
            label="Status",
            widget="rich_text",
            value_type="str",
        ),
        "ai_search.status_view": DynamicFieldDecl(
            section_id="ai_search",
            label="Status",
            widget="rich_text",
            value_type="str",
        ),
        "acoustid.status_view": DynamicFieldDecl(
            section_id="enricher.plugins.acoustid",
            label="Status",
            widget="rich_text",
            value_type="str",
        ),
        "musicbrainz.status_view": DynamicFieldDecl(
            section_id="enricher.plugins.musicbrainz_database",
            label="Status",
            widget="rich_text",
            value_type="str",
        ),
        "storage.status_view": DynamicFieldDecl(
            section_id="",
            label="Music folders status",
            widget="rich_text",
            value_type="str",
        ),
    }

    def __init__(self):
        self._acoustid: AcoustIDAccount | None = None
        self._account_updates = None
        # The indexer and enricher share one "librarian" process (single DB
        # writer); the searcher and embedder stay separate.
        self._scan_control = ScanControl()
        self._librarian_proc = None
        self._searcher_proc = None
        self._embedder_proc = None
        self._searcher_nudge_queue = multiprocessing.Queue()
        self._embedder_nudge_queue = multiprocessing.Queue()
        self._logging_queue = multiprocessing.Queue()
        self._search_request_queue = multiprocessing.Queue()
        self._search_response_queue = multiprocessing.Queue()
        self._text_encode_request_queue = multiprocessing.Queue()
        self._text_encode_response_queue = multiprocessing.Queue()
        self._fragment_request_queue = multiprocessing.Queue()
        self._fragment_reply_queue = multiprocessing.Queue()
        self._fragments: Optional[FragmentServer] = None
        self._log_listener = None
        self._inputmodule = None

        # What get_state() reports music folder access from, and the probe
        # renewing it; see _known_folder_statuses().
        self._folder_check: Optional[_FolderCheck] = None
        self._folder_probe: Optional[asyncio.Task] = None
        self._play_history: Optional[asyncio.Task] = None
        # Whether music plays, for the librarian, and what keeps it so.
        self._playing = SharedFlag()
        self._playback_marker: Optional[asyncio.Task] = None

        # Context captured at setup() so methods called by the server
        # later (get_state, required_packages, resolve_dynamic_field)
        # can read the *current* in-memory config — which the server
        # mutates via PUT /server/config without re-invoking setup.
        self._context: Optional[InputPluginContext] = None
        self._empty = True
        self._emptiness_checked_at = float("-inf")

        # What playback and the status page read, and — separately — what
        # folders the user has typed but not saved are judged with.
        self._live_resolvers = _ResolverCache(release_replaced=False)
        self._staged_resolvers = _ResolverCache(release_replaced=True)

        # Where the settings page's suggestions come from, per field. The
        # discovery listens on the network for as long as the module is
        # loaded; the storages cannot hold it, because they are rebuilt in
        # every worker process and this belongs in one.
        self._discovery = SmbHostDiscovery()
        self._suggesters: dict[str, list[RootSuggester]] = {}

        # Per-sub-feature state used by get_state() and resolve_dynamic_field().
        # Populated during setup() based on actual subprocess start outcomes
        # and import probing for optional packages.
        self._subfeatures: dict[str, _SubfeatureBookkeeping] = {
            "indexer": _SubfeatureBookkeeping(
                # Not required — direct file playback works against the
                # existing DB even if the indexer is down. A dead indexer
                # surfaces as a module-level WARNING, not an ERROR.
                title="File indexer",
                required=False,
            ),
            "enricher": _SubfeatureBookkeeping(
                title="Metadata enricher", required=False
            ),
            "ai_search": _SubfeatureBookkeeping(
                title="AI search", required=False
            ),
            "acoustid": _SubfeatureBookkeeping(title="AcoustID", required=False),
        }

    def get_interface(self) -> Optional[InputModule]:
        return self._inputmodule

    async def setup(self, context: InputPluginContext) -> None:
        self._context = context
        config = LocalFilesConfig(**context.config.model_dump())
        logger.info("Setting up localfiles input module")
        _quiet_share_protocol_logs()

        input_module_db = LocalFilesInputModuleDb(config)

        # "Rebuild library" is a one-shot trigger: the server has already
        # reset it (persist-first) before setting us up, leaving the armed
        # value here for us to act on exactly once. Purge before any
        # worker opens the DB so the indexer rebuilds it from scratch.
        if config.rebuild_library:
            logger.warning(
                "Rebuild requested — purging DB and artwork before scan."
            )
            input_module_db.purge_all()

        # The queues are the module's "is there a searcher?" test, so hand
        # them over only when one will actually run: a request nobody reads
        # blocks ai_search() for its full 30 s timeout.
        search_queues = (
            (self._search_request_queue, self._search_response_queue)
            if config.ai_search.enabled
            else (None, None)
        )

        # The LocalFilesInputModule will use its own specialized DB, and
        # takes its storage from here so playback and the settings page
        # cannot end up on different credentials.
        self._inputmodule = LocalFilesInputModule(
            config,
            input_module_db,
            *search_queues,
            storage_source=self._current_resolver,
            background_folders=True,
            scan_control=self._scan_control,
            librarian_alive=lambda: (
                self._librarian_proc is not None and self._librarian_proc.is_alive()
            ),
        )

        # Forward subprocess log records into the main logging pipeline so the
        # main kalinka-server handlers (and their levels/formatters) decide what
        # to emit. This avoids a parallel StreamHandler that would bypass the
        # server's log level filtering.
        class SubprocessForwardingHandler(logging.Handler):
            def emit(self, record):
                target = logging.getLogger(record.name)
                if target.isEnabledFor(record.levelno):
                    target.handle(record)

        handler = SubprocessForwardingHandler()

        # In Python 3.14, respect_handler_level defaults to True; we keep it
        # False for backward compatibility and to let the target logger handle
        # level filtering.
        self._log_listener = logging.handlers.QueueListener(
            self._logging_queue, handler, respect_handler_level=False
        )
        self._log_listener.start()

        # Centralised schema init — runs once in the main process before
        # any subprocess starts, so there is no lock contention.
        await init_db(config.db_path)

        self._play_history = asyncio.create_task(
            PlayHistoryRecorder(context.listener, input_module_db.record_play).run()
        )
        self._playback_marker = asyncio.create_task(
            PlaybackMarker(self._playing).run(context.listener)
        )

        # Indexer + enricher run in one process, wired by an in-process queue.
        # It nudges the searcher and the embedder as work lands; the enricher
        # leg only runs if config.enricher.enabled. Without AI search there is
        # no embedder to drain its queue, so it gets none rather than an
        # unbounded backlog of wake-ups.
        account_reader, self._account_updates = multiprocessing.Pipe(duplex=False)
        self._librarian_proc = multiprocessing.Process(
            target=librarian.main,
            args=(
                config,
                self._logging_queue,
                self._searcher_nudge_queue,
                self._embedder_nudge_queue if config.ai_search.enabled else None,
                self._scan_control,
            ),
            kwargs={"account_reader": account_reader, "playing": self._playing},
        )
        self._librarian_proc.start()
        account_reader.close()

        # AI search is served by two processes: the searcher answers queries,
        # the embedder indexes the library and encodes query text for the
        # searcher over IPC, so only the embedder loads the CLAP models.
        # Neither is useful alone, so one config flag starts both.
        if config.ai_search.enabled:
            self._searcher_proc = multiprocessing.Process(
                target=searcher.main,
                args=(
                    config,
                    self._logging_queue,
                    self._search_request_queue,
                    self._search_response_queue,
                    self._searcher_nudge_queue,
                    self._embedder_nudge_queue,
                    self._text_encode_request_queue,
                    self._text_encode_response_queue,
                ),
            )
            self._searcher_proc.start()

            if context.transcoder is not None:
                self._fragments = FragmentServer(
                    context.transcoder,
                    self._current_resolver,
                    self._fragment_request_queue,
                    self._fragment_reply_queue,
                )
            offered = self._fragments is not None
            self._embedder_proc = multiprocessing.Process(
                target=embedder.main,
                args=(
                    config,
                    self._logging_queue,
                    self._embedder_nudge_queue,
                    self._text_encode_request_queue,
                    self._text_encode_response_queue,
                    self._scan_control.busy,
                    self._fragment_request_queue if offered else None,
                    self._fragment_reply_queue if offered else None,
                ),
            )
            self._embedder_proc.start()
            if self._fragments is not None:
                self._fragments.start()

        # Off the loop both ways: joining a multicast group and leaving it
        # again are socket work, and zeroconf refuses to do the leaving at
        # all when it is asked for it from inside an event loop.
        await asyncio.to_thread(self._discovery.start)
        mounts = LocalMountSuggester()
        self._suggesters = {
            "music_folders": [mounts],
            "music_sources.location.path": [mounts],
            "music_sources.location.host": [SmbHostSuggester(self._discovery)],
        }

        # Populate sub-feature state from what was (or wasn't) just started
        # and from import probing. This runs in the main process — it
        # doesn't catch later subprocess deaths, but covers the common
        # "package was never installed" failure path.
        await self._evaluate_subfeatures(config)
        settings = self._live_config.enricher.plugins.acoustid
        self._acoustid = AcoustIDAccount(
            settings, getattr(context, "save_secrets", None), self._account_changed
        )
        await self._acoustid.apply(settings.account)

    @property
    def _live_config(self) -> LocalFilesConfig:
        """The server's model, including secrets left out of worker snapshots."""
        assert self._context is not None
        return cast(LocalFilesConfig, self._context.config)

    def _account_changed(self) -> None:
        config = self._live_config
        self._evaluate_acoustid(config)
        if config.enricher.enabled:
            settings = config.enricher.plugins.acoustid
            try:
                self._account_updates.send((settings.api_key, settings.user_key))
            except OSError:
                logger.warning(
                    "The librarian is unavailable. Restart to apply the AcoustID change."
                )
        if self._context and self._context.report_state_changed:
            self._context.report_state_changed()

    async def config_changed(self, changed: frozenset[str]) -> bool:
        """Take account actions live. Other settings still need a fresh setup."""
        if self._acoustid is None:
            return False
        settings = self._live_config.enricher.plugins.acoustid
        if USER_KEY in changed and settings.pending_link:
            await self._acoustid.apply(AcoustIDAction.CANCEL)
        if ACCOUNT in changed:
            await self._acoustid.apply(settings.account)
            if APP_KEY in changed and settings.account != AcoustIDAction.DISCONNECT:
                self._account_changed()
            return changed <= {ACCOUNT, APP_KEY}
        return False

    # ------------------------------------------------------------------
    # Sub-feature bookkeeping (internal — never exposed directly)
    # ------------------------------------------------------------------

    async def _evaluate_subfeatures(self, config: LocalFilesConfig) -> None:
        """Decide initial state for each sub-feature based on config + imports.

        Best-effort: `is_alive()` immediately after `Process.start()` is
        racy on both edges (kernel may not have scheduled yet; or child
        may have already crashed during import). We yield briefly so the
        OS has a chance to schedule the children — a child that fails at
        import nearly always exits within the grace window, and a child
        that successfully imports settles into its main loop. Persistent
        crashes after this window are *not* caught here.
        """
        await asyncio.sleep(0.2)

        # Indexer: always starts (as the librarian process). Mark ERROR only
        # if that process failed to start.
        librarian_alive = (
            self._librarian_proc is not None and self._librarian_proc.is_alive()
        )
        idx = self._subfeatures["indexer"]
        if librarian_alive:
            idx.state = ModuleHealthState.READY
            idx.message = ""
        else:
            idx.state = ModuleHealthState.ERROR
            idx.message = "Librarian subprocess failed to start."

        # Enricher: DISABLED if config.enricher.enabled is False; else READY
        # (hard dependencies are guaranteed by the plugin's deb). The one
        # optional leg is generated album art, which needs numpy — a
        # missing numpy there is a WARNING (art generation off), not an
        # ERROR: metadata enrichment itself is unaffected.
        enr = self._subfeatures["enricher"]
        if not config.enricher.enabled:
            enr.state = ModuleHealthState.DISABLED
            enr.message = "Disabled in configuration."
        elif not librarian_alive:
            enr.state = ModuleHealthState.ERROR
            enr.message = "Librarian subprocess failed to start."
        elif config.enricher.plugins.procedural_artwork.enabled and not _is_importable(
            "numpy"
        ):
            enr.state = ModuleHealthState.WARNING
            enr.message = "Generated album art unavailable. Missing package: `numpy`."
            enr.missing_packages = ("numpy",)
        else:
            enr.state = ModuleHealthState.READY
            enr.message = ""

        self._evaluate_acoustid(config)

        # AI search: the query and indexing halves report as one feature.
        ai = self._subfeatures["ai_search"]
        if not config.ai_search.enabled:
            ai.state = ModuleHealthState.DISABLED
            ai.message = "Disabled in configuration."
        else:
            missing = [pkg for pkg in _AI_SEARCH_PACKAGES if not _is_importable(pkg)]
            no_wheel = _without_wheels(missing)
            dead = [
                name
                for name, proc in (
                    ("Searcher", self._searcher_proc),
                    ("Embedder", self._embedder_proc),
                )
                if proc is None or not proc.is_alive()
            ]
            if no_wheel:
                # The catalog leaves these out and a restart refuses them.
                ai.state = ModuleHealthState.ERROR
                ai.message = (
                    "AI search is not available on this device: "
                    + ", ".join(f"`{m}`" for m in no_wheel)
                    + f" cannot be installed on {wheel_architecture()}. Turn "
                    "**AI search** off in this module's settings."
                )
                ai.missing_packages = ()
            elif missing:
                ai.state = ModuleHealthState.ERROR
                ai.message = (
                    "AI search unavailable. Missing package(s): "
                    + ", ".join(f"`{m}`" for m in missing)
                    + "."
                )
                ai.missing_packages = tuple(missing)
            elif dead:
                ai.state = ModuleHealthState.ERROR
                ai.message = f"Subprocess failed to start: {', '.join(dead)}."
            else:
                ai.state = ModuleHealthState.READY
                ai.message = ""

    def _evaluate_acoustid(self, config: LocalFilesConfig) -> None:
        feature = self._subfeatures["acoustid"]
        keys = config.enricher.plugins.acoustid
        feature.state = ModuleHealthState.DISABLED
        if not config.enricher.enabled:
            feature.message = "Metadata enrichment is disabled."
        elif not keys.application_key:
            feature.message = "Save an AcoustID application key before connecting."
        elif not keys.lookup_key:
            feature.message = "Connect to AcoustID to identify tracks by sound."
        elif not shutil.which("fpcalc"):
            feature.state = ModuleHealthState.WARNING
            feature.message = (
                "Install **libchromaprint-tools** and restart to identify tracks "
                "by sound. The `fpcalc` program is missing."
            )
        else:
            feature.state = ModuleHealthState.READY
            feature.message = ""

    def _resolver_for(self, config: LocalFilesConfig) -> StorageResolver:
        """The storage resolver for this configuration, kept across calls.

        Rebuilt only when a share or its login changes, because ``setup`` is
        not re-run when the server mutates the config in place.
        """
        return self._live_resolvers.get(config)

    def _current_resolver(self) -> StorageResolver:
        """The resolver for the configuration as it stands right now.

        Where the input module reads its storage from, so an edited share
        password reaches playback and the folder-status probe together. The
        workers in the other processes keep the credentials they started
        with until the module is restarted.
        """
        if self._context is None:
            raise RuntimeError("the localfiles plugin has not been set up")
        return self._resolver_for(
            LocalFilesConfig(**self._context.config.model_dump())
        )

    async def _music_folder_statuses(
        self,
    ) -> list[tuple[RootStatus, Optional[str]]]:
        """Live availability of each music folder and source, paired with the
        mount identity the indexer recorded for it (None when unrecorded).

        Evaluated on demand by the settings page, and in the background for
        get_state(), rather than once at setup, so an unreachable share shows
        up — and clears — without a restart. Each result is kept as what
        get_state() reports. Probing a local folder stats it, which also
        nudges a pending automount, and runs inside the service sandbox, so
        it catches paths hidden by systemd hardening too. Probing a share
        asks the server, so a wrong address or password surfaces here rather
        than as an empty library.
        """
        if self._context is None:
            return []
        config = LocalFilesConfig(**self._context.config.model_dump())
        locations = library_locations(config)
        started = time.monotonic()
        resolver = self._resolver_for(config)
        module = self._inputmodule
        # Reuse the playback roots. Resolving the same automount on every
        # settings poll can tie up the entire shared executor.
        folders = module.resolved_folders(locations) if module is not None else None
        if folders is None:
            folders = await asyncio.to_thread(resolver.canonical_roots, locations)
        statuses = await _probe_roots(folders, resolver.for_path)
        if module is None or not module.db_manager.is_good():
            found = [(status, None) for status in statuses]
        else:
            found = [
                (status, module.db_manager.get_root_signature(status.root))
                for status in statuses
            ]
        last = self._folder_check
        if last is None or started >= last.at:
            self._folder_check = _FolderCheck(tuple(locations), started, found)
        return found

    def _held_removals(self) -> dict[str, int]:
        """Missing tracks the indexer keeps under each music root; a read of
        the library, cheap enough for every health poll."""
        module = self._inputmodule
        if module is None or not module.db_manager.is_good():
            return {}
        return module.db_manager.held_removal_counts()

    def _subfeature_states(self) -> dict[str, _SubfeatureBookkeeping]:
        """Each sub-feature as setup found it, and AcoustID as it stands now:
        it can turn the enricher away long after setup."""
        states = dict(self._subfeatures)
        acoustid = states["acoustid"]
        if acoustid.state != ModuleHealthState.READY:
            return states
        refusal = self._acoustid_refusal()
        if refusal is not None:
            states["acoustid"] = replace(
                acoustid,
                state=ModuleHealthState.WARNING,
                message=_ACOUSTID_REFUSAL_MESSAGES[refusal],
            )
        return states

    def _acoustid_refusal(self) -> Optional[AcoustIdRefusal]:
        """Why AcoustID turns the enricher's lookups away, unless the user
        key has been entered or removed since, which no lookup has tried."""
        module = self._inputmodule
        if self._context is None or module is None:
            return None
        if not module.db_manager.is_good():
            return None
        refusal = module.db_manager.acoustid_refusal()
        has_user_key = bool(clean_key(self._live_config.enricher.plugins.acoustid.user_key))
        outdated = {
            AcoustIdRefusal.USER_KEY_REQUIRED: has_user_key,
            AcoustIdRefusal.USER_KEY_REJECTED: not has_user_key,
        }
        return None if outdated.get(refusal) else refusal

    def _musicbrainz_status(self) -> str:
        module = self._inputmodule
        if self._context is None or module is None:
            return ""
        config = LocalFilesConfig(**self._context.config.model_dump())
        plugins = config.enricher.plugins
        if not (config.enricher.enabled and plugins.musicbrainz.enabled):
            return "**Disabled** — MusicBrainz is not used."
        settings = plugins.musicbrainz_database
        copy = None
        if settings.source != MusicBrainzSource.WEB and module.db_manager.is_good():
            copy = module.db_manager.musicbrainz_copy()
        return _format_musicbrainz_status(copy, settings.copy_path)

    def _known_folder_statuses(self) -> list[tuple[RootStatus, Optional[str]]]:
        """The last check of the music folders, without probing any.

        A check contacts every share and stats every folder, which the
        server's health poll must not set off each time it asks. One older
        than :data:`FOLDER_CHECK_LIFETIME_S`, or made for other locations,
        is renewed in the background. Locations not yet checked report
        nothing.
        """
        if self._context is None:
            return []
        config = LocalFilesConfig(**self._context.config.model_dump())
        check = self._folder_check
        current = check is not None and check.locations == tuple(
            library_locations(config)
        )
        fresh = current and time.monotonic() - check.at < FOLDER_CHECK_LIFETIME_S
        if not fresh and (self._folder_probe is None or self._folder_probe.done()):
            self._folder_probe = asyncio.create_task(self._music_folder_statuses())
            self._folder_probe.add_done_callback(_report_check_failure)
        return check.statuses if current else []

    # ------------------------------------------------------------------
    # SDK overrides
    # ------------------------------------------------------------------

    async def get_state(self) -> ModuleState:
        """Roll sub-feature states up into a single ModuleState."""
        # The plugin overall is ERROR if any *required* sub-feature is ERROR.
        # Otherwise WARNING if any non-required sub-feature is ERROR or any
        # sub-feature reports a WARNING (something the user might want to
        # fix). Otherwise READY.
        any_required_error = False
        any_optional_error = False
        broken_titles: list[str] = []
        degraded_titles: list[str] = []
        missing_packages: list[str] = []
        seen_packages: set[str] = set()
        for sf in self._subfeature_states().values():
            if sf.state == ModuleHealthState.ERROR:
                if sf.required:
                    any_required_error = True
                    broken_titles.append(sf.title)
                else:
                    any_optional_error = True
                    broken_titles.append(sf.title)
            elif sf.state == ModuleHealthState.WARNING:
                degraded_titles.append(sf.title)
            # Aggregate missing-package keys across all sub-features
            # (regardless of state — a DISABLED sub-feature still tells
            # us what the user would need if they re-enable it).
            for pkg in sf.missing_packages:
                if pkg not in seen_packages:
                    seen_packages.add(pkg)
                    missing_packages.append(pkg)

        # A missing or unmounted music folder is the most silent
        # misconfiguration we have — the indexer just finds nothing.
        module = self._inputmodule
        starting = module is not None and module.folders_pending
        failed = module is not None and module.folder_resolution_failed
        unavailable = not starting and any(
            not status.available or _mount_mismatch(status, stored)
            for status, stored in self._known_folder_statuses()
        )
        if failed or unavailable or any(self._held_removals().values()):
            degraded_titles.append("Music folder access")

        if any_required_error:
            state = ModuleHealthState.ERROR
        elif starting or any_optional_error or degraded_titles:
            state = ModuleHealthState.WARNING
        else:
            state = ModuleHealthState.READY

        if state == ModuleHealthState.READY:
            return ModuleState(
                state=state, message=None, missing_packages=missing_packages
            )

        # One-line summary; the per-sub-feature detail lives in the
        # dynamic status_view fields on the relevant settings sections.
        parts = []
        if broken_titles:
            parts.append(f"{', '.join(broken_titles)} unavailable")
        if degraded_titles:
            parts.append(f"{', '.join(degraded_titles)} degraded")
        if starting:
            parts.append("Checking music folders")
        summary = (
            f"{'; '.join(parts)} — "
            "open the corresponding section below for details."
        )
        return ModuleState(
            state=state, message=summary, missing_packages=missing_packages
        )

    async def resolve_dynamic_field(self, path: str) -> Any:
        """Return rich-text status for each declared dynamic field."""
        if path == "storage.status_view":
            if self._inputmodule is not None and self._inputmodule.folders_pending:
                return "Checking music folders…"
            statuses = await self._music_folder_statuses()
            failed = self._inputmodule is not None and self._inputmodule.folder_resolution_failed
            if self._context is None or (not statuses and not failed):
                return "No music folders configured."
            config = LocalFilesConfig(**self._context.config.model_dump())
            held = self._held_removals()
            reports = ["A music folder could not be resolved."] if failed else []
            reports.extend(
                _format_root_status(
                    status,
                    stored,
                    config.daily_rescan,
                    config.file_watch_enabled,
                    held.get(status.root, 0),
                )
                for status, stored in statuses
            )
            return "\n\n".join(reports)
        if path == "musicbrainz.status_view":
            return self._musicbrainz_status()
        # Strip the "<subfeature>." prefix from a "<subfeature>.status_view" path.
        if path.endswith(".status_view"):
            sf_id = path[: -len(".status_view")]
            sf = self._subfeature_states().get(sf_id)
            if sf is None:
                raise KeyError(path)
            if sf_id == "acoustid" and self._acoustid is not None:
                if self._acoustid.message:
                    return self._acoustid.message
                settings = self._live_config.enricher.plugins.acoustid
                if (
                    sf.state == ModuleHealthState.DISABLED
                    and self._live_config.enricher.enabled
                    and settings.application_key
                    and not settings.lookup_key
                ):
                    return ""
                if sf.state == ModuleHealthState.READY:
                    if clean_key(settings.user_key):
                        return "**Connected to AcoustID**"
                    return "Connect to AcoustID to keep identifying tracks by sound."
            return _format_subfeature_status(sf)
        raise KeyError(path)

    async def resolve_options(self, path: str) -> list[ConfigOption]:
        """Account actions and suggestions for music folders and shares.

        Offers what each suggester already knows and asks it for more in the
        same breath, so a NAS that answers late is on the list the next
        time the page is read rather than making this call wait for it.
        """
        if path == ACCOUNT:
            idle = ConfigOption(value=AcoustIDAction.NONE, label=AcoustIDAction.NONE)
            return [idle, *self._acoustid.actions()] if self._acoustid else [idle]
        if path not in _SUGGESTED_FIELDS:
            raise KeyError(path)
        options: list[ConfigOption] = []
        for suggester in self._suggesters.get(path, ()):
            suggester.refresh()
            options.extend(suggester.options())
        return options

    def _resolver_for_candidate(self, candidate: LocalFilesConfig) -> StorageResolver:
        """The resolver to judge ``candidate``'s locations with.

        Shares and logins the user has only staged must not reach the
        resolver playback reads, so they get a cache of their own. Unchanged
        ones are judged with the live resolver instead, which is worth
        reaching for: it already knows which folders are hung.
        """
        if self._context is not None and share_logins(candidate) == share_logins(
            self._context.config
        ):
            return self._current_resolver()
        return self._staged_resolvers.get(candidate)

    def _storage_for_candidate(
        self, candidate: LocalFilesConfig
    ) -> Callable[[str], FileStorage]:
        """Where to probe each of ``candidate``'s roots.

        A share goes through :meth:`_resolver_for_candidate`. A folder has no
        login to stage, so it always goes through the live resolver, whose
        registry holds a hung one to a single thread however many shares are
        typed beside it.
        """
        staged = self._resolver_for_candidate(candidate)
        if self._context is None:
            return staged.for_path
        live = self._current_resolver()
        return lambda root: (
            live if scheme_of(root) == FILE_SCHEME else staged
        ).for_path(root)

    async def validate_config(
        self, candidate: ModuleConfig, changed: frozenset[str]
    ) -> list[ConfigIssue]:
        """Check account actions locally and probe edited folders and sources.

        How one is written is the user's mistake to fix, so it refuses the
        save. Whether it answers right now is not: a NAS that is switched
        off tonight is still the right source to have configured, and the
        library keeps what it indexed under a root it cannot currently see.

        @note Only what the user has just written is judged. An older app
            writes the music folders, which are the local sources alone, so
            a share it cannot see never refuses its save. A source's login is
            part of the source, so a new password re-asks whether its share
            answers.
        """
        if PENDING in changed:
            return [ConfigIssue(path=PENDING, message="Only AcoustID can issue a link.")]
        if ACCOUNT in changed:
            settings = cast(LocalFilesConfig, candidate).enricher.plugins.acoustid
            if settings.account == AcoustIDAction.CONNECT and not settings.application_key:
                logger.warning(
                    "AcoustID connect refused during validation (missing application key)"
                )
                return [
                    ConfigIssue(path=ACCOUNT, message="Save the AcoustID application key first.")
                ]
        folders_edited = "music_folders" in changed
        sources_edited = "music_sources" in changed
        if not (folders_edited or sources_edited):
            return []

        config = LocalFilesConfig(**candidate.model_dump())
        saved = (
            {}
            if self._context is None
            else {source.id: source for source in self._live_config.music_sources}
        )
        issues, places = await asyncio.to_thread(
            _judge_locations, config, folders_edited, sources_edited, saved
        )

        statuses = await _probe_roots(
            [root for root, _where in places], self._storage_for_candidate(config)
        )
        for (_root, where), status in zip(places, statuses):
            if status.available:
                continue
            issues.append(
                where.issue(
                    f"{status.reason}; it can be saved, but nothing is "
                    "indexed under it until it can be read",
                    severity=IssueSeverity.WARNING,
                )
            )
        return issues

    async def location_status(
        self, location: StorageLocation
    ) -> Optional[LocationStatus]:
        """A folder on this server joins the library as a folder source.

        @note Answers from the paths alone, reading nothing from disk: it is
            asked for every folder a Drives page lists, on the event loop,
            and a share that stopped answering must not hold that up. The
            location's path comes resolved already.
        """
        target = self._target(location)
        if target is None:
            return None
        return folder_status(target, self._folder_sources().values(), self._library_empty())

    def smb_folder(self, host: str, port: int, path: str) -> SmbFolder:
        """Resolve a mounted subfolder against the native library roots."""
        if self._context is None:
            raise RuntimeError("Library is not ready")
        sources = (s for s in self._context.config.music_sources if isinstance(s, SmbSource))
        return SmbFolder(host, port, path, sources, self._library_empty())

    async def adopt_location(
        self, location: StorageLocation
    ) -> Optional[SourcesChange]:
        target = self._target(location)
        if target is None:
            return None
        record = LocalSource(location=LocalLocation(path=target))
        return SourcesChange(
            collection="music_sources",
            add=record.model_dump(mode="json", exclude={"id"}),
        )

    async def release_location(
        self, location: StorageLocation
    ) -> Optional[SourcesChange]:
        target = self._target(location)
        if target is None:
            return None
        found = next(
            (sid for sid, root in self._folder_sources().items() if root == target),
            None,
        )
        if found is None:
            return None
        return SourcesChange(collection="music_sources", remove=found)

    def _target(self, location: StorageLocation) -> Optional[str]:
        """Where ``location`` is, as the library would name it; None before
        setup and for a path that is not this machine's."""
        if self._context is None or not os.path.isabs(location.path):
            return None
        return os.path.normpath(location.path)

    def _folder_sources(self) -> dict[str, str]:
        """Each folder source's id and the folder it reads."""
        return {
            source.id: os.path.normpath(source.location.path)
            for source in self._context.config.music_sources
            if isinstance(source, LocalSource) and source.location.path
        }

    def _library_empty(self) -> bool:
        now = time.monotonic()
        if now - self._emptiness_checked_at > _EMPTINESS_TTL_S:
            db = self._inputmodule.db_manager if self._inputmodule is not None else None
            self._empty = db is None or not db.is_good() or db.get_kind_total("track") == 0
            self._emptiness_checked_at = now
        return self._empty

    async def required_packages(self) -> list[str]:
        """Optional-package keys this plugin would need given the *current*
        in-memory config.

        Reads context.config (which reflects any staged PUT /server/config
        changes), not the config captured at setup. The server calls this
        after each save of a setting and on /server/restart, so the next
        start installs what sub-features the user just enabled need but
        cannot yet import.
        """
        if self._context is None:
            return []
        cfg = self._context.config

        missing: list[str] = []
        seen: set[str] = set()

        def need(key: str, import_name: str) -> None:
            if key in seen:
                return
            if not _is_importable(import_name):
                missing.append(key)
                seen.add(key)

        # Enricher: numpy for the generated-album-art leg.
        if cfg.enricher.enabled and cfg.enricher.plugins.procedural_artwork.enabled:
            need("numpy", "numpy")

        # AI search cannot run while one of its packages has no wheel here.
        if cfg.ai_search.enabled and not _without_wheels(
            pkg for pkg in _AI_SEARCH_PACKAGES if not _is_importable(pkg)
        ):
            for pkg in _AI_SEARCH_PACKAGES:
                need(pkg, pkg)

        return missing

    def _shutdown_process(self, proc):
        """Shutdown a process by sending a termination signal"""

        # A sub-feature that was never started has no process — routine
        # since AI search is off by default, so not worth a warning.
        if proc is None:
            return
        if not proc.is_alive():
            logger.warning("Process already shut down.")
            return

        # Send shutdown command over the process's socket
        try:
            sleeping_time = 5
            proc.terminate()
            proc.join(timeout=sleeping_time)
            if proc.is_alive():
                logger.warning(
                    f"Process {proc.pid} did not shut down gracefully, killing it."
                )
                proc.kill()
                proc.join(timeout=sleeping_time)
            else:
                logger.info(f"Process {proc.pid} shut down successfully.")
        except Exception as e:
            logger.error(f"Error shutting down process {proc.pid}: {e}")

    async def shutdown(self) -> None:
        logger.info("Shutting down localfiles input module")

        if self._acoustid is not None:
            await self._acoustid.close()
        if self._account_updates is not None:
            self._account_updates.close()

        for task in (self._folder_probe, self._play_history, self._playback_marker):
            if task is not None:
                task.cancel()

        if self._inputmodule is not None:
            self._inputmodule.close()

        await asyncio.to_thread(self._discovery.stop)

        self._scan_control.available.clear()
        self._scan_control.pending.clear()
        # Off the loop and side by side: each process gets seconds to go, and
        # the server's shutdown budget must cover the slowest, not their sum.
        await asyncio.gather(
            *(
                asyncio.to_thread(self._shutdown_process, proc)
                for proc in (self._librarian_proc, self._searcher_proc, self._embedder_proc)
            )
        )

        if self._fragments is not None:
            await self._fragments.stop()

        for resolvers in (self._live_resolvers, self._staged_resolvers):
            resolvers.close()

        if self._log_listener is not None:
            self._log_listener.stop()

        # Ensure multiprocessing queues release their semaphores
        for q in (
            self._searcher_nudge_queue,
            self._embedder_nudge_queue,
            self._logging_queue,
            self._search_request_queue,
            self._search_response_queue,
            self._text_encode_request_queue,
            self._text_encode_response_queue,
            self._fragment_request_queue,
            self._fragment_reply_queue,
        ):
            if q is not None:
                q.close()
                q.join_thread()
