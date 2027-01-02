# Kalinka Plugin SDK

Everything a Kalinka Player plugin is built from. A plugin is an ordinary Python package, and it is one of two kinds:

- An **input module** brings music in: a streaming service, a radio directory, a file library, or a receiver such as Bluetooth.
- An **output device** controls the volume and power of an amplifier or speaker.

This guide covers what you can build and the rules to follow. The docstrings in [`src/kalinka_plugin_sdk`](src/kalinka_plugin_sdk) describe every class and argument.

- [Getting started](#getting-started)
- [Write an input module](#write-an-input-module)
- [Write an output device](#write-an-output-device)
- [The plugin's life in the server](#the-plugins-life-in-the-server)
- [Playing tracks](#playing-tracks)
- [Optional features](#optional-features)
- [Describing tracks and catalogs](#describing-tracks-and-catalogs)
- [Playing outside the queue](#playing-outside-the-queue)
- [Settings](#settings)
- [Icons](#icons)
- [Events](#events)
- [Storage and media files](#storage-and-media-files)
- [Optional packages and downloads](#optional-packages-and-downloads)
- [SDK versions](#sdk-versions)

## Getting started

You need Python 3.11 or later. The SDK is not on PyPI, so install it from the repository:

```bash
pip install "kalinka-plugin-sdk @ git+https://github.com/Kalinka-Player/KalinkaPlayer.git#subdirectory=packages/kalinka-plugin-sdk"
```

The quickest way to start a plugin is the [cookiecutter template](../../template/cookiecutter-kalinka-plugin/README.md). It generates the package, a settings model, a smoke test and the build scripts. From a checkout of this repository:

```bash
pip install cookiecutter
cookiecutter template/cookiecutter-kalinka-plugin
```

To run the server from source with your plugin, see [development.md](../../docs/development.md). To ship the plugin, see [plugin-deb-packaging.md](../../docs/plugin-deb-packaging.md).

## Write an input module

This is a complete plugin with one playable track:

```python
from kalinka_plugin_sdk import (
    DirectUrl, EntityId, EntityType, InputModule, ModuleConfig, TrackInfo, TrackSource,
)
from kalinka_plugin_sdk.datamodel import Album, BrowseItem, BrowseItemList, Catalog, Track
from kalinka_plugin_sdk.plugin import InputModulePlugin

SOURCE = "mymusic"


def entity(type, id):
    return EntityId(source=SOURCE, type=type, id=id)


SONG = Track(
    id=entity(EntityType.TRACK, "1"),
    title="First Song",
    duration=180,  # seconds
    album=Album(id=entity(EntityType.ALBUM, "1"), title="First Album"),
)


def track_item(track):
    return BrowseItem(id=track.id, name=track.title, can_add=True, track=track)


def page(items, offset, limit):
    return BrowseItemList(
        offset=offset, limit=limit, total=len(items), items=items[offset : offset + limit]
    )


class MyMusic(InputModule):
    def module_name(self):
        return SOURCE

    def display_name(self):
        return "My Music"

    async def browse(self, entity_id, offset=0, limit=50, filter=None):
        if filter is not None:
            filter.reject_undeclared([])  # this module offers no filters
        return page([track_item(SONG)], offset, limit)

    async def search(self, type, query, offset=0, limit=50):
        found = type == "track" and query.lower() in SONG.title.lower()
        return page([track_item(SONG)] if found else [], offset, limit)

    async def get(self, entity_id):
        if entity_id == SONG.id:
            return track_item(SONG)
        if entity_id == entity(EntityType.CATALOG, "root"):
            catalog = Catalog(id=entity_id, title="My Music")
            return BrowseItem(
                id=entity_id, name=catalog.title, can_browse=True, catalog=catalog
            )
        raise LookupError(f"No such item: {entity_id.to_string}")

    async def get_track_info(self, track_ids):
        return [
            TrackInfo(id=SONG.id, metadata=SONG, source_retriever=self._source)
            for id in track_ids
            if id == SONG.id.id
        ]

    async def get_track_source(self, track_id):
        if track_id != SONG.id.id:
            raise LookupError(f"No such track: {track_id}")
        return await self._source()

    async def _source(self):
        url = DirectUrl(url="https://example.com/first-song.flac")
        return TrackSource(source=url, format="audio/flac")


class MyMusicConfig(ModuleConfig):
    pass


class MyMusicPlugin(InputModulePlugin):
    PLUGIN_ID = SOURCE
    REQUIRES_SDK = ">=3.8,<4"
    CONFIG_MODEL = MyMusicConfig

    def __init__(self):
        self._module = None

    async def setup(self, context):
        self._module = MyMusic()

    async def shutdown(self):
        self._module = None

    def get_interface(self):
        return self._module
```

The server finds plugins through an entry point in `pyproject.toml`:

```toml
[project.entry-points."kalinka.plugins"]
my_music = "my_music:MyMusicPlugin"
```

A few things to know:

- **Ids.** Everything has an `EntityId`, written `kalinka:{source}:{type}:{id}`. The source is your `PLUGIN_ID`. The server opens your module at `kalinka:{source}:catalog:root`.
- **Subclass `InputModule`.** Do not just match its shape. Methods added in later 3.x releases come with a default body, which only a subclass inherits.
- **Playlists and filters are up to you.** `playlist_*`, `list_filter_values` and `get_resource_path` have empty bodies. Override the ones your source supports. If you list no playlists, return `EmptyList(offset, limit)` from `playlist_user_list`.
- **Never ignore a filter.** Raise `UnsupportedFilter` for one you did not declare in `Catalog.filters`. A list that only looks filtered is worse than an error.

### Time limits

The server cancels a call that takes too long and treats it as failed. The limit is **3 seconds**, or **8 seconds** for `get_track_source`.

Set your HTTP timeouts below that and do not retry a request that has already timed out. Start long work in the background and return what you have.

## Write an output device

Subclass `ExternalOutputDevice`, and list what the device can do in `supported_functions()`:

```python
from kalinka_plugin_sdk import DeviceVolume, ExternalOutputDevice, SupportedFunction


class MyAmplifier(ExternalOutputDevice):
    def __init__(self):
        self._volume = 20
        self._on = False

    def supported_functions(self):
        return list(SupportedFunction)

    async def get_volume(self):
        return DeviceVolume(current_volume=self._volume, max_volume=60)

    async def set_volume(self, volume):
        self._volume = volume

    async def power_on(self):
        self._on = True

    async def power_off(self):
        self._on = False

    async def is_power_on(self):
        return self._on
```

Return it from the `get_interface()` of an `OutputDevicePlugin`. In `setup()`, call `context.emitter.set_initial_state()` with an `ExtDeviceState`. After that, dispatch a `VolumeChangedEvent` or `DevicePowerStateChangedEvent` whenever the device changes, including when someone turns its knob. The [dummy device](../kalinka-plugin-dummydevice) is a small working example.

## The plugin's life in the server

| Method | When it is called | What to do |
|---|---|---|
| `setup(context)` | The plugin is loaded | Create your module and open resources. Raise `PluginSetupException` if it cannot work. |
| `get_state()` | Every few seconds | Return a `ModuleState` from what you already know. No I/O. |
| `config_changed(changed)` | The user saved settings | Apply them and return `True`. Otherwise the server shuts the plugin down and sets it up again. |
| `shutdown()` | The plugin is unloaded, updated or switched off | Release everything `setup()` acquired, within 15 seconds. |

`setup()` can follow `shutdown()` in the same process, so leave no sockets, threads or subscriptions behind.

The context carries the plugin's `config`, a `logger`, the event `listener` and, for an input module, the `playqueue`. Some fields are `None` on an older server, so check before using them.

Health checks run every 10 seconds. If your state or capabilities change by themselves, call `context.report_state_changed()` on the event loop and clients hear about it at once. A capability that changes on its own is otherwise not noticed.

### Controlling the queue

`context.playqueue` is a `PlayQueueController`: play, pause, seek, add, move and so on. Two calls deserve a note:

- `add()` takes `Track`s. The queue keeps only their metadata, and asks your module for the audio when each one plays.
- `replace(tracks)` clears the queue and fills it in one step, so nobody sees it empty in between.

## Playing tracks

The server calls `get_track_source(track_id)` each time a track is about to play, not when it is queued. Links that expire are therefore fetched fresh, and a queued track survives your module being offline.

Raise `SourceUnavailableError` if the track exists but cannot play now; the user sees the message. Raise `LookupError` if there is no such track. If you do not override the method, it goes through `get_track_info` and the track's `source_retriever`.

A `TrackSource` says where the audio is:

| Field | Meaning |
|---|---|
| `source` | `DirectUrl` for an absolute URL that supports range requests, `ModuleAsset` for content the server should serve for you, or `SmbUrl` for a file on a network share, which plays only while the server's transcoder is running |
| `format` | Selects the decoder: `audio/flac`, `audio/mp4`, or `application/dash+xml` for DASH |
| `audio_codec` | The codec to display, such as `flac` or `aac`. Leave it out if you do not know it. Never change `format` to fix a label. |
| `disc_image` | For a CUE track: the shared file and the track's frame range |
| `sequential` | The stream only plays from its first byte. See [Playing outside the queue](#playing-outside-the-queue). |

**Content the server serves for you.** For each `ModuleAsset`, the server calls `get_content_info(asset_id)`. Return a `ContentInfo` with a `local_path`, or with a `reader` and its `size`. Return `None` to refuse. Never build the server's URL yourself.

**Tracks in a disc image.** Give `DiscImage` the file's asset, format, sample rate, first frame and end frame. The end is exclusive, so adjacent tracks share a boundary. Count decoded frames at the original rate. A renderer that cannot play exact ranges gets the ordinary `source`, so that must still play just this one track.

## Optional features

Return the optional features your module supports from `capabilities()`. Report one only while it works: leave out favourites, for example, while nobody is signed in.

| `ModuleCapability` | What you promise |
|---|---|
| `AI_SEARCH` | `ai_search()` answers natural-language queries. Reported for you if you override that method. If a setting can turn it off, override `capabilities()` too. |
| `CATALOGS` | Your root leads to catalogs a client can put on its home screen. A receiver leaves this out. |
| `RANKED_SEARCH` | `search()` returns the best matches first, and the server keeps your order. Leave it out if you list alphabetically; the server then ranks by name. |
| `CONTINUATION` | `continue_queue()` suggests tracks to play after the queue ends. Return ids; the server queues them. |
| `FAVORITES` | You keep the listener's favourites. |
| `FIXED_TRACK_FORMAT` | A track's format belongs to the track, as with a file, and does not follow a quality setting. The server then keeps it with queued and collected tracks. |

### Favourites

Implement four methods:

- `add_to_favorite(id)` and `remove_from_favorite(id)` take a full entity id. Adding a favourite twice, or removing something that is not one, succeeds.
- `get_favorite_ids()` returns every favourite in one answer. If you cannot return all of them, raise an error.
- `list_favorite()` lists one kind, most recent first, with the time each was marked in `timestamp`.

| Raise | When |
|---|---|
| `ValueError` | The item can never be a favourite here |
| `LookupError` | There is no such item |
| `SourceUnavailableError` | You cannot answer now |
| `UnsupportedFilter` | You cannot search favourites by text |

The server tells other clients about each change with a `FavoriteChangedEvent`. Your module sends nothing.

### Letter index

A letter index lets a client jump to "M" in a list of thousands of items. Set `Catalog.letter_index` on a catalog that is sorted by name, then return a `LetterIndex` from `letter_index(catalog_id, filter)`.

Each entry holds a letter and the position where it starts. Those positions must match what `browse` lists under the same filter, so take the letters from the same key you sort by. List only letters that are in use, in list order. Use an empty `letter` for anything that comes before the letters. If a folder lists its own tracks after its subfolders, index the subfolders and set `tracks_offset` to where the tracks start.

### Folder contents

Set `Catalog.contents` on a folder for clients to say what is in it before it is opened, such as "Folders" beside an MP3 badge. `folders` counts the folders directly in it, and `formats` lists the distinct formats of the tracks directly in it, the most common first, in the fields `track_format(...)` returns. Leave out what is deeper down. For a folder of many tracks a sample spread through it will do, at the cost of missing a rare format. Leave `contents` unset where answering means reading every folder on the page from a disk or a share, and for the folders a long page has no time left for.

### Root layout

Return a `Preview` from `root_preview()` to choose how clients lay out your root. `IMAGE_TEXT` shows cards. The default, `None`, leaves it to the client, which shows rows.

## Describing tracks and catalogs

Fill in what your source knows and leave the rest unset. Clients show nothing for a missing field and never guess.

**`Track`**

| Field | Meaning |
|---|---|
| `image` | The track's own cover if it has one, otherwise the album's. Keep the album's main cover in `album.image`, which clients use for album grids and headers. |
| `mime_type`, `audio_codec`, `sample_rate`, `bits_per_sample` | The format the source stores the track in, not the stream picked at play time. Build all four with `track_format.track_format()`, which drops values that make no sense, such as a bit depth for MP3. |
| `file_path` | Where the file is, as an absolute path or a share's URL. Only for files the server reads. |
| `folder_id` | The catalog that lists the file. Your `get` and `browse` must answer for it. |

**`Album`**: set `year` to the year the release came out.

**`Catalog`**

| Field | Meaning |
|---|---|
| `live` | The contents change without Kalinka, so clients list it again each time it is shown |
| `on_storage` | It is a folder on a mounted volume |
| `play_individually` | Tapping a track plays only that track and does not queue its neighbours. Meant for radio stations. |

**`BrowseItem.icon`**: what to draw when an item has no picture. One of `track`, `folder`, `usb_drive`, `network_share`, `disk` or `internal_storage`.

## Playing outside the queue

A receiver gets its music from a phone or another app, not from Kalinka's queue. Choose by where the audio comes from:

| Your plugin has | Use |
|---|---|
| A URL or stream the renderer can play, as with a Connect receiver | `context.direct_playback` |
| Raw PCM arriving live, as with Bluetooth or AirPlay | `context.live_audio` with direct playback |
| Its own audio engine that drives the output, as with Roon Bridge | `context.external_playback` |

Only one source holds the output at a time. When the listener plays something else, your hold ends and `on_revoked` is called.

### Direct playback

`acquire(title, listener)` returns a `DirectPlaybackSession`. Pass `seekable=False` if clients cannot seek, as with a live stream.

| Session call | What it does |
|---|---|
| `play(source, track)` | Plays a source now |
| `set_next(source, track)` | Queues one track to follow. Pause and seek keep it; `play()`, `stop()` and `set_next(None)` remove it. It cannot be a sequential source. |
| `show(track, position_ms)` | Changes the track clients see without touching the audio. For a continuous stream that moves to its next song. Sequential sources only. |
| `stop()` | Stops, but keeps the output for the next track |
| `release()` | Gives the output back |

Your listener hears about commands, state, volume and the end of the hold. When a queued track starts, `on_next_started(track)` is called: update your service, but do not play the track again. `on_finished` is called only when nothing was queued.

To advertise DSD only when it can play, use `watch_output_capabilities(listener)`. You are told at once and after every change. `dsd` is `None` while the server does not know.

**Sequential sources.** Set `TrackSource.sequential` when a stream cannot be reopened in the middle. The server will not seek it, and the play queue refuses it. If the renderer changes or reconnects, your hold ends. After a seek in your service, start a new stream and set `timeline_offset_ms` to where it begins. Progress comes only when the state changes, so work out the current position from the last `position` and `timestamp_ns`.

**Streams still being produced.** To serve audio while you are still receiving it, return a `ContentInfo` whose `live` is a `LiveCapture`. Call `append()` as bytes arrive, then `finish()`, and `retire()` when you no longer need it.

- `max_bytes` limits its size. For an endless stream, pass `keep_delivered=False`, and bytes are dropped once read.
- An unfinished capture serves one reader, from the start. After a reconnect, serve a new capture.
- The renderer can play Ogg/Vorbis, FLAC and MP3 this way.
- If you write your own `LiveContent`, limit its storage, readers and waits, and wake readers when they are cancelled. The server gives up on a reader that produces nothing for 30 minutes.

### Live PCM

```python
from kalinka_plugin_sdk import LivePolicy, PcmFormat

source = context.live_audio.create_pcm(PcmFormat(48000, 2, "S24_3LE"))

# Where the receiver delivers audio:
source.offer(pcm_frames)

# In a separate task:
session = await context.direct_playback.acquire("Bluetooth", listener, seekable=False)
await session.play_live(source, track, policy=LivePolicy(60, 250))
```

The two policy numbers are the target delay and the largest buffer, in milliseconds.

- `offer()` never blocks. It takes whole interleaved little-endian frames and drops the oldest audio when full.
- Keep reading from the receiver whether or not you hold the output. Do not encode the audio or write it to disk.
- Call `reset(format)` after a gap or a format change, `session.show()` for a new title, and `source.close()` when the sender disconnects.
- Pausing discards buffered audio. Resuming starts from the live moment.
- Moving to another compatible renderer keeps your hold. A renderer too old for live PCM raises `OutputUnavailable`.

The [live audio design](../../docs/bluetooth-audio-sink-design.md) covers the wire format and limits.

### Your own audio engine

`external_playback.acquire(title, listener)` stops the previous source and opens no renderer. Report what plays with `session.report(state)`, with positions in milliseconds. Call `release()` after your engine has stopped.

`on_revoked` must stop your audio within **3 seconds**, even if that means killing the engine. The server waits for it before the next source starts, so do not acquire or release inside it. Choosing another renderer also ends the hold.

To take part in volume control, first check `getattr(external_playback, "supports_volume", False)`. Then pass `volume_control` to `acquire()` and confirm each level with `session.report_volume()`. Report `supported=False` if the volume is fixed. An amplifier configured in Kalinka takes priority over yours.

### Receiver controls

A receiver can offer pairing, device permissions and disconnecting in the app. Set `RECEIVER` to a `ReceiverDescriptor` and return a `ReceiverControl` from `get_receiver_control()`:

- `snapshot()` returns the state you already hold.
- `execute(command)` does one short action and returns a new snapshot. Raise `ReceiverError(code, message)` to refuse.

Call `context.receiver_changed()` when that state changes, but not for audio or progress. `context.server_name()` gives the streamer's name, and `server_name_changed()` is called when it is renamed.

With `SETUP_WHEN_DISABLED = True`, the plugin is set up even while switched off. Create the controller once, report a disabled state until it is enabled, and handle changes to `enabled` and the name in `config_changed()`.

The [receiver API](../../docs/receiver-control-api.md) describes the messages.

## Settings

Your `CONFIG_MODEL` is a Pydantic model based on `ModuleConfig`, and the app builds the settings page from it. Set `__module_icon__` to a Material icon name.

```python
from pydantic import Field
from kalinka_plugin_sdk import ModuleConfig


class MyMusicConfig(ModuleConfig):
    api_key: str = Field(
        default="",
        title="API key",
        json_schema_extra={"widget": "password", "importance": "simple"},
    )
```

- **Always use the `password` widget for a credential.** The server then never sends it to a client or logs it. Your own logs, exceptions and URLs are yours to keep clean.
- For action buttons, declare an enum dropdown with `one_shot`, `apply_immediately` and `dynamic_options` set to true. In `resolve_options`, include the idle default for older clients. Give each other `ConfigOption` an `action` of `primary`, `secondary`, `destructive` (confirm first) or `cancel` (refresh while pending). Put a device code on the last line of the adjacent status view in backticks. The client sends only the selected action.
- For a credential received during account linking, call `context.save_secrets({"api_key": key})` on the server event loop. Supply paths relative to your plugin. Only string fields with the password widget are accepted. The server saves the fields together and updates `context.config` without calling `config_changed()`. Apply the new values to your workers yourself. A failed save raises an exception. Check for `None` on older servers.
- `validate_config()` checks settings before they are saved. Return a `ConfigIssue` for each problem: an error blocks the save, a warning does not.
- `resolve_options()` suggests values for a field.
- For a list of entries with several parts, such as network shares, use `Records[...]` with a `ConfigRecord`.

## Icons

A plugin can ship its own artwork as SVG or PNG. Provide both sizes: `small` for the mark beside a track, `standard` for everywhere else. They may be the same SVG.

```python
from pathlib import Path
from typing import ClassVar
from kalinka_plugin_sdk import ModuleConfig, ModuleIconFiles

ICONS = Path(__file__).with_name("icons")


class MyMusicConfig(ModuleConfig):
    __module_icon__: ClassVar[str] = "music_note_outlined"
    __module_icon_files__: ClassVar[ModuleIconFiles] = ModuleIconFiles(
        small=ICONS / "small.svg",
        standard=ICONS / "standard.svg",
        monochrome=True,
    )
```

Keep `__module_icon__` as the fallback for older clients and images that fail to load.

**Files**

- Include them in the wheel as package data, at most 256 KiB each. Restart the server to see a change.
- An SVG needs a `viewBox` and must be self-contained: no scripts, embedded bitmaps, fonts or external files.
- A PNG should have a transparent background. 96 px for small and 256 px for standard are good starting points.

**Appearance**

- `monochrome=True` lets the app draw the icon black on light backgrounds and white on dark ones. Without it, the original colours stay.
- The mark beside a track is 18 to 20 logical pixels high. A wide wordmark is fine: icons keep their shape and are never cropped.
- Set `min_height` if the brand has a minimum size. Spotify's is 21. More pixels in a PNG do not make a logo that is shown too small acceptable.

If the artwork is already hosted, set `__module_icons__` to a `ModuleIcons` instead. Its URLs must work without credentials. Packaged files win if you set both.

## Events

`context.listener` delivers what happens in the player. A new subscription first receives the current `PlayQueueState`. Some events worth knowing:

| Event | Meaning |
|---|---|
| `PlaybackStateChangedEvent` | Playback started, paused, moved on or changed format |
| `PlaybackControlChangedEvent` | The output moved between the queue and a plugin |
| `ModulesChangedEvent` | A module or device reported something new |
| `VolumesChangedEvent` | A drive or share appeared, changed or went away. Each `VolumeDescriptor` has a `summary` to show. |
| `FavoriteChangedEvent` | An item was marked or unmarked as a favourite |
| `PlaybackEventReport` | Something happened during playback without stopping it |

**`PlaybackEventReport`.** Act on the `kind`s you know and ignore the rest. The only one today is `clipping`, whose `clipped_samples` counts samples clamped in this play; zero clears the warning. Reports of one kind come at most twice a second. Match a report to its play by `play_id`, not by the current track, since it can arrive before the state that announces the play.

**`OutputInfo.signal_path`** lists what the renderer did to the sound: each `SignalStep`, the delay added, and whether the step was `bit_perfect`. `lossless_path` is true only if every step was and the device takes the decoded format, possibly in a wider integer container. `signal_path` is `None` when the renderer reports nothing.

## Storage and media files

**Finding files.** `kalinka_plugin_sdk.mounts` lists mounts, tells network shares apart and reads what the system knows about a drive. `KALINKA_MEDIA_ROOT` is where the server mounts the drives and shares it manages. `kalinka_plugin_sdk.files` recognises recycle bins, snapshots and hidden files that are not music.

**Reading music.** Install the `media` extra, which brings in mutagen and Pillow:

| Module | Use |
|---|---|
| `media.formats` | Which files can be played |
| `media.tags` | `read_summary()` for tags, sample rate and bit depth; `read_cover()` for the embedded cover |
| `media.folder_art` | `find_folder_cover()` picks the cover from the images beside an album |
| `media.images` | `resize_to_jpeg()` makes artwork sizes |

**Offering "Add to library".** If your plugin keeps a library, implement all three methods of `LibraryAdopter`:

- `location_status()` says whether you already have a folder. Answer from memory.
- `adopt_location()` and `release_location()` return the `SourcesChange` that adds or removes it in your settings.

If your module's pages are themselves folders, implement `StorageBacked` and return each one's place from `storage_location(entity_id)`.

## Optional packages and downloads

**Packages.** A feature that needs a large dependency can have it installed on demand. Declare it in `OPTIONAL_PACKAGES` as an `OptionalPackageSpec`, and name what is missing in `ModuleState.missing_packages`. The app then offers to install it.

- If the package has no wheels for some processors, list the ones it has in `architectures`. When `has_wheels_for(wheel_architecture())` is false, say the feature is unavailable on this device and do not report the package as missing.
- `required_packages()` returns what the current settings need.
- Your package must ship a manifest of what may be installed. End the module that declares the packages with this, and have the build run it as a script. The output goes under `/opt/kalinka/allowed_packages`.

  ```python
  if __name__ == "__main__":
      print_optional_packages_manifest(PLUGIN_ID, OPTIONAL_PACKAGES)
  ```

**Text embeddings.** Use the shared model in `context.embedder` and do not load your own. Its packages may not be installed: `missing_runtime()` names the missing ones, which you offer as optional packages. On a server before SDK 3.12 the method does not exist, so look it up with `getattr`.

**Decoding audio.** To analyse music, ask `context.transcoder` for samples instead of bundling a decoder. It reads files, `http` addresses and SMB shares, in every format the renderer plays, DSD included:

```python
from contextlib import aclosing
from kalinka_plugin_sdk import TranscodeOutput, TranscodeSource

source = TranscodeSource("file:///music/a.dsf", "audio/dsd", start_offset_ms=60_000, length_ms=10_000)
output = TranscodeOutput("audio/wav", sample_rate_hz=48_000, channels=1, bits_per_sample=32)
async with aclosing(await context.transcoder.open(source, output)) as audio:
    ...  # GET audio.url
```

- Each track is converted as its own `TranscodeOutput` says, whatever the user's transcoder settings are.
- For fragments of a track, open one stream for each, with an offset and a length. They decode side by side.
- Start reading a stream as soon as it is open: one nobody reads within 30 seconds is closed.
- Close a stream as soon as you have read it: the transcoder runs only a few at a time, and playback needs it too.
- The address works on the server's machine only, a worker process of yours included.
- `context.transcoder` is `None` on an older server. The transcoder may also not be running: `available` says so, and `open()` then raises `TranscoderUnavailable`. Have a fallback, or say what is missing in `get_state()`.

**Downloads.** `downloads.download_file(url, dest)` fetches a model or an index. It replaces `dest` only when the download is complete, and returns `False` after logging the reason if it fails. It blocks, so run it in an executor.

## SDK versions

The SDK has its own version number, separate from the player's. Minor versions only add things. A new major version may break plugins.

Declare the oldest version you need in both `REQUIRES_SDK` and your package's dependencies, for example `>=3.20,<4`. The server does not load a plugin whose range excludes its SDK. To support older servers too, ask for less and check for the feature at run time.

| SDK | Added |
|---|---|
| 3.4 | `DirectPlayback`, `PlaybackControl` |
| 3.5 | `LiveContent`, sequential sources, `timeline_offset_ms` |
| 3.6 | `set_next()`, `on_next_started()` and `stop()` for direct playback |
| 3.7 | `ExternalPlayback` |
| 3.8 | `get_track_source()`; the queue's `add()` takes `Track`s |
| 3.9 | `watch_output_capabilities()`, `tracks_to_add()` |
| 3.10 | `PlayQueueController.replace()` |
| 3.11 | `LiveCapture`, `show()`, `seekable=False`, volume for external playback |
| 3.12 | `missing_runtime()`, `architectures`, optional package manifests |
| 3.13 | `capabilities()`, `AI_SEARCH` |
| 3.14 | `CATALOGS` |
| 3.17 | `ModulesChangedEvent` |
| 3.18 | Plugin icons, `Album.year` |
| 3.19 | `audio_codec` on `TrackSource` and `PlaybackState` |
| 3.20 | Storage, media and file helpers, `LibraryAdopter`, `config_changed()`, `Track.image`, `Catalog.live`, `Catalog.on_storage`, `BrowseItem.icon` |
| 3.21 | Live PCM, receiver controls, applying settings without a restart |
| 3.22 | `RANKED_SEARCH`, `NameMatch.relevance`, `root_preview()` |
| 3.23 | `report_state_changed`, `signal_path`, `PlaybackEventReport`, `play_id`, `play_individually` |
| 3.24 | `FAVORITES`, `FavoriteChangedEvent`, `CONTINUATION` |
| 3.25 | `SignalStep.bit_perfect` |
| 3.26 | `download_file()` |
| 3.27 | Musepack files |
| 3.28 | Track format fields, `FIXED_TRACK_FORMAT` |
| 3.29 | `file_path`, `folder_id`, `DiscImage` |
| 3.30 | Letter index, `ConfigOption.action`, `context.save_secrets`, `context.transcoder`, `SmbUrl`, `Artist.loose_track_count`, `TrackSource.sample_rate` |
| 3.31 | `Catalog.contents` |

## Contributing

See [CONTRIBUTING.md](../../CONTRIBUTING.md). The SDK is licensed under GPL-3.0-or-later.
