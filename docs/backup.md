# Back up and restore Kalinka

Open [Supervisor](http://kalinka.local:8001/) on your home network. If you renamed the streamer, use its name or IP address on port 8001. Look for **Backup & restore**.

This feature needs updated versions of both Supervisor and Kalinka Server. It works on Raspberry Pi installations with a mounted FAT firmware partition and on Kalinka PC images with their EFI boot partition. You can update an existing Kalinka image before making your first backup. A renderer on its own has no server data to back up.

## Choose a backup

| Option | What it saves and replaces |
| --- | --- |
| **Full recovery** (default) | Server settings and saved passwords, playlists and collections, local favourites, queue, Local Files database, renderer preferences such as audio conversion for each output, the streamer's own audio output settings, DSP profiles, and saved artwork |
| **Settings only** | Server settings and saved passwords. All other data on the destination stays in place, including the library, playlists and artwork. |

Choose **Full recovery** before replacing or erasing a drive. Kalinka can read most covers from music files. Retrieving missing covers and artist photos again through services such as MusicBrainz requires internet access and can take a long time. Full recovery saves both embedded and online artwork already in the cache, including Local Files images, catalog covers and drive thumbnails. A settings-only backup on a new drive requires rebuilding the library and artwork.

Supervisor shows an estimate before compression and warns when artwork alone takes up at least 512 MiB. Images are already compressed, so allow room for roughly the displayed total on the computer or phone receiving the file.

## Make a backup

1. Select **Create backup**. Choose **Full recovery** or **Settings only**, then select **Download encrypted backup**.
2. Playback stops during the transfer. You can hide progress, but keep the page open. Check that your browser finishes saving the dated `.kalinka` file. If the download is interrupted, discard the incomplete file and try again.
3. After your first backup, follow **Save your recovery key**. You can reopen these instructions from **How to save your recovery key** on the dashboard.
4. Power off the streamer. Connect its boot drive to a computer and open the small FAT boot partition. On a Pi it usually appears as `BOOT`. On a Kalinka PC image look for `KALINKA-BT`. Some computers hide EFI partitions. If prompted to format the drive, cancel.
5. Copy `kalinka-recovery.key` from the top level of that partition. Leave the original in place. Keep your copy somewhere private, separate from the backups.

**Save the key before erasing the drive.** The same key works for subsequent backups. Anyone with the key and an archive can read its saved passwords. Losing every copy of the matching key makes the archive unrecoverable.

## Undo a settings change

1. In **Backup & restore**, select **Restore**, then **Choose backup** and open the `.kalinka` file. Supervisor uses the key already on the streamer. You can do this even if damaged settings keep the server from starting.
2. Check the backup type, streamer name, date and server version. The type stored in the file determines what gets replaced. Select **Cancel** to leave everything as it is, or **Restore backup** within ten minutes to replace the current data. Playback stops during the restore.
3. If damaged settings or a damaged library prevent a safety copy, Supervisor pauses and asks again. Choose **Cancel** to keep the current files. Choose **Restore without a safety copy** only if you accept losing the current data.
4. To undo a restore, open **Restore** and select **Download copy from before restore**. Restore that file the same way. The streamer keeps one encrypted safety copy for 24 hours or until a newer copy replaces it. A settings-only restore saves just the old settings. If you continued without a safety copy, any available copy is from an earlier restore.

## Move to a new drive or streamer

1. Verify that you have both the archive and the recovery key before writing the new image. Use the same Kalinka version or a newer one.
2. After flashing, copy the original `kalinka-recovery.key` to the top level of the new boot partition before first boot. Keep the name and contents unchanged. If the new drive already has a key, save it separately first so its own backups remain usable.
3. Start the streamer, join the network and restore the archive through Supervisor as above. If a key is missing or incorrect, power off and put the correct key on the drive. Never upload the key to a web page.
4. Reconnect music storage, install any missing plugins and sign in to external services as needed. Check network shares and hardware-specific settings when moving between machines.

The renderer on the new streamer gets its audio output settings back when it first connects after a full restore. These include the output device if available, buffering, room correction, ReplayGain and its name, which shows after the next restart. Renderers on other devices keep their own settings. Audio conversion settings are kept by the server, so they come back for every output. In a backup from a version whose renderers converted DSD themselves, the DSD to PCM rate, filter and level become audio conversion settings. Restoring on a streamer that was not reinstalled leaves its renderer's settings as they are.

**Connect the original DAC before restoring.** Kalinka checks the sound card model before selecting the saved hardware output. If the card is different, disconnected or identified only by a number, or the backup predates this check, the current output stays selected.

Kalinka restores Native DSD, DoP, Direct output and the pause and reopen settings for format changes only after confirming the matching card is selected. If you use the system default output, Kalinka cannot tell which card it will use. Check these options under **Renderer settings** after restoring.

Choose volume control and the session start volume ceiling again for the amplifier or speakers now connected. Kalinka never restores these two settings.

## Storage and limits

The streamer compresses and encrypts the backup as it sends it. It does not write a second complete archive to the SD card or USB drive. The downloaded file stays on your computer or phone until you remove it. Keep some free space on the streamer for normal database and system operations.

Restore needs more space than download. Allow for the encrypted upload, the expanded files, an encrypted safety copy of the current data and 256 MiB of system headroom. Supervisor checks space before switching any live files. An unconfirmed upload expires after ten minutes. The maximum archive size and maximum expanded data size are each 16 GiB.

Full recovery replaces all included data sets. A missing data set is cleared on the destination. Earlier archives made without artwork leave existing artwork intact. Smart Search suggestions tested against the previous library are discarded, and tested again once the restored library has been analysed. A custom Local Files database or artwork location requires a separate migration for full recovery.

Music files, downloaded models, plugin packages, separate plugin session files, Wi-Fi, SSH, operating system settings, device identity and both encryption keys stay out of the archive. The destination uses its own local settings key to protect restored credentials.

## Security boundaries

The archive is encrypted before download. The recovery key stays on the boot drive and cannot be retrieved or set through Supervisor. The boot partition is readable with physical access. Store and dispose of the drive accordingly.

Use Supervisor only on a trusted home network. There is no account or password check. Anyone who can use Supervisor can interrupt playback, download an encrypted copy and ask the streamer to restore a valid backup made with its key. The confirmation helps prevent mistakes. It cannot establish who requested a restore. Archive encryption does not secure other HTTP traffic or protect a compromised streamer.
