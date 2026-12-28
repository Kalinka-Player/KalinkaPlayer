# Release test protocol

What has to hold before a release goes out. `run.py` checks everything in the automated part and writes the results to `REPORT.md`. The manual part at the end needs a person, hardware or both.

**Sign off when** the report shows no regressions, every ➖ in it has been checked some other way or accepted, and every manual item that applies to this release is done. A check that also fails on the version users have is not a regression. It still needs a decision: fix it now, or file it.

## The four boxes

| Box | What it is | What it answers |
|---|---|---|
| **baseline** | The published image, used for a while | What already failed before this release |
| **upgraded** | The same box after its owner took the update | Whether existing users keep everything |
| **fresh** | A new image built from the candidate | Whether new users get a working streamer |
| **restored** | The fresh box after restoring the old box's backup | Whether moving to a new card works |

When the upgrade is run a second time with the installer the website serves today, the report has that box as **upgraded-published-installer**.

On a Raspberry Pi there is no **baseline**: it has one card, and the checks change it.

The old box is not empty. Its owner has 35 tracks in eight formats, on the streamer and on a network share with a password. They have changed settings in every section, set up the renderer and an equaliser curve, marked favourites, made two collections and left a queue half played. `owner.py` and `library.py` hold the details.

## Automated checks

### Upgrade

The update is taken the way a user takes it: the streamer finds the release in GitHub's feed and offers it, the app's request starts it, and the streamer downloads and runs the installer from kalinkaplayer.com.

| Item | What has to hold | Checked on |
|---|---|---|
| U1 | The streamer offers the update, with every component that changed | upgraded |
| U2 | A version nobody offered is refused | upgraded |
| U3 | Taking the offer installs it, and the server comes back on the new version | upgraded |
| U4 | Every package on the box is the candidate's, and the server runs what is installed | upgraded |
| U5 | Nothing more is offered afterwards | upgraded |

### New image

| Item | What has to hold | Checked on |
|---|---|---|
| I1 | The new image holds the candidate's packages | fresh |
| I2 | Everything the image should start is enabled, and all of it started | fresh |
| I3 | Nothing of the build or of the test is in the image | fresh |
| I4 | A new image starts with the default settings and offers no update | fresh |

### Data

Every table is read from a copy before and after, once the new version has finished its own scan and analysis. A new row or column is fine. A missing or changed one is not. An index may be replaced by another, so only D3 looks at those.

| Item | What has to hold | Checked on |
|---|---|---|
| D1 | Every database passes SQLite's integrity and foreign key checks | every box |
| D2 | No table or column that held data is gone | upgraded |
| D3 | An upgraded database has everything a new one has | fresh |
| D4 | The same tracks, albums and artists, under the same ids | upgraded, restored |
| D5 | No track is orphaned: each has its album, its artist and its file | every box |
| D6 | The favourites are the same | upgraded, restored |
| D7 | The collections hold the same tracks in the same order | upgraded, restored |
| D8 | The queue, the place in it and its modes are the same | upgraded, restored |
| D9 | Smart Search's analysis is kept, not made again | upgraded, restored |
| D10 | Smart Search's index covers exactly the library, DSD included | every box, since 5.28.0 |

### Settings

| Item | What has to hold | Checked on |
|---|---|---|
| S1 | Every setting that was changed is as it was left, passwords included | upgraded, restored |
| S2 | The network share's saved password still opens it | upgraded, restored |
| S3 | The streamer keeps its identity and its name | upgraded, restored (the name only) |
| S4 | The renderer's settings are as they were left | upgraded, restored |
| S5 | The DSD settings the renderer had became the server's | upgraded, restored, since 5.28.0 |
| S6 | The equaliser still has its curve, and it is on | upgraded, restored |
| S7 | An AcoustID key entered before accounts existed is still there | upgraded, restored |
| S8 | A setting saved now is used, and is still there after the server restarts | every box |
| S9 | AcoustID offers to connect an account, and can with the build's own application key | every box, since 5.28.0 |

### Everyday use

Each made track is a tone of its own pitch, and the virtual machine's sound card writes to a file. "Plays" therefore means the right tone was heard, not that the player said so.

| Item | What has to hold | Checked on |
|---|---|---|
| F1 | My Library opens on its shelves, and each lists what is in the library | every box |
| F2 | An album lists its tracks in order, across discs and from a cue sheet | every box |
| F3 | Folders lead down to the files, on the streamer and on the network share | every box |
| F4 | Filters narrow a listing by genre, decade and text, alone and together | every box |
| F5 | The letter index points at where each letter starts | every box, since 5.28.0 |
| F6 | Search finds artists, albums and tracks by name, in any script and despite accents | every box |
| F7 | Smart Search answers a description with the music it describes | every box |
| F8 | Smart Search suggests something to search for | every box |
| F9 | A favourite can be marked, listed and unmarked | every box |
| F10 | A collection can be made, filled, reordered, renamed and deleted | every box |
| F11 | Covers are served, from the files and drawn for what has none | every box |
| F12 | A file added to a folder appears by itself, and goes when it is deleted | every box |
| F13 | Every format plays, and what is heard is that track | every box |
| F14 | Music on the network share plays | every box |
| F15 | Pause silences it and resume carries on; stop ends it | every box |
| F16 | Seeking moves playback, in a whole file and within a cue sheet's track | every box |
| F17 | Next, previous and the end of a track lead to the right one | every box |
| F18 | Tracks can be put into, moved within and taken out of the queue | every box |
| F19 | Repeat starts the queue again, and shuffle plays all of it once | every box |
| F20 | Keep playing carries the queue on with music from the library | every box |
| F21 | The volume control changes how loud it is | every box |
| F22 | Playback moves to another renderer and back, from where it was | every box |
| F23 | A renderer setting takes effect, and the equaliser is heard | every box |
| F24 | DSD and what the output cannot play are converted by the server | every box, since 5.28.0 |
| F25 | The web player is served | every box |
| F26 | The Supervisor's page is served and knows the server | every box |
| F27 | The bundled plugins are listed and none that is switched on has failed | every box |
| F28 | The release notes of the installed version are shown | every box, since 5.28.0 |
| F29 | Logs can be exported, and hold no password or key | every box |

### Looking things up

My Library's enrichment is switched on for these and off again after them. The copy of MusicBrainz Kalinka downloads here is the test's own: small, laid out as the published one, and it knows exactly the test's music.

| Item | What has to hold | Checked on |
|---|---|---|
| E1 | Kalinka downloads its copy of MusicBrainz by itself, once, and says it uses it | every box, since 5.28.0 |
| E2 | Every artist, album and track is matched from the copy while musicbrainz.org is down | every box, since 5.28.0 |
| E3 | An album whose files name no genre gets one, and can be found by it | every box, since 5.28.0 |
| E4 | What files do say stays, and so do ids, favourites and collections | every box, since 5.28.0 |
| E5 | Smart Search reads the tracks' details once they are filled in | every box, since 5.28.0 |

### Health

These run last, so they also cover everything above.

| Item | What has to hold | Checked on |
|---|---|---|
| H1 | After a restart of the whole box, the queue is where it was and plays | every box |
| H2 | No service has failed, before or after the restart | every box |
| H3 | No service logged an error while all this was done | every box |
| H4 | No password or key is in any log | every box |
| H5 | The databases are still sound after all of it | every box |

## Left out for now

- **The online sources themselves.** The test's stand-in answers for musicbrainz.org that it is down, and Wikidata, Deezer and the Cover Art Archive are switched off. AcoustID is not asked, as MusicBrainz's copy knows every track.
- **Details found before an upgrade.** Enrichment is off until the box runs 5.28.0, because the versions before it can only ask musicbrainz.org.
- **The real copy of MusicBrainz**, 1.9 GB to download: M13.

## Manual checks

Copy this table into the release's notes to yourself and fill in the last column. Skip an item only when nothing in the release touches it, and say so.

| Item | What to do | What has to hold | Result |
|---|---|---|---|
| M1 | Write the Pi 4 and the Pi 5 image to a card and start each | The setup page appears, Wi-Fi or Ethernet connects, and the streamer is in the app | |
| M2 | On a Pi, play FLAC 44.1, 96 and 192 kHz to a USB DAC and to an I2S card | The DAC shows each rate, with no click at the start or between tracks | |
| M3 | Play DSD to a DAC that takes it, as native DSD and as DoP | The DAC shows DSD, not PCM | |
| M4 | Update a Pi with your own library from the app, tapping the banner | The app shows progress and reconnects, and nothing asks for a rescan. Note how long it took | |
| M5 | Connect a phone over Bluetooth and play | It plays, takes over from the queue and gives way to it | |
| M6 | Switch to a UPnP renderer, a MusicCast device and a browser player, whichever you have | Playback follows, and the volume control moves the right device | |
| M7 | Connect an AcoustID account and disconnect it. Needs a build with the application key | The link page opens, the account shows as connected, and an untagged file is identified | |
| M8 | In the app on a phone: browse, filter, use the letter index, search, Smart Search, edit the equaliser | Everything responds, and nothing is cut off or untranslated | |
| M9 | Plug in a USB drive with music, play from it, unplug it while it plays | It is offered, plays, and leaves an explanation instead of a hang | |
| M10 | Start the display image with a screen attached | The now-playing screen appears and follows playback | |
| M11 | Pull the power during an update, then start the streamer again | It starts, and the update can be taken again | |
| M12 | Sign in to a plugin from the catalog that needs it, update the streamer, use the plugin | It is still installed and still signed in | |
| M13 | On a box with your own music and 7 GB free, leave MusicBrainz on Automatic after the update | The settings page shows the download and then the copy's date, and albums get their details within the hour | |
