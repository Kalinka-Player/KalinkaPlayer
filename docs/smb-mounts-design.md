# SMB shares through the mount helper — design

Status: proposed. The numbers on a Raspberry Pi 4 (§1.2) are still to be taken, and the build waits on them.

A **Network share** in My Library is read by the localfiles plugin itself, with the Python SMB client `smbprotocol` (`storage/smb.py`), and the server relays every range a renderer asks for ([architecture.md](architecture.md)). NFS shares and disks go another way: the root helper mounts them under `/media/kalinka`, and the server reads them as files. This design mounts SMB shares the same way, with the kernel's cifs client. A library track on a share is then served like any **Folder on this streamer**, and the Python client leaves the playback path.

It builds what §9 of [drives-and-shares-design.md](drives-and-shares-design.md) planned for SMB, except for that section's third bullet: My Library's Network share does not stay a reader of its own (§4, §6). §11 lists what the maintainer decides.

## 1. Measurements

### 1.1 Measured on a development machine

Throwaway scripts, not in the tree, ran one server from a source checkout (`scripts/dev_run.sh`) with a synthetic DSD512 track (a 36 s DSF of 203 MB) in two places:

- **A local folder.** The server serves it with `FileResponse` from `local_path`, as it will serve a mounted share.
- **The system test's Samba container** (`tests/system/smb`, Samba 4.24.7, SMB 3.1.1 with signing, over loopback). The plugin reads it with the Python client and the server relays it.

A client fetched `/content/localfiles/<id>` the way the renderer does: one range at a time, each asked once the last had arrived, paced to the track's rate. The server process's CPU time, RSS and threads were read from `/proc`. The machine was a 6-core x86-64 PC (Linux 6.12, Python 3.13), not a Pi: the comparison between the columns carries over, the absolute numbers do not.

**Playing DSD512** (5.64 MB/s), paced:

| | Local file | Network share |
| --- | --- | --- |
| 2,048,000-byte ranges, what the renderer asks for DSD, two runs of 3 minutes: range time, median / p99 | 14.2–14.4 / 18.1–18.7 ms | 23.9 / 37.9–38.0 ms |
| Server CPU, share of one core | 2.9 % | 6.2–6.3 % |
| 384,000-byte ranges, what it asks for PCM, 10 minutes: range time, median / p99 | 8.8 / 9.6 ms | 10.9 / 12.9 ms |
| Server CPU, share of one core | 10.7 % | 11.9 % |
| Server RSS, start → end of the 10 minutes | 147.4 → 149.8 MB | 149.8 → 152.7 MB |
| Server threads | 20 | 21 |
| First range of a track just indexed | 42 ms | 41 ms |

**As fast as one client can ask**, 15 s, three runs each:

| | Local file | Network share |
| --- | --- | --- |
| 384,000-byte ranges | 110–122 MB/s, 6.5–7.3 ms of CPU per MB | 57–94 MB/s, 7.4–12.8 ms per MB |
| 2,048,000-byte ranges | 461–464 MB/s, 1.2–1.3 ms per MB | 226–248 MB/s, 2.5–2.7 ms per MB |

**The client's own memory.** In a fresh interpreter already holding pydantic and the plugin's local storage (72.9 MB), importing the plugin's SMB storage added 9.8 MB, and one session reading 8 MiB added 1.8 MB and a thread. The server, the librarian and the embedder each import it and hold sessions of their own once a Network share is configured: up to about 35 MB together.

**A NAS that stops answering**, on today's path. The container's smbd processes were stopped (SIGSTOP) for 60 s during DSD128-paced playback with 384,000-byte ranges. The connection stays up and nothing answers, as with a hung NAS rather than one switched off.

- The range in flight got a 503 after 20.0 s, the content route's read bound. The three tries while smbd was stopped got 503s after 7.8 s, 20.0 s and 3.0 s, the last being the module's call budget.
- `/server/version`, asked every 0.25 s throughout, never took more than 8 ms: the event loop was never held.
- Threads stayed between 20 and 23, and RSS went from 160 to 164 MB.
- Once smbd went on, the next range was a 206 within 0.1 s, with no restart, and the library re-armed its watch and rescanned the share.
- smbprotocol logged three "SMB receive worker died" errors with tracebacks, one per connection that sat idle for 15 s.

What this says:

- **DSD, with its 2 MB ranges.** Relaying through the Python client doubles the server's CPU while playing (2.9 % against 6.2 %), adds about 10 ms to the median range and 20 ms to the 99th percentile, and halves the ceiling. This is the case a mount helps most.
- **PCM, with 384,000-byte ranges.** The request's own cost dominates and the two paths come close: 7.3 ms of server CPU per range on the local path at 14.7 ranges a second. Every Folder on this streamer pays it, and so would a mounted share. #358's rebuild of the plugin's config is 34 µs of it, two per range. On this machine a mount alone does not make PCM playback much cheaper for the server.
- **Playback rates** are far below either ceiling on this machine. Whether that still holds on a Pi 4, whose cores are several times slower, is what M1 measures.
- **The network's round trip** does not exist on loopback, so nothing here speaks to #380, where the link sits idle between the Python client's READs over Wi-Fi. M1 has to.
- **Memory** stayed flat on both paths over 10 minutes. The client costs about 10–12 MB in each process that holds a share.
- **A hung NAS** is bounded on today's path, and it recovers. A mount has to do as well (M3). A read blocked in the kernel can be waited out but not cancelled, so this is the kernel path's largest unknown (§9).

The kernel path itself could not be measured here: cifs cannot be mounted without root, not even in a user namespace, and no Pi or NAS was at hand.

### 1.2 To measure on a Pi 4 before building

Two paths, on a Pi 4 with the server and renderer on it:

- **A**, today's Network share source.
- **B**, a share mounted by hand and added as a Folder on this streamer. Install `cifs-utils`, write the login with `sudoedit /root/smb-test.cred` as `username=` and `password=` lines (mode 0600), then
  ```sh
  sudo mkdir -p /media/kalinka/smb-test
  sudo mount -t cifs //nas/music /media/kalinka/smb-test -o ro,soft,echo_interval=15,uid=kalusr,gid=kalusr,file_mode=0444,dir_mode=0555,iocharset=utf8,nosuid,nodev,noexec,credentials=/root/smb-test.cred
  ```

Against the real Samba NAS, and the system test's container published on the LAN, with a DSD512 album, a DSD128 album, 24/192 FLAC, the chained-Ogg set behind #422, and at least 2,000 tracks. Record the kernel, whether `modprobe cifs` works on each image's kernel, the dialect from `/proc/fs/cifs/DebugData`, `rsize` and `rasize` from `/proc/self/mountinfo`, the Samba version, and the link (Ethernet or Wi-Fi).

| | What | How | Passes when | A | B |
| --- | --- | --- | --- | --- | --- |
| M1 | Sustained DSD512 | Play 10 minutes on each path, on Wi-Fi as in #380, with the renderer's defaults and with #380's overrides; count underruns (`Starting playback` with no seek) and 503s; server CPU with `pidstat -p <pid> 1`; RX bytes per second. Then a `curl` loop of 2,048,000-byte ranges for 60 s. | B has no underrun where A has one; B's ceiling is at least twice A's; B's server CPU is no higher than A's | | |
| M2 | Memory | `VmRSS` of the server, the librarian and the embedder at 0, 10, 30 and 60 minutes of playback; the librarian's peak during a full scan | B flat within 10 MB, and below A by the client's cost | | |
| M3 | A NAS that stops answering | During DSD128 playback, drop the NAS's packets with nft for 2 minutes, and once switch it off. Seconds to the first 503; `curl -w '%{time_total}' /server/version` every second; threads in `/proc/<pid>/task`; RSS; seconds to the first 206 after it returns. On B with `echo_interval` 15 and 60. | No answer of `/server/version` over 1 s; threads back to their count; B resumes without a restart | | |
| M4 | Scan | `POST /indexer/rescan` until `scanning` is false, cold (after dropping caches) and warm | B no slower than A | | |
| M5 | Ogg chains | Index the #422 set: on A count READs in smbprotocol's debug log; on B read the share's READs and bytes in `/proc/fs/cifs/Stats` | B reads each byte from the NAS once | | |
| M6 | Zero 2 W, if at hand | B only: DSD128 and 24/192 FLAC sustained, RSS | No underrun | | |

If M1 or M2 goes against B for a given NAS, such as one that offers only SMB 2.1 or negotiates a small `rsize`, the mount options or the decision itself are revisited before step 2 of §10.

## 2. Decisions

### 2.1 A share is mounted, then read as a folder

An SMB share becomes a record in `base_config.storage.mounts`. The root helper mounts it at `/media/kalinka/<id>` through the same request directory as NFS shares and disks, and from there everything already in place applies:

- **Drives & shares** lists it as a network share, with Mount, Unmount, Mount after restart and Forget, as for NFS.
- **Drives** browses and plays it, and **Add to library** adds a folder of it to My Library as a Folder on this streamer. My Library's folder field already offers network mounts under `/media` (`suggest/local_mounts.py`), so a mounted share appears there with its folders to complete, as #431's comment asks.
- **A library track** on it is served from `local_path` with `FileResponse` (`content_route.py`), in reads of up to 1 MiB. The renderer and its protocol do not change. The kernel reads ahead of a sequential reader with several READs in flight, which is what #380 proposed to build into the Python client by hand.
- **AcoustID's `fpcalc`** opens the file on the mount by name, so a track is no longer copied whole onto local storage first.

The module boundary moves as a result: mounting a share becomes a server storage concern, and localfiles becomes a reader of folders.

### 2.2 The record

`SmbMount(ConfigRecord)` joins `NfsMount` and `DiskMount` in `kalinka_server/config_model.py`:

| Field | |
| --- | --- |
| `kind` | `smb`, titled "SMB share" |
| `label` | as for NFS |
| `host` | a name or an address |
| `port` | 445 |
| `share` | the share's name alone, never a folder in it |
| `username` | empty for a guest |
| `password` | the `password` widget, `repr=False` |
| `domain` | empty; under Advanced |
| `encrypt` | off; on sends `seal` |
| `version` | `auto`, `3.1.1`, `3.0` or `2.1`. `auto` sends no `vers=`, and the kernel settles on SMB 2.1 to 3.1.1, never SMB1. |
| `read_only` | on |
| `at_start` | on |

`credential_scope()` is `(host.lower(), port, username)`, as `SmbSource` has it, so a client that writes the list back without the password keeps it (`config_secrets.keep_unsent_secrets`).

Its id is `smb-` followed by the first 12 hex digits of the SHA-1 of `host.lower():port/share.lower()`, as an NFS share's is of `host:export`. The same share added twice is one device and one directory. A share is mounted whole; a folder inside it is a subpath of the volume, which is how **Add to library** names a folder on a drive.

### 2.3 Credentials

A credential never reaches a log or a client, on any step:

- **In the server.** `GET /server/config` leaves the password out and names it in `secrets_set`, logs show `<secret>`, and the device list says only `password_set`, as for every `password` widget.
- **On the way to the helper.** The request carries `credentials: {username, password, domain}`, each at most 256 bytes and without a newline. `MountRequests` creates the request file at 0600, in a directory only root and kalusr can enter. Today a request stays in that directory until it has run, behind every request before it, and the helper runs them one at a time. So the helper takes a request that carries credentials out of the directory as soon as it has read it, before it mounts anything. `MountRequests.queued`, which `ShareRetries` asks before trying again and which today takes a request's file being gone as the request having run, then counts a request as queued until it is answered, not until its file goes.
- **To mount.cifs.** The helper writes `username=`, `password=` and `domain=` lines to `/run/kalinka-mounts/credentials/<id>`. Only root can enter that directory: 0700, from a new line in `kalinka.tmpfiles.conf`. The file is opened with `O_CREAT|O_EXCL|O_NOFOLLOW` at 0600. systemd-mount gets only `credentials=<path>`, which is all the mount unit and the journal record, and the file is unlinked in `finally`, mounted or not. The kernel keeps the secret for reconnects, so nothing needs the file afterwards.
- **Never echoed.** Any exception while the file is written becomes a fixed "could not write the credentials", so the helper's catch-all, which reports `<type>: <exception>`, never sees a value. Options are checked by name, and an option naming a credential (`user`, `username`, `pass`, `password`, `credentials`, `domain`, …) is refused by its name alone. Today an option that is not allowed is quoted whole in the refusal.
- **A guest** signs in as the Python client does, as `guest` with an empty password, and the request adds the `guest` flag so that mount.cifs never asks for a password. Some servers want an anonymous session (`sec=none`) instead; see §9.
- **What stays visible.** `/proc/self/mountinfo` shows the share and the user name to any local user, as it shows `host:export` for NFS today. It never shows the password.

### 2.4 The helper

`media-mount` gains a `cifs` branch beside `NETWORK_FILESYSTEMS` and `disk`:

- **Source** `//host/share`. The host is checked with `_NFS_HOST`, the share with `^[^\\/\x00-\x1f,]{1,80}$`, and neither may be `.` or `..`.
- **Options** are allowlisted per filesystem: the flags `ro rw soft hard seal guest nobrl nofail _netdev noatime serverino noserverino`; the numbers `echo_interval` (1–600), `actimeo` (0–3600), `port` (1–65535) and `rsize` as now; `vers` in `2.1 3.0 3.02 3.1.1 3`. NFS keeps its own list.
- **Set by the helper**, whatever the request says: `uid` and `gid` of kalusr, `file_mode=0444` and `dir_mode=0555` (`0644` and `0755` with `rw`), `iocharset=utf8`, and `nosuid,nodev,noexec` as on every mount. A request that names `uid`, `gid`, `file_mode`, `dir_mode`, `iocharset` or `prefixpath` is refused.
- **No `retry=1`**, which is mount.nfs's option. systemd's mount timeout of 90 s bounds a host that does not answer, and its "Mounting timed out" already counts as no answer.
- **Without mount.cifs**, mount says "unknown filesystem type 'cifs'" or that it "might need a /sbin/mount.<type> helper program". The helper answers in Kalinka's words instead: "This streamer cannot mount SMB shares: the cifs-utils package is not installed", which the row shows without details.

**Packaging.** `cifs-utils` goes where `nfs-common` is: `Suggests` in `control.in`, and an entry in `install-release.sh`'s `EXTRAS` ("SMB shares cannot be mounted under Configuration → Storage"), which installs it where it can. It is 356 kB installed on Debian 13 (amd64), plus `libtalloc2` and `libwbclient0` (126 and 153 kB) where they are missing, and it runs no daemon. Whether the image build asserts it, as it asserts `fpcalc`, is D2.

### 2.5 What the server asks for

`_ask_mount` sends, for an `SmbMount`: `ro` or `rw`, `soft`, `echo_interval=15`, `port=` when it is not 445, `seal` when `encrypt` is on, and `vers=` unless `auto`.

- `soft` is mount.cifs's default. It is written out because the design relies on it: a call on a share that stopped answering fails rather than waits for ever.
- `echo_interval=15` instead of 60: the kernel takes a server for gone after a few echo intervals without an answer, so this shortens how long a read on a silent NAS holds a thread. M3 settles the value.
- Nothing for `actimeo`, `rsize` or `rasize`: the kernel's defaults stand until M1 and M4 say otherwise.

A change of `host`, `port`, `share`, `username`, `password`, `domain`, `encrypt`, `version` or `read_only` mounts a mounted share again, as a changed NFS record is remounted today; `label` and `at_start` do not.

### 2.6 Rows and words

The storage manager already counts a cifs mount under the media root as a network volume (`is_network_fs`). What changes:

- `describe._kind_name` and `devices.share_summary` take the protocol from the SDK's `mounts.share_protocol`, which already names `cifs`, `smb3` and `smbfs` "SMB": a row says "SMB share", and its summary is `SMB · <server name or host>`.
- `StorageDevice` gains `smb: {host, port, share, username, encrypt, version, password_set}` beside `nfs`.
- `_record_name` gives `//host/share`, and `_unmounted` gives `fs_type: "cifs"`.
- A row's states are the NFS ones: Mounting…, Mounted, Unmounting…, and Failed with its note.
- `ShareRetries` treats an `SmbMount` as it treats an `NfsMount`.

The words come from the mount's own line, in a `smb_failure()` beside `nfs_failure()` in `storage/devices.py`, and follow what the plugin says today (`storage/smb.py`):

| The mount says (expected) | Words | Retried at start |
| --- | --- | --- |
| `error(13)` Permission denied, as a guest | "<name> does not let guests into '<share>'. Sign in with an account." | No |
| `error(13)` Permission denied, with an account | "<name> refused the login as '<user>'. Check the user name and password." | No |
| `error(2)` No such file or directory | "<name> has no share named '<share>'." | No |
| `error(112)` Host is down, `error(113)` No route to host, Connection timed out, Connection refused, Network is unreachable, could not resolve address | "<name> did not answer. Check that it is on and shares over SMB." | Yes |
| `error(112)` Host is down while the port answers, `error(95)` Operation not supported | "<name> offers only SMB1, or an SMB version this streamer does not speak. Turn on SMB2 or SMB3 in its settings." | No |
| A guest refused for want of signing or encryption | "<name> requires signing or encryption, which a guest cannot provide. Sign in with an account." | No |
| Anything else | "Check the connection or share settings.", with the mount's words under Technical details | No |

The left column is what cifs-utils and the kernel are expected to print. Some codes differ between kernel versions, so the privileged system test (§10, step 10) pins them against the Samba container.

"Host is down" is ambiguous: mount.cifs says it both for a host that is off and for one that speaks only SMB1. Before wording it, the server tries a TCP connection to the share's port. A host that accepts is up, gets the SMB1 words, and is not retried. `ShareRetries` asks the same function for an `SmbMount`, rather than matching `share_retries.NO_ANSWER`: "Host is down" in that list would retry an SMB1 host. "could not resolve address" joins `share_retries._NOT_RESOLVED`.

### 2.7 Finding SMB hosts

The server's search for shares already watches `_smb._tcp` over mDNS: `storage/nfs_discovery.py` browses `_nfs._tcp` and `_smb._tcp` with one `Zeroconf`, because a NAS that serves both often announces only SMB. It misses the hosts that never announce, which other means reach: Windows answers WS-Discovery, and Samba a NetBIOS name query. localfiles already asks both (`suggest/smb_discovery.py`, standard library only, zeroconf imported when needed).

- `smb_discovery.py` moves into the SDK as `kalinka_plugin_sdk.smb_discovery`, as drives-and-shares §9 planned and as SDK 3.20 moved the media readers. It is a new module and changes no API.
- The server's search adds its WS-Discovery and NetBIOS probes to its own mDNS watch, not a second one, under `NfsDiscovery`'s pacing: started by the first `GET /devices`, stopped a minute after the last.
- `GET /server/storage/devices` gains `found_hosts: [{address, name, source}]`. A host is not a device row: without the list of its shares there is nothing to mount yet. A new app opens Add network share with the host filled in.
- **Listing a host's shares is not in this version** (D3). It is NetShareEnum over DCE/RPC: new RPC code, or `smbclient -L` from samba-common-bin, several megabytes. The share's name is typed, as in today's Network share form, and the mount is the sign-in check.

localfiles imports the finder from the SDK for as long as it offers the Network share form (§6).

## 3. Contracts

- **REST 0.29**, additive (0.28 is released in 5.24.0).
  - `GET /server/storage/devices`: a device gains `smb` beside `nfs`; the list gains `found_hosts`.
  - `PUT /server/storage/devices/{id}`: `username`; `password`, where absent keeps the saved one and an empty string clears it, making the share a guest's; `encrypt`; `smb_version`. 422 on a device that is not an SMB share.
  - `POST /server/storage/shares`: `protocol`, `nfs` or `smb`, `nfs` by default; `share`, `port`, `username`, `password`, `encrypt`, `smb_version`. `export`, required today, becomes required only for `nfs`, and `share` only for `smb`; 422 otherwise.
  - `GET /server/version` gains `storage.smb: true`.
  - An older app sees SMB shares as network rows with Mount, Unmount and Forget from the flags, and no SMB fields in their dialog; it adds a share only through My Library's Network share, which the handover converts. A new app on an older server sees no `storage.smb` and offers NFS alone.
- **WebSocket**: no change. `volumes_changed` carries SMB volumes as it carries NFS ones.
- **Renderer protocol**: no change.
- **Plugin SDK 3.28**, additive, older plugins unaffected: `ShareToMount` and the optional `ShareHandover` protocol, `StorageLocation.moved_from`, `SourcesChange.replace`, and the module `kalinka_plugin_sdk.smb_discovery`. localfiles pins `>=3.28`.
- **Mount helper requests**: `fstype: "cifs"`, `source: "//host/share"`, allowlisted `options`, and a `credentials` object; results unchanged. An older helper refuses the request, by its first SMB option (`echo_interval=15` is not allowed) before it gets to `cifs`, and the row shows that; the package upgrades both together. A new tmpfiles line creates `/run/kalinka-mounts/credentials`, 0700 root.
- **Configuration**: `base_config.storage.mounts` accepts `kind: smb`. A server older than this rejects such a record in its mounts list, so a downgrade is not supported once an SMB share is saved.
- **Packaging**: `cifs-utils` as `Suggests` and in the installer's extras (§2.4).

## 4. Existing Network share sources

Three facts fix how a saved Network share is handed over:

- A track's id is `track_` and the MD5 of the path it was first indexed at (`utils/id_generator.py`). `indexer_db.move_track` already keeps an id across a change of path: `library_file.current_path` is mutable on purpose.
- The cleanup pass deletes the rows of files outside the configured folders (`FileIndexer.cleanup_stale_tracks`). The paths must therefore be rewritten before the old root leaves the plugin's settings, not after.
- A plugin's settings are the plugin's. The server never reads `input_modules.localfiles.music_sources` by name (§8).

**SDK 3.28** adds, all optional:

- `ShareToMount`: `source_id`; `location`, the library's root as it stores it, such as `smb://nas/music/Albums`; `protocol: "smb"`; `host`, `port`, `share`, `subpath`; `username`, `password` (`repr=False`); `encrypt`; `label`.
- `ShareHandover`, a protocol with one method, `async shares_to_mount() -> list[ShareToMount]`.
- `StorageLocation.moved_from: Optional[str] = None`.
- `SourcesChange.replace: Optional[str] = None`, allowed only with `add`: the record with that id goes as the new one comes, in one commit, so the credentials saved on other records stay.

**The server**, in a new `storage/handover.py`, runs the handover after `StorageManager.start` and after every plugin config change, and only while `can_mount()`:

1. For each enabled plugin that is a `ShareHandover`, each share it lists that has no record is saved as an `SmbMount` with `at_start` on, since the source was saved, and asked for. The server remembers the source ids it has made a record for, in `base_config.storage`, and never makes one again for the same source: a share forgotten in Drives & shares while its Network share source is still listed stays forgotten, and that source stays read by the Python client.
2. A share whose record already exists with another login keeps the record's login. The server logs the source's id, nothing else (D7).
3. Once `after_change` lists the volume as mounted, the server calls `adopt_location` with `StorageLocation(volume_id, subpath, path=<mount point>/<subpath>, label, moved_from=<location>)`, bounded at 30 s. It commits the returned `SourcesChange(add=<LocalSource>, replace=<source id>)` through `apply_changes`; `_commit` in `storage/routes.py` honours `replace` too.
4. A mount that fails leaves the source as it is, still read by the Python client, and the handover tries again at the next start. A restart between steps 1 and 3 resumes at step 3.

**localfiles** implements `shares_to_mount()` from its `SmbSource` records. Given a location with `moved_from`, its `adopt_location` writes `pending_root_move:<old root>` = `<new root>` to `indexer_state` and returns the change.

**The librarian**, before its first scan, applies each pending move whose new root is configured and whose old one is not, in one transaction:

- `tracks.file_path`, `library_file.current_path`, `indexer_failures.file_path` and `album_cluster.primary_folder` are rewritten where they equal the old root or begin with it and a `/`; an album whose files sit in the root itself has the root as its `primary_folder`. The comparison is `substr`, never `LIKE`, as paths hold `%` and `_`.
- `root_signature:<old root>` is deleted. The first scan that finds music records the new root's, which for a mount is `cifs //host/share`.
- The pending key is cleared. A pending move whose config change never committed is dropped unapplied.

**What survives.** Track ids do not change. Album ids are kept by `assign_stable_ids`, which keeps an album's id for the cluster that holds at least half its members. So favourites, playlists, play history, enrichment, embeddings and artwork stay. A cue track's id (`<file id>_cue_<n>`) follows its file's. The first scan finds every file unchanged, by size and whole-second mtime, which on either path are the server's own last-write time, and reads nothing.

**What does not.**

- A moved row's `library_file.device_id` keeps its `smb:<serial>` form until the file is read again, so a file renamed on the NAS before then is indexed as new. That cost is accepted. A local file's device is its `st_dev`, which for any network mount is assigned at mount time, so move detection across a remount is weak for NFS shares today too.
- Folder ids (`folder_ids.encode_folder_id`) are made from paths for browse pages, not stored, so they change harmlessly.
- My Library shows the converted source as a Folder on this streamer at `/media/kalinka/smb-…/<subpath>` (D6).

## 5. A server without the helper

A server run from a source checkout (`make dev-run`), or any install without the package, has no `/run/kalinka-mounts/requests`. `MountRequests.available()` is false, and so is `mounting_available`, as for NFS today.

- **Until Phase 2** the handover does nothing. Drives & shares lists the SMB hosts it finds but offers no Mount, and Network share sources stay, read by the Python client exactly as today.
- **After Phase 2** such a server reads a share only where the operating system mounts it, through fstab, a desktop's file manager or `mount -t cifs` by hand, and the folder is added as a Folder on this streamer. installation.md and development.md say how. A share the handover cannot mount keeps its record and reads as unavailable, with words saying to mount it by hand.
- The system test's Samba container runs rootless, and mounting it needs root, so the kernel path is tested in a privileged job (D9).

## 6. What of the Python client stays

**Phase 1**, what this design builds: all of it, used only where the helper is missing, and for a share only until it has been handed over. Nothing of it is on the packaged playback path once a share is mounted.

**Phase 2** (D1):

- **Removed**: `smbprotocol`, with `pyspnego`; `storage/smb.py`, `smb_transport.py` and `smb_watcher.py`, about 1,100 lines; their tests and `smb_fakes.py`, about 2,300 lines.
- **Kept**: the `SmbSource` record, no longer offered for a new source, and `shares_to_mount()`, so a server upgraded from any older version still hands its shares over. Without them an old `smb` record would no longer validate.
- **Lost**: SMB change notifications. inotify on a cifs mount reports only the writes made through that mount, so shares fall back to the periodic scan, every 15 minutes by default, as NFS shares do today (D4).
- The first-run step that offers a Network share leads to Add network share and **Add to library** instead.

## 7. Issues it closes or changes

- **#380**, DSD512 from a share only just keeps up. On a mount the kernel reads ahead with several READs in flight, which is the fix #380 proposes. It closes on packaged installs once M1 shows it over Wi-Fi, and stays open for the no-helper path until Phase 2.
- **#422**, timing a chained Ogg re-reads overlapping windows. On a mount the re-reads come from the page cache rather than the NAS. It closes when M5 shows each byte read from the NAS once; the Python path keeps it until Phase 2.
- **#358**, the config rebuilt on every storage lookup. A mount does not change it: serving a local file rebuilds the config twice per range too (`_cleared_identity` calls `_require_readable`, which reads `_storage` twice). Measured here at 34 µs a rebuild, it is under 1 % of a range's cost (§1.1), and stays a small fix of its own.
- **#431**, memory and allocation limits. The framing fix is merged (#442). Its items about the SMB client, meaning the sessions, threads and receive workers in the server, the librarian and the embedder, leave the playback path on a mount and leave the tree in Phase 2. The limits on metadata, CUE, audio and artwork allocations, the bounded queues and worker recovery are untouched: they apply to files on any storage. The maintainer's question there, whether to mount SMB as NFS is mounted and find both kinds of host through one channel, is answered by §2.1 and §2.7, with the root helper rather than the supervisor doing the mounting (§8).
- **#144**, follow-ups from the NAS audit, item by item:
  - names Windows forbids: unchanged, as Samba still mangles them for a client without SMB3 POSIX extensions;
  - links followed by the server: unchanged in kind, but on a mount a walk can keep the folders it has seen by `(st_dev, st_ino)`, as `serverino` gives the server's own file ids;
  - composed and decomposed names: unchanged;
  - discovery offers addresses only: unchanged in this version, as shares are still typed (D3); mount.cifs resolves `.local` names only with `libnss-mdns`, like the Python client;
  - volume identity follows the names: changes. A mounted share's identity is its mount source, not the volume serial Samba reports, and a share that is not mounted is a Failed row rather than a 503 at play;
  - rescan cost: unchanged, a listing per folder every 15 minutes;
  - AcoustID copying each track: closes on a mount, and with it that part of #140.

## 8. Rejected

- **Keeping the Python client and making it faster**, with bigger reads and fewer round trips. Every byte would still cross NAS → server → renderer in user space, the pooled sessions and threads would stay in three processes, and #431's suspect would stay on the playback path.
- **Mounting through the supervisor**, as #431's comment considered. The supervisor is installed on images only, and an ordinary install never gets one ([supervisor.md](supervisor.md)). The root helper ships in the kalinka-server package everywhere and already mounts NFS shares and disks against allowlists.
- **A FUSE filesystem for SMB** (smbnetfs, gvfs) inside the service. `kalinka.service` runs with `NoNewPrivileges`, which stops fusermount, and a FUSE daemon costs a Pi more than the kernel client.
- **The server reading `input_modules.localfiles.music_sources` to migrate sources.** It would tie the server to one plugin's record across the SDK boundary. `ShareHandover` lets any library hand its shares over, and lets localfiles drop it when the record kind goes.
- **An SDK call for plugins to request mounts.** A plugin could then mount any share with any login. The handover is a declaration the server acts on with its own records and checks.
- **Indexing a handed-over share from scratch.** Track ids come from the first path, so favourites, playlists, play history, enrichment and embeddings would go, and a Pi would spend hours and MusicBrainz requests on it. The rewrite of paths keeps every id.
- **Listing a host's shares in this version.** It needs new DCE/RPC code or samba-common-bin (D3).
- **The password as a mount option, or in systemd-mount's environment.** The option string is recorded in the mount unit and the journal. Only a root-owned credentials file, deleted after the mount, keeps it out of every log.
- **systemd automount or autofs for shares.** Idle unmounts bring back the delay at first playback that the plugin already warns about for autofs roots.
- **Removing the Python client in the same release.** It would force root into the system test and a hand mount onto every checkout before the kernel path has had a week on a Pi 4 with a NAS (D1).
- **Random `rec_…` ids for SMB records.** A share's id comes from its host, port and share, as an NFS share's does, so the same share added twice is one row and one directory.

## 9. Risks

- **Not measured on a Pi yet.** The design rests on the kernel client costing a Pi less than the Python one. If M1 or M2 says otherwise for a given NAS, the options or the decision are revisited before building. §1.1 also shows that the local path's own cost per range may be what limits a Pi, whichever way the bytes arrive.
- **A hung mount holds threads.** A stat or read on a silent cifs mount blocks its thread until the kernel gives up, a few echo intervals. The content route's 3 s stat bound and the module's `_bounded` free the event loop, not the thread. asyncio's default executor has `min(32, cores + 4)` threads, eight on a 4-core Pi, and every retried range of a hung share can leave one more blocked. M3 measures it. The remedy, if needed, is a lane of threads per volume, as Drives has in `drives/fsio.py`. NFS shares carry the same risk today.
- **A read in flight on a mount has no bound.** Past the content route's 3 s check, Starlette's `FileResponse` stats the file again and reads it on anyio's worker threads (40 by default), with no time limit on either. A range whose first read hangs never becomes the 503 the streamed path gives after 20 s: its 206 headers are out, and the body stalls until the kernel fails the read, and is then cut short. Step 3 of §10 therefore has `_RangeFileResponse` do what the streamed path does: stat the file and make a range's first read before any header, and answer 503 if either does not return within `_OPEN_TIMEOUT_S`. A later read is unbounded on both paths, as the body can then only break off. M3's "seconds to the first 503" then means the same on both paths.
- **Credentials in transit.** They sit in the request file, readable by root and kalusr, until the helper reads it (§2.3). The user name is in `/proc/self/mountinfo`.
- **The order of the migration.** If the old root left the settings before the paths were rewritten, the cleanup would delete the rows, and a later scan would mint new ids. The pending move, applied by the librarian before its first scan and dropped when the config never changed, guards it, and has a test of its own.
- **A handover half done.** While a share is mounted but not yet adopted, the mount and the Python client may both read the NAS. The window closes within one storage change and costs traffic, not correctness.
- **Two SMB paths in the tree** through Phase 1, which is why Phase 2 is proposed for the following release rather than never.
- **Guests on some servers** need `sec=none` rather than an empty login. They would show the guest refusal; retrying with `sec=none` is a possible follow-up.
- **IPv6 literal hosts.** The Python client takes `[fe80::1]`. mount.cifs takes an IPv6 address in the UNC only in some forms, and otherwise through `ip=`. `_NFS_HOST`, which §2.4 checks the host with, accepts a bracketed address, so the cifs branch refuses one by itself, saying so, until the system test shows a form that mounts.
- **Album ids** are expected to survive through `assign_stable_ids`. A library whose folder-first clustering regroups after the rewrite would alias old album ids rather than lose them; the migration test checks artwork keyed on an aliased id.
- **No downgrade** once an SMB share is saved (§3).

## 10. Delivery

Each step ships with its tests in the same commit.

1. **Measure** M1 to M5 on a Pi 4 (§1.2), fill in the table, and settle `echo_interval`, `actimeo` and `rsize`. No code.
2. **The helper.** The `cifs` branch, its option list, the credentials file, the words for a missing cifs-utils, and the tmpfiles line.
   - `test_media_mount.py`: a cifs request runs systemd-mount with `//host/share`, `credentials=<path>` and the options the helper sets; the file is 0600 in a 0700 directory and gone after the mount, whether it succeeded or not; options naming a credential are refused by name; a share name of 81 characters or with a slash is refused; the password is in no result, no stderr line and no recorded command; a request carrying credentials leaves the directory before the mount; a missing mount.cifs gets Kalinka's words.
3. **Records and the manager.** `SmbMount`, `MountRequests.mount(…, credentials=)` writing 0600, `MountRequests.queued` for a request the helper took out before running it, `_ask_mount`, `_record_name`, `_unmounted`, the words for cifs, `ShareRetries`, and the bounded stat and first read of `_RangeFileResponse` (§9).
   - `test_storage_requests.py`, `test_storage_manager.py`, `test_share_retries.py`, and `test_config_secrets.py` with `test_credential_logging_check.py`: the password never in `GET /server/config` or a log, kept across a PUT that leaves it out; a password change remounts and a label change does not; an SMB1 host's "Host is down" is not retried. A content route test: a local file whose first read does not return gets a 503 within the bound, and no header before it.
4. **The device list and API 0.29.** The `smb` target, `found_hosts`, the fields of `DeviceChanges` and `NewShare`, `smb_failure()`, `storage.smb`; the finder moved into the SDK and run by the server.
   - `test_storage_devices.py` and route tests: each mount line to its words; the port probe; the password absent, kept and cleared; 503 and nothing saved without the helper.
5. **Packaging and docs.** cifs-utils in `control.in` and `EXTRAS`; installation.md's shares section; architecture.md's storage paragraph and its Network share bullet; drives-and-shares §9.
6. **SDK 3.28.** `ShareToMount`, `ShareHandover`, `moved_from`, `replace` with its validator; `_commit` honouring `replace`.
7. **The handover in the server.** With a fake plugin and the fake helper: a share gets its record and a request; once mounted, `adopt_location` gets `moved_from` and the change is committed; a failed mount leaves the source and tries again at the next start; a restart between the steps resumes; nothing happens without the helper; a record with another login is kept and only the source id logged; a share forgotten in Drives & shares is not saved again at the next start or config change.
8. **localfiles.** `shares_to_mount`, `adopt_location` with `moved_from`, the librarian's pending moves, and the finder from the SDK.
   - Ids stay the same; the next scan reads no file whose size and mtime match; a move whose config never committed is dropped; the cleanup never deletes a moved root's rows; no log line carries the password.
9. **The app** (KalinkaAI). SMB in Add network share, with the share's name and Guest or Account; the password field showing Password saved in a device's dialog; the SMB summary; a found host opening the dialog filled in; all behind `storage.smb`. Widget tests in `drives_and_shares_screen_test.dart`.
10. **A privileged system test**, opt-in: the real helper mounts the Samba container's share from a request file, Drives & shares lists it, a planted track plays through the content route as a file, the Python client never opens it, and each failure of §2.6 shows its mount line. Then M1 to M3 again on the Pi with the built code.
11. **Phase 2**, on D1: the removals of §6, the first-run step, and the hand mount documented for checkouts.

## 11. Decisions for the maintainer

- **D0. Go or no go after M1 to M3.** The build starts only if the kernel path wins or ties on a Pi 4 over Wi-Fi and survives a hung NAS. Whether to first make the local path's cost per range smaller (§1.1), since a mounted share will pay it, is part of this decision.
- **D1. When Phase 2 comes.** In the same release as Phase 1, or the next, after a week of a NAS on a Pi 4 with the mount. Recommended: the next.
- **D2. cifs-utils.** As nfs-common is, `Suggests` and the installer's extras (recommended); the image build also checking it, as it checks fpcalc; or `Depends`.
- **D3. Share listing.** A typed share name now, NetShareEnum as a later step (recommended), or listing in the first version.
- **D4. Change notifications.** Accept losing them for the periodic scan, as NFS has it.
- **D5. Default options.** `soft`, `echo_interval=15`, no `vers`, `seal` with encryption, kalusr's `uid` and `gid`, modes `0444` and `0555`; `actimeo`, `rsize` and `rasize` left to the kernel unless M1 or M4 says otherwise.
- **D6. A converted source in My Library** shows as the path `/media/kalinka/smb-…/<folder>`, or `LocalSource` gains a label, which changes its schema.
- **D7. Share ids** are `smb-` and a hash of `host:port/share`, so two sources on one share with different logins become one mount with the first login.
- **D8. The host finder** in the SDK, as §9 of drives-and-shares planned (recommended), or in the server alone.
- **D9. The system test.** Keep the rootless run for the Python client through Phase 1 and add a privileged job for cifs (recommended), or have the system test need sudo.
- **D10. API 0.29** and the flag name `storage.smb`.
