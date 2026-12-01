# Bluetooth audio input

Receives Classic Bluetooth A2DP audio on the Core host with BlueZ and BlueALSA
(4.3.1 or newer). Kalinka displays **Bluetooth** as the input and plays through
the selected local or remote renderer. Only the renderer opens the DAC. The
receiver's PCM is forwarded without FLAC encoding, file spooling or a local/
remote compression switch.

BlueALSA is used as a Bluetooth receiver and codec decoder. The plugin calls
its D-Bus `PCM1.Open` method once and reads PCM directly from the returned file
descriptor; samples do not travel in D-Bus messages. This capture path uses
neither ALSA PCM devices nor `arecord`, PipeWire, or a local playback loopback.
Replacing BlueALSA with raw BlueZ transport access would also require owning
A2DP codec negotiation, packet handling, decoding and reconnect behaviour.

Requires SDK 3.21 and a Core/renderer release supporting live PCM v1. Upgrade
remote renderers too; an older renderer reports an upgrade requirement.

## Setup

Install `kalinka-plugin-bluetooth` on Debian (Python 3.11+); build it with `./scripts/build_deb.sh` from this package directory. Fedora has no BlueALSA package, so the input is Debian-only.

The package depends on `bluez-alsa-utils` and runs its `bluealsa.service` as the receiver, for **A2DP sink** only with SBC as the baseline codec. The receiver starts with `kalinka.service` and is bound to it, so it never accepts audio while Kalinka cannot admit or refuse a phone. The package turns off BlueALSA's own start at boot and `bluealsa-aplay.service`, which would play phones straight to the sound card; Kalinka's renderer owns playback. Desktop PipeWire/WirePlumber Bluetooth audio management must also be disabled for this adapter.

If BlueZ or BlueALSA is unavailable, the plugin keeps the error in receiver status and logs it once while it persists. Reconnection backs off from two seconds to at most 30 seconds; starting the backend allows automatic recovery. The receiver runs whenever Kalinka does, even with the input disabled, so remove the package from hosts that do not receive Bluetooth audio.

Enable Bluetooth in Configuration. Open **Connect** in the mobile source strip,
or **Bluetooth** under Connect in the wide sidebar. Choose **Pair**, then select
the displayed name in your phone's Bluetooth settings. Complete any prompt on
the phone; there is no second Kalinka approval or comparison code. The receiver
uses Just Works (NoInputNoOutput) only within the explicit two-minute window,
which closes after the first successful new bond. This does not verify the
sender's identity with a comparison code. Closing the panel leaves the window
running; **Stop pairing** ends it without disconnecting established audio.
These changes apply without restarting Core, including the first enable.

Paired devices appear directly below **Bluetooth · Pair**. Pairing for audio
also grants audio access; there is no separate permission switch. Saved audio
phones reconnect normally. A phone bonded only for setup can gain audio access
by reconnecting its audio profile inside a new Pair window.

**Disconnect** ends the audio connection and keeps the saved pairing.
**Forget** removes the Bluetooth bond, including shared setup pairing, and
its audio grant. Its confirmation explains that Wi-Fi configuration stays
saved and re-pairing is required; the phone may need to forget its old bond too.
Forget respects the shared provisioning lease. Failed removals deny audio
but are not automatically replayed against a later pairing. Internally, the
receiver still restores recorded pre-grant trust when provisional access fails
and disconnects unauthorized A2DP profiles rather than playing into silence.

Only persistent configuration belongs in plugin settings. Leave **Bluetooth
name** empty to follow the streamer name. A custom name overrides it. A rename
waits while provisioning owns the shared adapter lease.

**Device type** defaults to **Loudspeakers**, including on upgrades. Some TVs
use this type to decide which Bluetooth audio devices to show. Choose
**Headphones** if you prefer that identification. The enabled receiver applies
the setting to its selected adapter after a change or restart. To pair a TV,
open **Pair**, refresh the TV's Bluetooth speaker list, and choose the displayed
name. Changing the type keeps existing pairings and audio sessions.

Pairing and the supervisor's BLE setup share an adapter lease under
`/run/lock/kalinka-bluetooth`. Pairing reports busy while BLE setup owns it.
Neither disabling the audio plugin nor closing its pairing window powers off
the adapter. Upgrade the supervisor alongside this plugin to enable that
coordination. The plugin runs as `kalusr`; the package installs its narrow
D-Bus policy and runtime-directory ownership.

The first active authorized sender owns playback. Play/pause/next/previous use
AVRCP where the phone supports it; metadata has a device-name fallback. A queue
takeover pauses the sender and blocks automatic reclaim until a new sender
play transition or reconnect. Output changes keep capture running and start
fresh audio on the new renderer. Absolute volume is routed to Kalinka's output
volume authority, with BlueALSA software gain disabled.

Metadata from a stopped or failed phone player is ignored: Now Playing shows
**Bluetooth audio** and the phone's name until that player becomes active again.
A paused player keeps its track information. If the sender reports paused/stopped
or its transport is inactive and no PCM arrives for a second, the output pauses
instead of buffering indefinitely. The two-second backend poll bounds idle
detection; incoming PCM wakes it immediately and resumes at the live edge
without sending Play back to the phone. Brief gaps do not restart the output,
and renderer errors or stalls while the sender is still playing remain visible.
The poll runs only while a phone is connected, pairing is open or a cleanup or
rename is being retried. Otherwise the plugin follows BlueZ and BlueALSA
signals, and looks again once a minute in case one was missed.

## Bluetooth artwork

The plugin downloads artwork supplied by the sender over AVRCP 1.6 Cover Art
(OBEX BIP) and serves it at `/content/bluetooth/art-*`. It requests the native
JPEG/PNG image, with the linked JPEG thumbnail as a fallback. Artwork updates
Now Playing without restarting the audio stream. A new track clears the old
cover immediately; late downloads cannot overwrite the new track. Paused
players keep their cover, while stopped players and disconnects clear it.

On the Core host, install **BlueZ and bluez-obexd 5.79 or newer**, plus `dbus-daemon`; the plugin package depends on all three. BlueZ marks the player's `ObexPort` and `Track.ImgHandle` properties as experimental, so the package starts `bluetoothd` with `--experimental` through a `bluetooth.service` drop-in and restarts it once if the running daemon lacks the flag. Reconnect the phone after that restart. Both the phone and its media app must support sending cover art; text metadata alone does not imply support.

Kalinka starts its own private D-Bus session and `obexd` as the Core user when
a connected, authorized sender advertises a cover-art port. No desktop login
or user-session service is needed. The OBEX connection remains open across
tracks because image handles belong to that connection. Downloads run outside
the audio/control loop, are limited to 4 MiB each, and retain at most four
images in memory. Temporary files and child processes are cleaned up on
disconnect, disable or shutdown. Failed transfers retry with a delay and log
the cause; audio and text metadata keep working when artwork is unavailable.

API references: [BlueZ MediaPlayer](https://github.com/bluez/bluez/blob/5.79/doc/org.bluez.MediaPlayer.rst),
[OBEX Image](https://github.com/bluez/bluez/blob/5.79/doc/org.bluez.obex.Image.rst),
and [OBEX Client](https://github.com/bluez/bluez/blob/5.79/doc/org.bluez.obex.Client.rst).

## Development and limits

Install with `pip install -e packages/kalinka-plugin-sdk -e
packages/kalinka-plugin-bluetooth`. Use `KALINKA_PREFIX` for a writable local
state/runtime root; system D-Bus still needs the packaged permissions or a
development policy for your own user. Tests use fake BlueZ/BlueALSA state and
real pipes, without changing the host's Bluetooth configuration.

The backend accepts the actual signed little-endian 16/24/32-bit mono/stereo
PCM format. It supports the BlueALSA `Sampling`/`Rate` and packed/array volume
API differences. Optional codecs depend on the installed BlueALSA build;
HFP/HSP and LE Audio are outside this input. Ethernet is recommended when
Wi-Fi cannot maintain the live budget. Phone-to-speaker latency and optional
codec interoperability still require measurements on the intended hardware.
