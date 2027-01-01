# My Library

Kalinka starts while My Library checks the configured music folders in the
background. Each folder becomes available for playback as its path is resolved
and its storage is verified. If a drive is slow to mount, settings show
**Checking music folders…** and the saved library remains available to browse.

The local library indexes MP3, FLAC, WAV (`.wav`, `.wave`), Ogg Vorbis (`.ogg`, `.oga`), MP4 audio (`.m4a`, or `.alac` as some rippers name Apple Lossless), raw AAC (`.aac`), DSF (`.dsf`) and DSDIFF (`.dff`) files from local folders and configured network shares.

The root offers **Folders** ("As on your storage"), **Albums**, **Artists**, **Tracks** and **Recently added**, followed by **Favourites** and **Playlists** when present. Folders keeps the existing `files` catalog ID and stays available before indexing; the music categories appear once tracks have been indexed. Albums, Artists, Tracks and Playlists browse alphabetically, ignoring case and accents. Albums, Artists, Tracks and folders declare `letter_index`: `letter_index` says where each first character starts in the listing, under the same filters. A folder's index covers its subfolders, then says where its own tracks start. Folders has one while a single music source holds tracks; several are listed as configured, not by name. Each folder's `contents` says how many folders and which formats are directly in it, read from at most 20 of its tracks, spread evenly through it, so a larger folder can hold a rare format it does not name. A page spends about a second at most on this, and the folders it did not get to have no `contents`.

Tracks, albums, artists and playlists can be marked as favourites. **Favourites** lists them with one shelf per kind, the most recently marked first. Favourite tracks, albums and artists survive **Rebuild library**; favourite playlists go with the playlists it removes. An album the scanner regroups stays a favourite. A favourite whose files are gone is hidden until they come back; one on a share that is offline stays listed, as the rest of the library does. **Singles & loose tracks** cannot be marked.

Albums starts with **Singles & loose tracks** when the existing `unknown_album`
umbrella contains tracks. It includes loose tracks with both known and unknown
artists. Named one-track albums remain ordinary albums. The umbrella appears
as a read-only playlist in the Albums grid, with the current loose-track count
as its subtitle. It can be played or queued and lists its tracks by title with
individual artwork. Its local ID stays `unknown_album`; old album links still
resolve, and the database sentinel and file tags are unchanged.

Each root category carries a bundled banner in three sizes, served through the module's existing resource endpoint. The JPEGs are in `src/kalinka_plugin_localfiles/catalog_artwork/`; they are included in the package and need no runtime generation or network access. They are rendered from the SVGs in `artwork/` by `scripts/render_catalog_artwork.py`; Playlists uses the generic catalogue banner, and Favourites has none. Earlier versions stay in the package so links clients already hold still resolve, and `prompts.json` records how the first photographic versions were generated.

Loose files in a configured library root or a generic container such as
`Music` or `Downloads` are listed individually in Recently Added. Those
directory names do not become albums; album tags and cue sheets still name
albums there. Numbered filenames such as `track-02.flac` do not supply an
artist. AcoustID can correct a guessed artist even after a text search matched
that guess, while artists read from tags are preserved. Its recording matches
do not assign album membership.

To identify tracks by sound, open **My Library** settings. Under **AcoustID account** choose **Connect to AcoustID**. If your app shows a dropdown, select the action and press **Apply**. Follow the link shown there, or enter the code at [acoustid.org/link](https://acoustid.org/link) on another device. Sign in and approve Kalinka. The player checks for approval in the background and resumes missed lookups without a rescan.

**Cancel pending connection** keeps the previous account. **Disconnect from AcoustID** forgets the account on this player and stops fingerprint lookups. A custom application key stays saved for reconnecting. To revoke access at AcoustID, remove Kalinka from your connected applications there.

Existing application and user keys keep working. If your build has no bundled application key, enter a [registered application key](https://acoustid.org/new-application) before connecting. A listener can sign in with a different account from the one that registered the application.

Fingerprinting reads two minutes of a track's audio, so while MusicBrainz is unreachable, a track whose tags name it waits for up to half an hour: once MusicBrainz identifies it, its audio need not be read. The fingerprint is kept and looked up again on later attempts until the file is indexed again.

No track is taken up for fingerprinting while music plays, since a high-rate track may need all that a network share or disk can deliver, and one being read from a share is dropped when music starts. Until nothing has played for five minutes, new tracks show what the other sources found.

MusicBrainz matching can use a copy of its database on the streamer instead of musicbrainz.org, which allows one request a second and is often busy. **MusicBrainz database**, in the module's settings, chooses:

| Choice | Matching uses |
| --- | --- |
| Automatic | A local copy, when the disk has at least 4 GB to spare beside it for your library; musicbrainz.org otherwise |
| Web | musicbrainz.org |
| Local copy | A local copy, as long as it fits |

The copy takes about 2.2 GB and downloads by itself, continuing where it was after a restart. The settings and the log show how much has arrived and about how long the rest takes. Until it is complete, matching uses musicbrainz.org; then everything still unmatched is looked up again. Once a copy three months newer is published, that is downloaded beside the old one, if there is room for both, and takes its place. A copy found damaged is removed, and downloaded again a day later. It is kept as `musicbrainz.db` in Kalinka's state directory unless **Local copy file** says otherwise. A complete copy stays there after a change to Web.

Names are looked up in the copy alone, so music released after it was made is matched by name only once a newer copy is in place. Only a MusicBrainz id in a file's tags that it lacks, because the entry was merged or added since, is asked of the web service; while that is unavailable, those rows wait and all others are matched. The copy holds artists, releases, tracklists and genres. An album takes the genre with the most votes on MusicBrainz, the more widely used one of several with as many, unless its files' tags name one. The copy is under [CC BY-NC-SA 3.0](https://creativecommons.org/licenses/by-nc-sa/3.0/), as MusicBrainz's genres are: a commercial user of Kalinka should choose Web, or arrange terms with [MetaBrainz](https://metabrainz.org/supporters/account-type).

Recently Added contains Albums, Tracks and Artists sections, with name, genre
and entity-type filters. Tracks includes every track, including album members.
Albums and artists are dated by their newest track's first arrival. Adding a
track brings its album and artist forward; editing metadata or moving an
existing file preserves its arrival date.

The `recent` catalog declares `q`, `genre` and `type` filters and carries
`recent-albums`, `recent-tracks` and `recent-artists` sections with the matching
preview content types. Each section declares `q` and `genre`; selecting its
type on the parent returns the same filtered listing and total.

Files whose size or timestamp changes during copying are retried after they
settle, without requiring another filesystem event or a manual scan.

With **Enable file watching** on, native `smb://` sources subscribe to SMB2/3
change notifications. New or edited audio, renamed or removed files and
folders, and cover images update the library after files settle. Each source
uses one recursive directory subscription with the source's existing login;
read-only accounts and guest shares can be watched when the server allows it.
Notifications are batched, and reconnecting or losing notification details
triggers reconciliation of that source. Incremental cleanup only removes
tracks under the affected paths, leaving unrelated tracks and shares alone.

Chunk writes share one pending upload check, without resetting its timer or
logging every notification. If a source becomes unavailable during indexing,
file retries pause while availability checks back off from 30 seconds to a
maximum of 5 minutes. Recovery triggers a full scan of that source even when
the daily rescan is off, covering changes missed during the outage.

Tracks are never removed from the library while their source is offline, or
while it answers from another folder or filesystem than the one it was indexed
from, as a share does when the drive behind it did not mount on the server.
Nor when a source reports most of its music missing at once (at least 20
tracks and more than half of it), which is how a server can behave when that
drive drops out under it. The folder's status in the settings then says how
many missing tracks are kept; they stay until their files return, and later
deletions in that folder are weighed without them. If you did delete that
much, switch on **Rebuild library**. When a change notification finds files
gone, a few tracks across the rest of the source are checked too, so an
outage reported one folder at a time is caught as well.

Keep the daily rescan on as a fallback. It runs once a night, between 3 and 6
in the morning. Some servers do not support notifications, and a recursive
Samba watch may miss changes made directly on the NAS in subfolders (for
example by a download or sync job). With the daily rescan off, unreported
changes wait for a manual rescan or restart.
Shares mounted as local filesystem paths still use local filesystem watching.

With **Folder-first album grouping** enabled, a release can span numbered folders
such as `CD1`, `Disc 2 Remixes` and `Disc 3 - Live` under one album folder.
For descriptive names, the scanner checks the album and artist tags, release
IDs when present, and disc numbers before joining the discs. A folder number
fills a missing disc number, or replaces one an online match supplied, so the
tracks play in order. If you rename a disc
folder, a rescan updates inferred numbers and keeps positions supplied by tags.
A regular rescan regroups existing albums and keeps favourites. No library
rebuild is needed.

An album's cover comes from its own folder when an image there is named `cover`, `folder`, `front` or `album` (JPEG, PNG, GIF or WebP, in any case), preferred in that order. It may sit beside the audio, in an artwork folder under it, or in a disc folder. Otherwise the cover is the embedded front cover most of the album's tracks carry, ties going to the earliest track. Failing that it is the most common embedded picture with no type, then a sleeve scan chosen by how it looks.

A folder only counts when the album is the only one with tracks in it. Several albums sharing a directory, loose tracks beside an album, or a library root give their images to none of them. Local art replaces covers found online or generated, which only fill albums with none of their own.

A track whose embedded cover differs from its album's keeps its own: the queue, Now Playing and track lists show it, while album grids and headers keep the album's. Tracks sharing such a picture share one stored copy, and a track showing its album's cover stores nothing. A loose track with no album keeps the cover it embeds.

An artist's picture comes from an image named `artist` (JPEG, PNG or WebP, in any case) in the artist's folder, where Kodi and Jellyfin keep it, or beside one of the artist's albums. An album's parent folder counts as the artist's only when its name contains the artist's name as whole words. A picture added, replaced or removed is noticed at the next scan, and at once in a watched folder; while its share cannot be reached, the artist waits rather than take an online picture. Failing that, the picture comes from Wikidata, found by the artist's MusicBrainz id or by an exact name no other musician there shares, then from Deezer. A picture found by name gives way once the artist's MusicBrainz id finds its own, or finds that the namesake was someone else. When Deezer lists several artists under the name, it takes the one whose albums and top tracks share clearly more titles with the library. An artist no source has a picture of shows a mosaic of its album covers. An artist, album or track looked up while a source was unavailable is looked up again an hour later, then at doubling intervals up to a week, until the source answers.

Covers follow changes to the files at the next scan: an image added, replaced or removed, a retag, a track moving to another album. In a watched local folder or an SMB source reporting notifications they follow at once. A changed cover gets a new link, so clients that cache covers show the new one. Cover files nothing uses any more are deleted after a full scan, and a link kept under a regrouped album's old id shows the cover of the album it became. Embedded covers are chosen by picture type, front cover first; a back cover, booklet page or artist photo is never the front.

Ogg Vorbis tags and `METADATA_BLOCK_PICTURE` covers are read like FLAC's, with
the older `COVERART` comment as a fallback cover. A chained file, such as a
radio rip, is timed over all its links as the renderer plays them, each from
where its recording begins. An Ogg file holding Opus or FLAC instead is left
out with a warning in the log, because the renderer plays only Vorbis from an
Ogg container.

MP4 audio is indexed when its first audio track is AAC-LC or HE-AAC (v1 or
v2, any channel count), or FLAC or ALAC in mono or stereo at 16, 24 or 32
bits, in a progressive or a fragmented file. Its tags and first cover picture
are read; a FLAC track's sample rate, channels and precision come from its
STREAMINFO and an ALAC track's from its configuration, and a fragmented file
is timed over all its fragments. Opus, AC-3, other codecs and files with no
audio track are left out with a warning in the log. `.mp4` files are not
indexed, since most are video.

Playback reports the indexed audio codec separately from the source MIME
type. MP4 audio can display AAC, ALAC or FLAC while it is still served and
routed to the renderer as `audio/mp4`. This also carries the indexed codec
for other library formats, such as Vorbis in Ogg. Older library entries
without codec evidence keep the MIME-label fallback until they are reindexed.

A track says the format its file keeps it in wherever it is listed, before it
plays: the file's media type, and its indexed codec, sampling rate and bit
depth (`Track.mime_type`, `audio_codec`, `sample_rate`, `bits_per_sample`).
The bit depth is 1 for DSD and left out for a lossy codec, which keeps none.
A track cut from a cue sheet's image says the image's format. The format is
the file's own, so the module reports `fixed_track_format` and a queued or
collected track keeps it.

A track also says where its file is (`Track.file_path`: the indexed path, or the share URL for a track on an SMB share) and which library folder lists it (`Track.folder_id`), so a client can show the file and open its folder. A track cut from a cue sheet names the image file. `get` answers a folder id with the folder as its parent lists it.

A file left out for its format is not read again while it stays unchanged.
When a new version learns to read a format it used to refuse, its first scan
reads every such file once more.

A raw AAC file is indexed when it holds AAC-LC or HE-AAC in ADTS frames from
its start, or from the end of the ID3v2 tag it may begin with, which supplies
its tags and artwork. Anything else named `.aac`, such as an MP3, is left out
with a warning.

WAV indexing reads ID3 tags and artwork, duration, sample rate and PCM
precision, including the valid bit count in extensible headers. Integer
16/24/32-bit and IEEE float 32/64-bit mono/stereo WAVs are accepted. Unsupported
encodings are left out. Untagged WAVs use the existing filename, folder and
cue-sheet metadata fallback.

A track's audio embedding is made from up to three ten-second fragments. While the server's transcoder is running, it decodes them, straight from the file or the share, and reads little more than the fragments themselves. Without it the plugin decodes them itself with libsndfile, which cannot read MP4, raw AAC, Musepack or DSD: those tracks have only metadata/text embeddings until a transcoder is there. The plugin always reads a raw BIN image itself.

A sibling CUE sheet can describe individual tracks in a raw CD audio BIN or
a decodable disc image such as FLAC or WAV. Each track has its own album
entry and CLAP audio embedding. Playback starts at its `INDEX 01` and includes
the recorded pregap before the next audio track. Editing the sheet or rescanning
updates the tracklist.

For renderers that support exact frame ranges, My Library serves the original
stereo FLAC or WAV and supplies each track's start and exclusive end frame.
The renderer seeks before playing, so it can prepare the next track without
interrupting the current one. An audio-only BIN already contains PCM. My Library
adds a WAV header so the renderer can read it as a single seekable file.
Mixed-mode BINs and renderers without range support use a per-track WAV. Its
length enforces the end boundary even on a player that only accepts a start
offset. This fallback also gives audio analysis the same sample boundaries.

DSD indexing reads ID3 tags, embedded artwork, duration and stream information.
DSDIFF's native artist and title fields fill gaps in ID3 metadata. Untagged DSD
uses the existing filename and folder extraction, and normal clustering,
artwork and MusicBrainz processing continue unchanged.

AcoustID/Chromaprint skips DSD before file staging or fingerprint generation.
Audio embeddings of DSD need the transcoder.

Playback follows the renderer's DSD output setting: native DSD or DoP on a DAC
that takes it, or converted to PCM in the renderer. See the
[renderer settings](../kalinka-renderer/README.md#settings). Native DSD and DoP
preserve the source rate. DST-compressed DFF can have its metadata indexed but is not
playable by the renderer.

The live SMB tests use an isolated Samba container and generated audio to
check multi-disc grouping, change notifications and recovery after an outage.
Run them from the repository root.

```sh
KALINKA_SMB_TEST=1 .venv/bin/python -m pytest packages/kalinka-plugin-localfiles/tests/test_smb_*_live.py
```

They require rootless Podman and build the existing system-test Samba image
when it is not already cached.
