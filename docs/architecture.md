# Architecture

The core, the plugins and the renderer each live in their own package. A renderer discovers the server over mDNS and connects out to it, then fetches media over HTTP from a URL the server supplies. One URL can span several compatible tracks. See the [playback diagram and examples](continuous-playback.md#playback-paths). What a renderer must do to be one is written down in [`native-renderer-design.md`](native-renderer-design.md), so the bundled ALSA renderer is an implementation of that contract rather than the only possible one.

```
packages/
├── kalinka-server            # Core server, REST/WS API, queue, config (pure Python)
├── kalinka-renderer          # Network audio renderer: native ALSA player (C++)
├── kalinka-transcoder        # Converts tracks and serves them over HTTP, for the server (C++)
├── kalinka-plugin-sdk        # Shared plugin interface & helpers (mandatory dependency)
├── kalinka-plugin-localfiles # My Library: indexer, enricher, embedder, searcher (most complete)
├── kalinka-plugin-jamendo    # Jamendo streaming source (Creative-Commons catalog)
├── kalinka-plugin-musiccast  # Yamaha MusicCast volume/power control
└── kalinka-plugin-dummydevice# Mock playback device for development/CI
```

Plugins are ordinary Python packages discovered at runtime via package metadata. You can add or remove functionality without touching the server core. To create your own, start from the cookiecutter template under [`template/cookiecutter-kalinka-plugin/`](../template/cookiecutter-kalinka-plugin/) and read its README. Plugin Debian packaging conventions are documented in [`plugin-deb-packaging.md`](plugin-deb-packaging.md).

The transcoder runs beside the server, converts tracks and serves them over HTTP. The server controls it over a Unix socket, `/run/kalinka-transcoder/control.sock` ([protocol](../packages/kalinka-transcoder/proto/kalinka/transcoder/v1/transcoder.proto)), so both must run as the same user. Renderers read the audio from port 8010. Supported server installations include it by default. A renderer-only machine needs no transcoder. Direct playback remains available while the service is offline. Plugins use it through `context.transcoder`. See its [README](../packages/kalinka-transcoder/README.md).

## Where the audio comes from

The URL a renderer is given points either at the source or at the server. The plugin that owns the track chooses which, with the [`TrackSource`](../packages/kalinka-plugin-sdk/src/kalinka_plugin_sdk/inputmodule.py) it returns:

- A `DirectUrl` is the source's own address. The renderer fetches straight from it, and no audio passes through the server. Jamendo and UPnP use it.
- An `SmbUrl` is a file on a network share. The C++ transcoder serves the original bytes over HTTP or converts the audio when requested.
- A `ModuleAsset` names content the plugin holds. The server can serve it at `/content/<module>/<asset>`, on the server address the renderer dialed to register. The renderer then only ever has to reach the server it already talks to, and the plugin never has to know which of the server's network interfaces that is. A live stream a plugin produces as it plays (`ContentInfo.live`) is served this way too.

Either way the source goes out in the container the plugin named, unless the renderer says it does not decode that one. A renderer lists the containers it decodes when it registers (`Capabilities.formats`), and a track in one it does not list is passed over, with the reason shown on the track. The exception is a DASH presentation for a renderer that plays MP4, a browser being one: the server serves it at `/repackaged/<id>` as the one MP4 file it amounts to. The file's header is written from the sample tables of every segment, read once when the track is queued up, and its audio is still each segment's own bytes, fetched as the renderer asks for them, so nothing is decoded and nothing is kept ([`dash_remux.py`](../packages/kalinka-server/src/kalinka_server/dash_remux.py)).

Anything else goes through the transcoder, if it is running. Each renderer has its own **Audio conversion** settings, kept by the server:

- **Automatic** transcodes to PCM what the renderer cannot decode, a sample rate its output does not accept (`Capabilities.accepted_rates_hz`), and lossless audio above the rates its output plays without resampling (`Capabilities.output_rates_hz`). A browser states only the second, and a renderer behind PipeWire or PulseAudio only the first. DSD is converted too, with the DSD settings chosen there, unless the renderer says it sends that rate to the DAC as native DSD or DoP (`Capabilities.dsd_output`).
- **Enabled** applies the chosen transport and rate to each track except live audio. A file that matches both plays directly unless it joins an active continuous conversion. For a CUE track, Core compares the original disc image when the renderer can enforce the track boundaries.
- **Disabled** keeps the original audio. The C++ service can still read SMB files for the renderer.

While **Direct output** is on, only a source the renderer cannot read is transcoded: losslessly, at its own rate, and never DSD to PCM.

Core uses the selected stream’s rate when the source supplies one. For files with a fixed format it can also use the library index. A missing rate alone never forces resampling.

Changing the settings prepares a replacement while the current stream plays. A newer selection cancels that work. If the replacement falls more than 250 ms behind playback, Core tries once at the current position. If it still lags, the current stream continues.

If a conversion fails to start and the renderer can play the source, it gets the source unchanged. A renderer then converts DSD itself.

The native renderer and transcoder use the same `AudioStreamSwitcher` to join decoded sources before processing. Renderer capability `music_pcm` level 1 enables continuous PCM and FLAC responses. Level 2 adds Ogg Vorbis. Core supplies successors before the producer drains. The renderer’s playout cursor determines the current item. A seek keeps the play ID and replaces the reader with one starting at the requested frame. See [continuous playback](continuous-playback.md). The choice is made in [`source_delivery.py`](../packages/kalinka-server/src/kalinka_server/source_delivery.py) and the streams are managed in [`transcoded_sources.py`](../packages/kalinka-server/src/kalinka_server/transcoded_sources.py).

My Library supplies a `ModuleAsset`. For conversion, Core resolves the asset to a local path, SMB source or HTTP URL. The C++ transcoder reads it and serves the converted audio. Direct playback of a local file uses the library content endpoint, even on a renderer running on the server itself.

- A **Folder on this streamer** is read from disk by the server process. A share the operating system mounts counts as one. Only the first range of a track, and one every couple of minutes after it, waits for the folder to be checked and the track looked up; the ranges between check only that the file is still the one checked, by device and inode, so a lost mount is still a 503 ([`vouched_tracks.py`](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/vouched_tracks.py)). The server reads a range in one 1 MiB read.
- A **Network share** in My Library exposes its SMB location in `ContentInfo.smb`. For direct playback the C++ service opens one SMB file and serves the renderer’s HTTP byte ranges unchanged. The renderer decodes, seeks and joins tracks. Python resolves the source and owns the route lifetime. If the service is offline or refuses the reservation, the module’s [reader pool](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/storage/reader_pool.py) can still supply the original file through the [content endpoint](../packages/kalinka-server/src/kalinka_server/ranged_content.py).

So when sizing a server for a library, count the renderers: each one playing a library track is a stream the server sends, and with a share also a stream it receives, since every byte travels NAS → server → renderer. How much a renderer asks for in each request is its *Network request size* setting (`buffers.network_request`), or for DSD half its *DSD network buffer* (`buffers.network_dsd`), 2 MB by default.

## API overview

The server exposes a REST API (FastAPI) plus WebSocket channels for live state. Highlights:

| Area      | Endpoints (examples) |
|-----------|----------------------|
| Queue     | `GET /queue/{list,state,control}`, `POST /queue/{add,replace}`, `PUT /queue/{play,pause,next,prev,stop}`, `PUT /queue/current_track/seek`, `PUT /queue/{mode,clear,move}`, `POST /queue/remove` |
| Browse    | `GET /browse`, `GET /browse/{id}`, `GET /get/{entity_id}`, `GET /genre/list` |
| Search    | `GET /search/{search_type}/{query}` (fuzzy), `GET /ai_search?query=...` (semantic) |
| Library   | `GET /favorite/ids`, `GET /favorite/list/{type}`, `PUT /favorite/add/{id}`, `DELETE /favorite/remove/{id}` (favourites, asked only of a source that lists `favorites`), playlists (`/playlist/{create,update,delete,list,add_tracks,remove_tracks}`) |
| Devices   | `GET /device/list`, `GET/PUT /device/{get,set}_volume` |
| Server    | `GET /server/{config,config/schema,version,modules,optional_packages}`, `PUT /server/{config,restart}`, `GET /indexer/status`, `POST /indexer/rescan`, `GET /resource/{file}` |
| Storage   | `GET /server/storage/volumes`, `POST /server/storage/volumes/{id}/{eject,mount}`, `GET /server/storage/folders?path=`, `GET /server/storage/location?entity_id=`, `POST /server/storage/{adopt,release}` (API 0.21); `GET /server/storage/devices`, `POST /server/storage/devices/{id}/{mount,unmount}`, `PUT`/`DELETE /server/storage/devices/{id}`, `POST /server/storage/shares/probe`, `POST /server/storage/shares` (API 0.22), `GET /server/storage/smb`, `POST /server/storage/smb/{list,connect}`, `POST /server/storage/shares/open` (API 0.32) |
| Live      | `WS /queue/ws`, `WS /device/ws`, plus SSE-style `GET /queue/events`, `GET /device/events`; the queue's channels also report renderers and, from API 0.19, the module listing (`modules_changed`), from API 0.21 the volumes (`volumes_changed`), from API 0.24 what happens during playback (`playback_event`), and from API 0.27 a favourite marked or unmarked through the server (`favorite_changed`) |

**Storage and Drives** (API 0.21; Drives & shares 0.22, network browsing 0.32). The server mounts USB drives itself: a udev rule starts `kalinka-media-mount@.service`, which runs `/usr/lib/kalinka/media-mount` as root to mount the filesystem read-only at `/media/kalinka/<filesystem UUID>`. Before it mounts a disk, the helper holds the disk's read-ahead to 2 MiB: a USB bridge that reports its largest transfer as the optimal one gets 64 MiB from the kernel, and a track playing from the disk then waits behind each 64 MiB burst, its own and the library's. NFS shares and extra disks kept under `base_config.storage.mounts` are mounted the same way: the server, which runs unprivileged, writes a request to `/run/kalinka-mounts/requests`, `kalinka-mounts.path` hands it to the helper, and the helper checks it against fixed allowlists and writes its answer to `/run/kalinka-mounts/results`. At start the server asks only for the records with `at_start` on; saving a record mounts nothing by itself. With automount off, the helper still mounts the USB drives the server lists in `/var/lib/kalinka/storage/mount-when-present`, the kept ones with `at_start` on. Drives & shares ([drives-and-shares-design.md](drives-and-shares-design.md)) is what edits the records: `GET /server/storage/devices` lists every drive and share the server could mount, mounted or not, with the actions that apply to each; its mount and unmount wait up to 10 s for the helper's answer, and a server without the helper's request directory offers none. `kalinka_server/storage/nfs_discovery.py` looks for NFS exports while it is asked, from mDNS announcements and the hosts of saved shares, with rpcbind and the mount daemon's `EXPORT` call. The storage manager (`kalinka_server/storage`) watches mountinfo and lists every volume: the server's music folder, Kalinka's own mounts, and disks mounted under `/media`, `/mnt` or `/run/media`.

**Drives & shares** (`kalinka_server/drives`, module `drives`) browses and plays mounted volumes without an index. When network browsing is available, the source stays visible with no drive attached. Its live catalogs refresh when storage changes. Local disks show tags and cover art. Network folders use filenames and external artwork to avoid opening audio files for the visible page. Core owns discovery and temporary mounts. Adding an SMB folder gives the bundled LocalFiles plugin the selected native share path and its sign-in. Adding an NFS folder saves its mount and local source together. See [network browsing and library access](drives-and-shares-design.md#9-network-browsing-and-library-access).

Settings picks a music folder through `GET /server/storage/folders`, which lists folders, never files, on the volumes and under `/home`; Drives itself serves only mounted volumes. A plugin that is a `LibraryAdopter` (`location_status`, `adopt_location`, `release_location`) is offered folders from any input module that is `StorageBacked`: `POST /server/storage/adopt` and `/release` apply the `SourcesChange` it returns, one record added to or removed by id from a record list of its settings, through the same commit as `PUT /server/config`, so saved credentials on the other records stay.

`POST /indexer/rescan` (API 0.16) returns `202 {"status":"accepted"}` after
requesting the localfiles librarian's normal folder check. Requests coalesce
into one pending check, including while a check is already running. The
existing librarian process handles it with the same file-stability and
unavailable-storage guards as scheduled checks. The response is 404 when
localfiles is unavailable, 501 for an older plugin, or 503 when its worker
is unavailable.

`GET /indexer/status` retains its module → stage structure. The localfiles
`indexing` entry is present even when idle and adds `rescan_supported`,
`available`, `scan_pending`, `scanning`, and `last_scan_at` (UTC Unix seconds,
or null before the first completed check). `scanning` covers discovery through
cleanup; progress counters stay zero until changed files have been indexed.
The completion time survives restarts and advances on checks with no changes,
but not on an aborted check. Watcher events do not postpone the periodic check
or update that completion time. Tracks are in the library once `indexing` is
done; the `organizing` stage that follows counts what the check has left:
filling in what paths say where tags are missing, hashing embedded pictures,
grouping tracks into albums and giving albums their covers. It stays zero
between checks. Both stages leave one core free for playback, and the audio
embedder waits for them to finish, after watched changes too, so a new
library is usable before its embedding starts.

`POST /queue/add` takes a JSON list of entity ids, tracks or containers such as albums, playlists and folders, which it expands to their tracks, and appends them or inserts them at `?index=`. `POST /queue/replace` takes the same list without an index and replaces the queue with it in one request, which is what a client's play-now calls. Past the queue limit (1,000 tracks, 100 on a demo server) both answer 409 and change nothing; for a replacement only the new tracks count. A clear followed by an add would instead have emptied the queue before the add was refused. A replacement that comes to no tracks, such as an empty folder, answers 422 with the code `no_tracks` and also leaves the queue alone. Servers before API 0.12 answer `/queue/replace` with 405 from their browser-player mount at `/`, or with 404 where they have no such mount.

On image boxes, `kalinka-supervisor` serves a separate [control page and API](supervisor-control.md) on port 8001, independent of the server: the page at `/`, `GET /info` (version, protocol and the box's identities), `GET /v1/{status,dashboard,reinstall/log,plugin-removal/log,soundcard,timezones}`, and `POST /v1/actions/{restart_core,reboot,poweroff,reinstall,remove_plugin,set_soundcard,set_timezone}`. `set_soundcard` sets a Raspberry Pi up for its DAC HAT; `set_timezone` sets the box's time zone through systemd-timedated. `GET /renderer/list` gives each renderer's `address`, where a client finds the supervisor of a box that runs only a renderer.

## Configuration & tuning

- The server reads `kalinka_conf.cfg` (JSON): `/etc/kalinka/kalinka_conf.cfg` in production, `$KALINKA_PREFIX/etc/kalinka/kalinka_conf.cfg` from a source checkout. Plugin settings live in the same file, which holds only the values changed from their defaults, so a missing file means a server running on defaults.
- Core stores plugin overrides (`input_modules.*`, `devices.*`) and credential fields in one authenticated AES-256-GCM record with a fresh nonce per save. This covers credentials inside lists and settings for plugins that are no longer installed. Supervisor can still read the public server interface, port and management settings directly. The API keeps its existing redaction rules.
- Each installation creates a random 256-bit key under `var/lib/kalinka/private/config.key` in its prefix. A custom configuration outside `etc/kalinka` uses `.kalinka-private/config.key` beside the file. Startup migrates plaintext settings by atomic replacement. See [moving saved settings](installation.md#moving-saved-settings) for recovery and downgrade considerations.
- Most settings are editable live from the app's **Settings** screen and persisted to the `.cfg` files. The server exposes its config schema at `GET /server/config/schema` so the app can render forms. A module's or device's settings apply as they are saved: its on/off switch sets it up or shuts it down there and then, and any other change reaches the plugin, which is set up again on the new values unless it takes them in itself (`PluginBase.config_changed`); while that happens the module reports "Restarting…" and a renderer fetching from it is told to retry. Each field and collection of the schema says what a save costs in `apply`: `instant`, or `restart_required` for the few server settings read once at startup (port, interface, text embedding, streamer management, screen) and for a plugin switch that turns on a feature whose packages install at the next start (AI search, generated album art); a save holding one of those is left for that restart, which installs them.
- **Release check.** At start and then hourly the server reads the public `releases.atom` feeds of KalinkaPlayer and KalinkaAI on GitHub (`kalinka_server/update_check.py`), which is what `GET /server/update` and auto-upgrade go by. A check that cannot fetch one of the feeds, as on a streamer that starts before its network is up or joins Wi-Fi later, is tried again 1, 3 and 8 minutes later and then every 5 minutes until both answer, when the hourly rhythm resumes; a save of the setting starts that over. `base_config.server.update_check` (**Check for updates**, on by default) turns it off: the server then reads no feed and forgets what it had found, so `GET /server/update` reports `update_check_enabled: false` and offers nothing, and auto-upgrade has nothing to install. Saving the setting wakes the check, so turned back on it looks at once rather than at the next hour.
- **Release notes.** When a releases feed has changed since the last check, the server also reads that repository's releases from the GitHub API and keeps the notes of each component's latest minor release and its patches in `var/cache/kalinka/release_notes.json` (`kalinka_server/release_notes.py`). `GET /server/release_notes` serves that copy, so the app can show it offline and with the release check off. A `> [!IMPORTANT]` callout in the notes is the release's announcement, which the app shows once on Home when that release is installed; [writing one](../RELEASING.md#announce-something-in-the-app) needs no code. Earlier releases with an announcement are kept too while they are among the repository's newest 50. The install steps and commit lists the release workflows add are left out; a workflow that changes how those begin needs the same change there.
- **Smart Search** is opt-in. For My Library, turn on **AI search** in the localfiles module config — one switch covers both indexing the library and answering queries. On first run it downloads the CLAP ONNX models to the model directory (default `/var/lib/kalinka/models`, or `$KALINKA_PREFIX/var/lib/kalinka/models` when running from source) and embeds tracks in the background; watch progress via `GET /indexer/status`.
- **AcoustID** identifies a recording by sound. A saved application key takes precedence over the key in the release package. The packaged key alone leaves fingerprinting off. **Connect to AcoustID** starts [device approval](https://acoustid.org/webservice#request-a-user-key-link). The server encrypts the pending key in settings, shows the approval link and code, and polls until approval, refusal or expiry. Only approval replaces the active user key. The librarian receives changes over a private pipe and refreshes the source between enrichment passes. Lookups use the `Acoustid-App-Key` and `Acoustid-User-Key` headers. Existing installations with only a configured application key can still look up tracks until AcoustID requires the user key on 1 January 2027. After error 21 (user key required), 4 or 6 (key refused), missed tracks stay in `acoustid_owed` until a lookup succeeds. Tracks whose audio would have to be read while music plays wait there too: the server keeps a flag for the librarian (`playback.py`) that clears once nothing has played for five minutes. The librarian then reopens them 50 at a time. Changing the user key alone leaves the enrichment fingerprint unchanged.
- Re-embedding is driven by `CLAP_MODEL_VERSION` in `embedding_utils.py`, not by config; bumping it in code forces a rebuild after a model change. See [`clap_onnx_release.md`](../scripts/clap_onnx_release.md).
