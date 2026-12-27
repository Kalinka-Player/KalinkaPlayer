import os
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, ClassVar, Hashable, Literal, Optional, Union
from pydantic import AfterValidator, BaseModel, Field
from kalinka_plugin_sdk import ConfigRecord, ModuleIconFiles, Records, paths
from kalinka_plugin_sdk.module_config import ModuleConfig

from .enricher.acoustid_keys import clean_key


# Shared extras. The presentation layer recognises two tiers:
# "simple" (always shown on the structured settings page) and
# "expert" (the default; reachable only via about:config search).
# Mark a field "simple" only when it's mandatory or frequently changed.
_SIMPLE: dict[str, Any] = {"importance": "simple"}

# Independent of the tier: what the app's first-run wizard asks for.
_PROMPT: dict[str, Any] = {"setup": "prompt"}

# A personal value: the server's logs name the field, never what it holds.
_PRIVATE: dict[str, Any] = {"private": True}

# What this source is called wherever it is named — the settings page, a
# search heading, a track's attribution.
DISPLAY_NAME = "My Library"

# The scan interval that stands for the daily rescan on a server before it.
LEGACY_DAILY_INTERVAL_MINUTES = 24 * 60


class MoodConfig(BaseModel):
    """Mood (valence/arousal) ranking.

    Blends a learned V-A axis into AI search so mood queries rank by emotional
    proximity (the axis CLAP is weakest on). Artifacts auto-download with the
    CLAP models; on by default, degrades silently to pure CLAP if unavailable.
    """

    enabled: bool = Field(default=True, title="Enable mood ranking")
    weight: float = Field(
        default=0.6, ge=0.0, le=1.0, title="Mood weight",
        json_schema_extra={
            "help": "How strongly mood affects ranking in mood searches.",
        },
    )
    candidates: int = Field(
        default=200, title="Mood candidates before re-ranking",
        json_schema_extra={
            "help": "Tracks considered for mood ranking. Higher values are slower.",
        },
    )
    nn_fallback: bool = Field(
        default=True, title="CLAP-text nearest-neighbour fallback",
        json_schema_extra={
            "help": "Estimate the mood when the search has no mood keyword.",
        },
    )
    nn_threshold: float = Field(
        default=0.3, ge=0.0, le=1.0, title="NN fallback confidence threshold",
        json_schema_extra={
            "help": "Minimum confidence required to use an estimated mood.",
        },
    )
    nn_top_k: int = Field(
        default=3, ge=1, le=10, title="NN fallback neighbours",
    )
    backfill_batch: int = Field(
        default=256, title="Mood backfill batch size",
        json_schema_extra={
            "help": "Tracks processed together when calculating mood data.",
        },
    )


class AiSearchConfig(BaseModel):
    """Semantic search over the library.

    Covers both halves of the feature — embedding the library into CLAP
    vectors, and serving queries against them — because they are useless
    apart: vectors nothing reads, or a query path with nothing to read.

    BEST MATCH (literal name lookup) is not here; it lives server-side in
    ``kalinka_server.SearchConfig``.
    """

    enabled: bool = Field(
        default=False,
        title="Enable AI search",
        json_schema_extra={
            "help_details": (
                "The first analysis of a large library can take hours and uses "
                "more memory while it runs. Searches run on this streamer."
            ),
            "help": (
                "Search by mood, genre or sound. Needs about 500 MB of memory."
            ),
            # Its packages install at the next start.
            "apply": "restart_required",
            **_SIMPLE,
            **_PROMPT,
        },
    )
    max_results: int = Field(
        default=20, title="Max results per entity type",
    )
    knn_candidate_limit: int = Field(
        default=50, title="Max KNN candidates before re-ranking",
    )
    audio_batch_size: int = Field(
        default=4, title="Audio embedding batch size",
    )
    poll_interval_seconds: int = Field(
        default=300,
        title="Poll interval",
        json_schema_extra={"constraints": {"unit": "s"}},
    )
    # The two CLAP towers have different lifecycles. The *text* encoder
    # serves the searcher's query-encode IPC, so it stays resident for the
    # life of the process whenever AI search is enabled — unloading it made
    # the first post-idle search query time out while reloading. The
    # *audio* encoder is needed only while indexing, so it loads
    # on demand and idles out after the timeout below.
    audio_model_idle_timeout_seconds: int = Field(
        default=900,
        title="Audio model idle timeout",
        json_schema_extra={
            "help": (
                "Unload the indexing model after this many idle seconds, or set to "
                "0 to keep it loaded."
            ),
            "constraints": {"unit": "s"},
        },
    )
    max_job_attempts: int = Field(
        default=3, title="Max attempts per embedding job",
    )
    model_dir: str = Field(
        default_factory=lambda: os.path.join(paths.state_dir(), "models"),
        title="Model directory",
        json_schema_extra={"widget": "path"},
    )
    custom_model_dir: str = Field(
        default="",
        title="Override model path",
        description=(
            "Choose a custom CLAP model folder, or leave empty to use the "
            "standard model."
        ),
        json_schema_extra={
            "help_details": (
                "The folder must contain `clap_audio_encoder_mn10_v3.onnx`, "
                "`clap_text_encoder_int8.onnx` and `clap_tokenizer.json`. "
                "Custom folders also accept the original encoder filenames."
            ),
            "widget": "path",
        },
    )
    mood: MoodConfig = Field(
        default_factory=MoodConfig, title="Mood ranking"
    )


class MusicBrainzSource(str, Enum):
    """Where MusicBrainz matches come from. The settings page shows the values."""

    AUTOMATIC = "Automatic"
    WEB = "Web"
    LOCAL = "Local copy"


class MusicBrainzConfig(BaseModel):
    enabled: bool = Field(default=True, title="Enable MusicBrainz")
    artist_threshold: int = Field(
        default=90, title="Artist match threshold", ge=0, le=100,
        json_schema_extra={"constraints": {"unit": "%"}},
    )
    album_threshold: int = Field(
        default=90, title="Album match threshold", ge=0, le=100,
        json_schema_extra={"constraints": {"unit": "%"}},
    )
    track_threshold: int = Field(
        default=90, title="Track match threshold", ge=0, le=100,
        json_schema_extra={"constraints": {"unit": "%"}},
    )
    string_similarity: float = Field(
        default=0.8, title="String match similarity", ge=0, le=1,
    )
    debug_matching: bool = Field(
        default=False, title="Enable detailed matching logs",
    )


class MusicBrainzDatabaseConfig(BaseModel):
    """Which MusicBrainz is asked, and the local copy it may be."""

    source: MusicBrainzSource = Field(
        default=MusicBrainzSource.AUTOMATIC,
        title="MusicBrainz database",
        json_schema_extra={
            "help": (
                "Automatic downloads a copy of the database, about 2.2 GB, when "
                "the disk has 4 GB to spare beside it, and uses musicbrainz.org "
                "otherwise."
            ),
            "help_details": (
                "A local copy is much faster and does not depend on the web "
                "service, which is often busy. **Local copy** downloads it "
                "however little space that leaves for your library. It is "
                "replaced by a new one every three months or so. Changing to "
                "**Web** keeps a copy that is already here."
            ),
            **_SIMPLE,
        },
    )
    local_copy: str = Field(
        default_factory=lambda: os.path.join(paths.state_dir(), "musicbrainz.db"),
        title="Local copy file",
        json_schema_extra={"widget": "path"},
    )

    @property
    def copy_path(self) -> Path:
        return Path(os.path.expanduser(self.local_copy))


def _bundled_application_key() -> str:
    try:
        return clean_key(Path(__file__).with_name("acoustid-app-key").read_text("ascii"))
    except (OSError, UnicodeError):
        return ""


_APPLICATION_KEY = _bundled_application_key()


class AcoustIDAction(str, Enum):
    """Account actions consumed once when settings are applied."""

    NONE = "No change"
    CONNECT = "Connect to AcoustID"
    CANCEL = "Cancel pending connection"
    DISCONNECT = "Disconnect from AcoustID"


class AcoustIDConfig(BaseModel):
    """A previously registered application keeps its own linked accounts."""

    api_key: str = Field(
        default="",
        repr=False,
        title="AcoustID application key",
        json_schema_extra={
            "help": (
                "Use a [registered application key](https://acoustid.org/new-application) "
                "for builds without Kalinka’s own key."
            ),
            "widget": "password",
            "importance": "expert" if _APPLICATION_KEY else "simple",
        },
    )
    user_key: str | None = Field(
        default=None,
        repr=False,
        title="AcoustID user key",
        json_schema_extra={
            "widget": "password",
            "help": "Set when you connect to AcoustID.",
        },
    )
    pending_link: str = Field(
        default="", repr=False, exclude=True, json_schema_extra={"widget": "password"}
    )
    account: AcoustIDAction = Field(
        default=AcoustIDAction.NONE,
        title="AcoustID account",
        json_schema_extra={
            "help": "Identify tracks by sound when tags are missing or wrong.",
            "dynamic_options": True,
            "one_shot": True,
            "widget": "enum_dropdown",
            "apply_immediately": True,
            **_SIMPLE,
        },
    )

    @property
    def application_key(self) -> str:
        """Application identity for both account linking and lookups."""
        return clean_key(self.api_key) or _APPLICATION_KEY

    @property
    def lookup_key(self) -> str:
        """Only legacy installations with no user setting use an app key alone."""
        if self.user_key is None:
            return clean_key(self.api_key)
        return self.application_key if clean_key(self.user_key) else ""


class WikidataConfig(BaseModel):
    enabled: bool = Field(default=True, title="Enable Wikidata")


class DeezerConfig(BaseModel):
    enabled: bool = Field(default=True, title="Enable Deezer")


class CoverArtArchiveConfig(BaseModel):
    enabled: bool = Field(
        default=True,
        title="Enable Cover Art Archive",
        json_schema_extra={
            "help": "Find album covers missing from other sources.",
        },
    )


class ProceduralArtworkConfig(BaseModel):
    enabled: bool = Field(
        default=False,
        title="Generate missing album art",
        json_schema_extra={
            "help": "Create abstract artwork for albums without covers.",
            # numpy installs at the next start.
            "apply": "restart_required",
            **_SIMPLE,
        },
    )


_USER_AGENT = "Kalinka/1.0 (https://github.com/Kalinka-Player/KalinkaPlayer)"
# Saved before the repository moved, its contact link would lead to whoever
# registers the former owner's name next.
_FORMER_USER_AGENT = "Kalinka/1.0 (https://github.com/madenvel/KalinkaPlayer)"


def _moved_user_agent(user_agent: str) -> str:
    return _USER_AGENT if user_agent == _FORMER_USER_AGENT else user_agent


class PluginsConfig(BaseModel):
    musicbrainz: MusicBrainzConfig = Field(
        default_factory=MusicBrainzConfig, title="MusicBrainz"
    )
    musicbrainz_database: MusicBrainzDatabaseConfig = Field(
        default_factory=MusicBrainzDatabaseConfig,
        title="MusicBrainz database",
        json_schema_extra={"inline": True},
    )
    acoustid: AcoustIDConfig = Field(
        default_factory=AcoustIDConfig,
        title="AcoustID",
        json_schema_extra={"inline": True},
    )
    wikidata: WikidataConfig = Field(default_factory=WikidataConfig, title="Wikidata")
    deezer: DeezerConfig = Field(default_factory=DeezerConfig, title="Deezer")
    coverartarchive: CoverArtArchiveConfig = Field(
        default_factory=CoverArtArchiveConfig, title="Cover Art Archive"
    )
    procedural_artwork: ProceduralArtworkConfig = Field(
        default_factory=ProceduralArtworkConfig,
        title="Generated album art",
        json_schema_extra={"inline": True},
    )
    user_agent: Annotated[str, AfterValidator(_moved_user_agent)] = Field(
        default=_USER_AGENT,
        title="User agent",
    )


class EnricherConfig(BaseModel):
    enabled: bool = Field(
        default=True,
        title="Fill in missing details",
        json_schema_extra={
            "help": (
                "Find missing artist, album, genre and artwork details online."
            ),
            **_SIMPLE,
        },
    )
    concurrency: int = Field(
        default=6,
        ge=1,
        le=16,
        title="Parallel lookups",
        json_schema_extra={
            "help": (
                "Metadata lookups to run at once. High values help little, as the "
                "services limit request rates."
            ),
            "constraints": {"min": 1, "max": 16},
        },
    )
    plugins: PluginsConfig = Field(
        default_factory=PluginsConfig,
        title="Enrichment plugins",
        json_schema_extra={"inline": True},
    )


class LocalLocation(BaseModel):
    path: str = Field(
        default="",
        title="Folder",
        json_schema_extra={
            "help": (
                "Enter the folder path on this streamer."
            ),
            "widget": "path",
            "dynamic_options": True,
            **_SIMPLE,
        },
    )


class SmbLocation(BaseModel):
    host: str = Field(
        default="",
        title="Server",
        json_schema_extra={
            "help": "Server name or IP address, such as 192.168.1.20.",
            "dynamic_options": True,
            **_SIMPLE,
        },
    )
    port: int = Field(default=445, ge=1, le=65535, title="Port")
    path: str = Field(
        default="",
        title="Folder",
        json_schema_extra={
            "help": "Share name, then any folder inside it, such as Music/Jazz.",
            **_SIMPLE,
        },
    )

    def parts(self) -> list[str]:
        """The share, then each folder inside it; either slash separates them."""
        return [
            part.strip()
            for part in self.path.replace("\\", "/").split("/")
            if part.strip()
        ]


class GuestSignIn(BaseModel):
    mode: Literal["guest"] = Field(
        default="guest",
        title="Guest",
        description=(
            "Requires guest access on the share."
        ),
    )


class AccountSignIn(BaseModel):
    mode: Literal["account"] = Field(default="account", title="Account")
    username: str = Field(default="", title="User name", json_schema_extra=_SIMPLE)
    password: str = Field(
        default="",
        title="Password",
        repr=False,
        json_schema_extra={"widget": "password", **_SIMPLE},
    )


class SmbOptions(BaseModel):
    require_encryption: bool = Field(
        default=False,
        title="Require encryption",
        description=(
            "Encrypt the connection. Requires an account sign-in and SMB3 "
            "encryption on the server."
        ),
    )


class LocalSource(ConfigRecord):
    __preview_fields__: ClassVar[list[str]] = ["location.path"]

    kind: Literal["local"] = Field(
        default="local",
        title="Folder on this streamer",
        description="A drive, or a share mounted on this streamer.",
        json_schema_extra={"icon": "folder_outlined"},
    )
    location: LocalLocation = Field(default_factory=LocalLocation, title="Location")


class SmbSource(ConfigRecord):
    __preview_fields__: ClassVar[list[str]] = ["location.host", "location.path"]

    kind: Literal["smb"] = Field(
        default="smb",
        title="Network share",
        description="An SMB share on a NAS or computer. No mounting needed.",
        json_schema_extra={"icon": "lan_outlined"},
    )
    location: SmbLocation = Field(default_factory=SmbLocation, title="Location")
    authentication: Union[GuestSignIn, AccountSignIn] = Field(
        default_factory=AccountSignIn, discriminator="mode", title="Sign in"
    )
    options: SmbOptions = Field(default_factory=SmbOptions, title="Options")

    def credential_scope(self) -> Hashable:
        """A saved password is for one account on one server."""
        return (
            self.location.host.strip().lower(),
            self.location.port,
            getattr(self.authentication, "username", ""),
        )


MusicSource = Annotated[Union[LocalSource, SmbSource], Field(discriminator="kind")]


def _starter_folder() -> LocalSource:
    # Under /srv (world-writable drop-off, provisioned by the deb postinst) —
    # not /home (kalusr has none) nor the kalusr-only state dir.
    return LocalSource(id="media", location=LocalLocation(path=paths.media_dir()))


def _following(sources: list[MusicSource], folders: list[str]) -> list[MusicSource]:
    """``sources`` with the local ones made ``folders``, in their order.

    A folder that is already a local source keeps its record, id and all; a
    new one gets a record of its own. Shares keep their places.
    """
    unused = [source for source in sources if isinstance(source, LocalSource)]
    local: list[MusicSource] = []
    for folder in folders:
        at = next(
            (i for i, source in enumerate(unused) if source.location.path == folder),
            None,
        )
        local.append(
            unused.pop(at)
            if at is not None
            else LocalSource(location=LocalLocation(path=folder))
        )
    fresh = iter(local)
    rebuilt: list[MusicSource] = []
    for source in sources:
        if not isinstance(source, LocalSource):
            rebuilt.append(source)
        elif (replacement := next(fresh, None)) is not None:
            rebuilt.append(replacement)
    rebuilt.extend(fresh)
    return rebuilt


class LocalFilesConfig(ModuleConfig):
    __module_icon__: ClassVar[str] = "music_note_outlined"
    __module_icon_files__: ClassVar[ModuleIconFiles] = ModuleIconFiles(
        small=Path(__file__).with_name("icons") / "small.svg",
        standard=Path(__file__).with_name("icons") / "standard.svg",
        monochrome=True,
    )
    __preview_fields__: ClassVar[list[str]] = ["music_folders"]

    name: str = Field(
        default="localfiles",
        title=DISPLAY_NAME,
        description=(
            "Browse and play music from this streamer or a network share."
        ),
        frozen=True,
        exclude=True,
    )
    enabled: bool = Field(
        default=True, title="Module enabled", json_schema_extra=_SIMPLE,
    )
    # The local sources' folders, for apps that predate music_sources.
    music_folders: list[str] = Field(
        default_factory=lambda: [_starter_folder().location.path],
        title="Music folders",
        json_schema_extra={
            "help": (
                "Folders on this streamer, including mounted drives and shares. To "
                "add a network share, update the Kalinka app."
            ),
            "widget": "folder_list",
            "dynamic_options": True,
            **_SIMPLE,
            **_PROMPT,
            **_PRIVATE,
        },
    )
    music_sources: Records[MusicSource] = Field(
        # Starter placeholder; users repoint this at their real library.
        default_factory=lambda: [_starter_folder()],
        title="Music sources",
        json_schema_extra={
            "help": "Folders on this streamer and network shares.",
            "replaces": ["music_folders"],
            "status": "storage.status_view",
            **_PRIVATE,
        },
    )
    # Declared here so the settings page shows it under the music sources.
    ai_search: AiSearchConfig = Field(
        default_factory=AiSearchConfig, title="AI search"
    )
    enricher: EnricherConfig = Field(
        default_factory=EnricherConfig, title="Metadata and artwork"
    )
    daily_rescan: bool = Field(
        default=True,
        title="Daily rescan",
        json_schema_extra={
            "help_details": (
                "The rescan runs between 3 and 6 in the morning, and is skipped "
                "on a night that follows another full scan. When this is off, "
                "the library is still scanned at startup, when you rescan it "
                "and when files change."
            ),
            "help": "Rescan the library once a day, at night.",
            "heading": "Library",
            **_SIMPLE,
        },
    )
    # The daily rescan as older servers keep it; reconcile keeps the two agreeing.
    scan_interval_minutes: Optional[int] = Field(default=None, ge=0, exclude=True)
    file_watch_enabled: bool = Field(
        default=True,
        title="Enable file watching",
        json_schema_extra={
            "help_details": (
                "Network shares may not report every change, but the nightly "
                "rescan or a manual one picks up missed changes."
            ),
            "help": "Scan when files change.",
        },
    )
    folder_first_clustering: bool = Field(
        default=True,
        title="Folder-first album grouping",
        json_schema_extra={
            "help_details": (
                "Uses folders and tags to keep an album together when its tags "
                "differ between tracks."
            ),
            "help": (
                "Group albums mainly by folder, starting with the next scan."
            ),
            **_PROMPT,
        },
    )
    legacy_tag_encoding: str = Field(
        default="",
        title="Repair garbled tags",
        json_schema_extra={
            "help_details": (
                "This setting repairs tags written with an older character "
                "encoding, while UTF-8 repair runs automatically even when the "
                "field is empty."
            ),
            "help": (
                "Enter the original tag encoding, such as cp1251, or leave empty "
                "to skip."
            ),
            **_SIMPLE,
        },
    )
    quiescence_seconds: int = Field(
        default=5,
        title="Upload quiescence window",
        json_schema_extra={
            "help": (
                "Seconds a file must remain unchanged before indexing."
            ),
            "constraints": {"unit": "s"},
        },
    )
    rebuild_library: bool = Field(
        default=False,
        title="Rebuild library",
        json_schema_extra={
            "help": (
                "Clear the index and artwork cache, then rescan everything. "
                "Completed AI analysis is kept. The switch turns itself off "
                "afterwards."
            ),
            # One-shot trigger: the framework resets this (persist-first)
            # before the plugin acts, so it fires at most once per arming.
            "one_shot": True,
            **_SIMPLE,
        },
    )
    db_path: str = Field(
        default_factory=lambda: os.path.join(paths.state_dir(), "localfiles.db"),
        title="Database path",
        json_schema_extra={"widget": "path"},
    )
    artwork_path: str = Field(
        default_factory=lambda: os.path.join(paths.cache_dir(), "artwork"),
        title="Artwork cache path",
        json_schema_extra={"widget": "path"},
    )

    def reconcile(self, written: frozenset[str]) -> None:
        """Keep the music folders the local sources' folders. An app that
        writes the folders makes the local sources follow them instead.

        A scan interval saved before the daily rescan existed decides it until
        the switch itself is saved: an interval of 0 meant manual scans only.
        Saving the switch writes the interval that means the same to an older
        server.
        """
        top = {path.split(".")[0] for path in written}
        if "daily_rescan" in top:
            self.scan_interval_minutes = (
                LEGACY_DAILY_INTERVAL_MINUTES if self.daily_rescan else 0
            )
        elif "scan_interval_minutes" in top and self.scan_interval_minutes is not None:
            self.daily_rescan = self.scan_interval_minutes > 0
        if "music_folders" in top:
            self.music_sources = _following(self.music_sources, self.music_folders)
        self.music_folders = [
            source.location.path
            for source in self.music_sources
            if isinstance(source, LocalSource)
        ]
