from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from .api import BaseEvent, BaseState

from .datamodel import (
    EntityId,
    Track,
    PlaybackControl,
    PlaybackState,
    PlaybackMode,
)
from .module_health import ModuleHealthState
from .module_icons import ModuleIcons
from .storage import VolumeDescriptor
from .receiver_control import ReceiversSnapshot, ReceiverSnapshot


class PlayQueueEventType(Enum):
    PlaybackStateChanged = "state_changed"
    RequestMoreTracks = "request_more_tracks"
    TracksAdded = "tracks_added"
    TracksRemoved = "tracks_removed"
    TrackMoved = "track_moved"
    TrackUnavailable = "track_unavailable"
    PlaybackError = "playback_error"
    PlaybackModeChanged = "playback_mode_changed"
    RenderersChanged = "renderers_changed"
    CurrentRendererChanged = "current_renderer_changed"
    PlaybackControlChanged = "playback_control_changed"
    ModulesChanged = "modules_changed"
    ReceiversChanged = "receivers_changed"
    VolumesChanged = "volumes_changed"
    PlaybackEvent = "playback_event"
    KeepPlayingChanged = "keep_playing_changed"
    FavoriteChanged = "favorite_changed"


class RendererOutputDevice(BaseModel):
    """SDK 3.29: the sound card a renderer is set to play through.

    A USB DAC switched off or unplugged leaves its renderer connected with
    nothing to play through; ``present`` is then false.
    """

    model_config = ConfigDict(frozen=True)

    #: The kernel's id for the card, as the renderer's output names it: "AUDIO".
    card_id: str
    #: "SMSL USB AUDIO"; empty until the renderer has seen the card.
    name: str = ""
    present: bool = True


class RendererDescriptor(BaseModel):
    """One playback endpoint as the Core knows it.

    Deliberately carries no active/selected marker: which renderer is current
    is a separate axis of state (``CurrentRendererChangedEvent``), so one
    fact never rides two events.
    """

    renderer_id: str
    instance_id: str = ""
    friendly_name: str = ""
    software_version: str = ""
    kind: str = ""
    status: str = "offline"
    # False when the renderer speaks no protocol version this Core does. It
    # stays listed and connected so it can still be told to upgrade, but
    # playback never goes to it.
    compatible: bool = True
    # Whether this renderer can install a new release of itself on request.
    # False for one installed some other way (flatpak, from source), which is
    # never offered an upgrade it could not perform.
    upgrade_supported: bool = False
    platform: Dict[str, str] = Field(default_factory=dict)
    connected_at: float = 0.0
    last_seen: float = 0.0
    # SDK 3.29. None when the renderer names no card it plays through, or
    # predates saying so.
    output_device: Optional[RendererOutputDevice] = None


class ModuleDescriptor(BaseModel):
    """SDK 3.17: one plugin, or a source the server provides itself, as
    clients see it — an entry of ``GET /server/modules``.

    ``state``, ``error_message`` and ``missing_packages`` are what the plugin
    last said of itself; ``enabled`` is its configuration's switch.
    """

    name: str
    title: str
    icon: Optional[str] = None
    icons: Optional[ModuleIcons] = None
    enabled: bool = True
    state: ModuleHealthState
    error_message: Optional[str] = None
    missing_packages: List[str] = Field(default_factory=list)
    builtin: bool = False
    capabilities: List[str] = Field(default_factory=list)
    #: SDK 3.20: a number a client may show on the source's icon, such as
    #: the drives Drives lists; None where it counts nothing.
    count: Optional[int] = None


class ModulesSnapshot(BaseModel):
    """SDK 3.17: every input module and device, as ``GET /server/modules``
    answers."""

    input_modules: List[ModuleDescriptor] = Field(default_factory=list)
    devices: List[ModuleDescriptor] = Field(default_factory=list)


class PlayQueueEvent(BaseEvent[PlayQueueEventType]):
    """Base class for all play queue events."""

    pass


class PlayQueueState(BaseState[PlayQueueEvent]):
    """State model for playqueue - uses Pydantic BaseModel for serialization."""

    playback_state: PlaybackState
    track_list: List[Track]
    playback_mode: PlaybackMode
    renderers: List[RendererDescriptor] = Field(default_factory=list)
    current_renderer_id: Optional[str] = None
    selected_renderer_id: Optional[str] = None
    # Whether the queue plays, or an input plugin holds the output exclusively;
    # while one does, playback_state describes the plugin's playback.
    playback_control: PlaybackControl = Field(default_factory=PlaybackControl)
    # SDK 3.17; None from a server that never publishes them.
    modules: Optional[ModulesSnapshot] = None
    receivers: Optional[ReceiversSnapshot] = None
    # SDK 3.20; None from a server without a storage manager.
    volumes: Optional[List[VolumeDescriptor]] = None
    # SDK 3.24; whether the server's Keep playing is on, None from a server
    # that has no such setting.
    keep_playing: Optional[bool] = None

    def apply(self, event: PlayQueueEvent) -> "PlayQueueState":
        """Apply event and return a new state (immutable pattern)."""
        if self.seq >= event.seq:
            return self

        updates: dict[str, Any] = {"seq": event.seq}

        if isinstance(event, PlaybackStateChangedEvent):
            updates["playback_state"] = event.state
        elif isinstance(event, TracksAddedEvent):
            track_list = list(self.track_list)
            for i, track in enumerate(event.tracks):
                track_list.insert(event.index + i, track)
            updates["track_list"] = track_list
        elif isinstance(event, TracksRemovedEvent):
            new_track_list = [
                track
                for i, track in enumerate(self.track_list)
                if i not in event.indices
            ]
            updates["track_list"] = new_track_list
        elif isinstance(event, TrackMovedEvent):
            track_list = list(self.track_list)
            track = track_list.pop(event.from_index)
            track_list.insert(event.to_index, track)
            updates["track_list"] = track_list
        elif isinstance(event, TrackUnavailableEvent):
            if not (0 <= event.index < len(self.track_list)):
                return self
            track_list = list(self.track_list)
            track_list[event.index] = track_list[event.index].model_copy(
                update={"unavailable": event.unavailable}
            )
            updates["track_list"] = track_list
        elif isinstance(event, PlaybackModeChangedEvent):
            updates["playback_mode"] = event.mode
        elif isinstance(event, RenderersChangedEvent):
            updates["renderers"] = event.renderers
        elif isinstance(event, CurrentRendererChangedEvent):
            updates["current_renderer_id"] = event.renderer_id
            updates["selected_renderer_id"] = event.selected_renderer_id
        elif isinstance(event, PlaybackControlChangedEvent):
            updates["playback_control"] = event.control
        elif isinstance(event, ReceiversChangedEvent):
            updates["receivers"] = ReceiversSnapshot(receivers=event.receivers)
        elif isinstance(event, ModulesChangedEvent):
            updates["modules"] = ModulesSnapshot(
                input_modules=event.input_modules, devices=event.devices
            )
        elif isinstance(event, VolumesChangedEvent):
            updates["volumes"] = event.volumes
        elif isinstance(event, KeepPlayingChangedEvent):
            updates["keep_playing"] = event.enabled
        else:
            return self

        return self.model_copy(update=updates)


class PlaybackStateChangedEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.PlaybackStateChanged
    state: PlaybackState


class RequestMoreTracksEvent(PlayQueueEvent):
    """
    The queue started its last track and no repeat mode will carry it on.

    From SDK 3.24 the server sends it only while its Keep playing setting is
    on, and answers it itself by asking every module that reports
    ``ModuleCapability.CONTINUATION`` through ``InputModule.continue_queue``.
    A module reporting that capability must not also add tracks on this
    event, or the queue would grow twice.
    """

    event_type: PlayQueueEventType = PlayQueueEventType.RequestMoreTracks


class TracksAddedEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.TracksAdded
    tracks: List[Track]
    index: int  # actual list index at which tracks were inserted


class TracksRemovedEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.TracksRemoved
    indices: List[int]


class TrackMovedEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.TrackMoved
    from_index: int
    to_index: int


class PlaybackModeChangedEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.PlaybackModeChanged
    mode: PlaybackMode


class TrackUnavailableEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.TrackUnavailable
    index: int
    # True marks the track as unavailable (URL retrieval failed); False clears
    # the flag once the track has been streamed successfully again.
    unavailable: bool = True
    # User-presentable cause when the module offered one (e.g. an unmounted
    # network share); None for a generic failure.
    reason: Optional[str] = None


class PlaybackErrorEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.PlaybackError
    message: str


class RenderersChangedEvent(PlayQueueEvent):
    """Full snapshot of the known renderers; idempotent by construction, so a
    duplicate or missed event never leaves a client wrong for long."""

    event_type: PlayQueueEventType = PlayQueueEventType.RenderersChanged
    renderers: List[RendererDescriptor]


class CurrentRendererChangedEvent(PlayQueueEvent):
    """Which renderer playback runs on: ``renderer_id`` is the effective one,
    ``selected_renderer_id`` the client's pin (None = automatic)."""

    event_type: PlayQueueEventType = PlayQueueEventType.CurrentRendererChanged
    renderer_id: Optional[str] = None
    selected_renderer_id: Optional[str] = None


class PlaybackControlChangedEvent(PlayQueueEvent):
    """Who drives the output changed: the play queue, or an input plugin
    playing exclusively outside it.

    Always followed by a PlaybackStateChangedEvent describing the new
    controller's playback."""

    event_type: PlayQueueEventType = PlayQueueEventType.PlaybackControlChanged
    control: PlaybackControl = Field(default_factory=PlaybackControl)


class ReceiversChangedEvent(PlayQueueEvent):
    event_type: PlayQueueEventType = PlayQueueEventType.ReceiversChanged
    receivers: List[ReceiverSnapshot]


class ModulesChangedEvent(PlayQueueEvent):
    """SDK 3.17: what some plugin says of itself changed. Every module and
    device, in the shape ``GET /server/modules`` answers, so like
    ``RenderersChangedEvent`` it is idempotent by construction."""

    event_type: PlayQueueEventType = PlayQueueEventType.ModulesChanged
    input_modules: List[ModuleDescriptor]
    devices: List[ModuleDescriptor]


class VolumesChangedEvent(PlayQueueEvent):
    """SDK 3.20: a volume was mounted, unmounted, or changed state. Every
    volume, as ``GET /server/storage/volumes`` lists them."""

    event_type: PlayQueueEventType = PlayQueueEventType.VolumesChanged
    volumes: List[VolumeDescriptor]


class KeepPlayingChangedEvent(PlayQueueEvent):
    """SDK 3.24: the server's Keep playing setting was turned on or off.
    While it is on, a queue reaching its last track is carried on with
    tracks like the ones queued."""

    event_type: PlayQueueEventType = PlayQueueEventType.KeepPlayingChanged
    enabled: bool


class FavoriteChangedEvent(PlayQueueEvent):
    """SDK 3.24: an item was marked a favourite through this server, or no
    longer is one. It tells the other clients showing the item, and is no
    record of the source's favourites: a change made in the source's own app
    sends none, and :class:`PlayQueueState` keeps none of it."""

    event_type: PlayQueueEventType = PlayQueueEventType.FavoriteChanged
    id: EntityId
    favorite: bool


class PlaybackEventReport(PlayQueueEvent):
    """SDK 3.23: something that happened during the current renderer's
    playback, sent as it happens. It does not stop playback, and a run of one
    kind comes as one event at most twice a second, carrying the latest of it.

    ``kind`` names what happened and ``details`` holds what the renderer said
    of it. Later renderers add kinds without a change here, so a client acts
    on the kinds it knows and ignores the rest. Known so far:

    - ``clipping``: ``{clipped_samples}``, samples the renderer's DSP clamped
      in this play since room correction last changed. A zero clears the warning.

    ``play_id`` is the play it happened in, as ``PlaybackState.play_id`` names
    it; None for an event about no play in particular. An event can reach a
    client before the state that announces its play, so a client matches the
    two by it rather than by which came last.

    Not state: ``PlayQueueState`` keeps none of it, so a replay carries no
    playback events."""

    event_type: PlayQueueEventType = PlayQueueEventType.PlaybackEvent
    play_id: Optional[str] = None
    kind: str
    details: Dict[str, Any] = Field(default_factory=dict)
