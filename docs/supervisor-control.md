# Supervisor control page and API

`kalinka-supervisor` serves a control page and a small HTTP API on port
**8001**. From there, a browser or the app can:

- see how the streamer is doing;
- restart Core;
- reboot the streamer or power it off;
- reinstall Kalinka;
- remove a plugin package, so a plugin that breaks Core can go without Core's help;
- on a Raspberry Pi, set the streamer up for its sound card, such as a DAC HAT;
- set the streamer's time zone;
- tell which supervisor and protocol version it is talking to.

The page and API run in the supervisor process, not in Core, so they keep
working when Core is hung, failed or still starting. They read Core's
configuration and identity files, but never need Core to be running.

The supervisor runs on every streamer built from an image, with or without
radios. Nearby BLE setup is one component inside it, started when an adapter
and a Wi-Fi interface are present; see [the supervisor](supervisor.md). A
streamer that runs only a renderer can have one too, installed with the
renderer; it then offers no server controls.

## The control page

Open `http://<streamer>:8001/` in a browser. The page is built into the supervisor
binary and loads nothing from the internet, so it works offline and when
Core's files are damaged. It follows the app's dark style.

- **Network.** A link to network setup, **Enable Wi-Fi** for a radio that
  was switched off, and, where NetworkManager runs the network and a wireless
  interface exists, the **Wi-Fi power saving** row: the choice in force and a
  button to switch it. See **Wi-Fi power saving** below.
- **Status.** Whether Core is running, starting, stopped or failed, with a
  link to Kalinka itself while it runs. Notices explain anything in the way:
  - a running upgrade or reinstall;
  - a pending shutdown;
  - a failed Core;
  - a last reinstall that failed, with its log;
  - a plugin removal under way, or a last one that failed, with its log.
- **Controls.** Restart server, Restart the streamer, Power off and Reinstall
  Kalinka. Each asks for confirmation first, then follows the result:
  - **Restart server:** until Core runs again.
  - **Restart the streamer:** until the streamer answers again; then it reloads.
  - **Power off:** until it stops answering.
  - **Reinstall:** shows the installer's output live, until it succeeds or
    fails.
- **Backup and recovery.** [Download or restore an encrypted backup](backup.md)
  on a streamer with the backup worker and a supported boot partition.
- **Sound card**, on a Raspberry Pi. The DAC the streamer found, what the boot
  configuration sets up, and the ALSA card that came up. A list of every card
  the streamer can be set up for, with the ones it detected first, and
  **Apply**, which restarts the streamer once when the boot configuration has
  to change. See [the sound card](#the-sound-card).
- **Time zone.** The streamer's zone and the browser's, a list of every zone
  the streamer offers, starting on its own, and **Apply**. See
  [the time zone](#the-time-zone).
- **Resources.** Memory and CPU for Kalinka as a whole, then per service:
  - **Services:** the server, the renderer and the supervisor, plus any other
    Kalinka unit while it runs, such as an upgrade or the Wi-Fi helper.
  - **Memory:** the proportional set size (PSS) of the processes in a unit's
    control group. Pages they share, such as those of the server's forked
    workers, count once. Where the kernel does not report PSS, resident memory
    stands in.
  - **CPU:** averaged over the last minute, as a share of the whole streamer.
- **This streamer.** Name, DietPi and Debian version, kernel, uptime, load,
  processors, temperature, nearby setup, memory and disk. Nearby setup names
  a radio whose last attempt to come on failed, such as "On · Bluetooth was
  switched off", until it next works.
- **Software and plugins.**
  - **Packages:** every installed `kalinka*` Debian package, read from dpkg's
    database.
  - **Plugins:** every installed `kalinka-plugin-*` Debian package other than the SDK, each with a **Remove** button, followed by any plugin in Core's Python environment that no package accounts for, read from its `dist-info` metadata the way Core's own inventory finds them, without importing anything. Remove asks for confirmation, then follows the removal with its output until it succeeds or fails, and Core starts again either way. There is no install here: installing is Core's job, from the app, and the supervisor only takes away what is already on the streamer.

**SSH access** is configured separately. The supervisor never creates accounts,
sets passwords or starts SSH. An upgrade leaves existing logins and SSH settings
in place. See [SSH access and password recovery](installation.md#ssh-access-and-password-recovery).

**Wi-Fi power saving** is the dashboard's only form. It is
posted to `/` with `action=set_wifi_powersave`, the streamer's identity and
`powersave` as `on` or `off`, from the dashboard's exact Origin, with no other
field. The supervisor package turns Wi-Fi power saving off for every network
the streamer joins, through a NetworkManager default: with it on, a Raspberry
Pi's radio can stay associated yet pass traffic slowly or not at all. The row
shows the choice in force. **Turn on** or **Turn off** writes the streamer's
own choice to `/etc/NetworkManager/conf.d/kalinka-wifi-powersave.conf`, which
shadows the package's default of the same name, has NetworkManager reread its
configuration so the next activation of any saved network follows it, and
switches every wireless interface over with `iw` at once. Success redirects
back to the page, which says whether the running connection followed or only
the next one will; a choice that could not be saved returns the page with an
explanation. The row is absent where DietPi runs the network or the streamer
has no wireless interface. See [Wi-Fi power saving](supervisor.md#wi-fi-power-saving)
for the default and what it rests on.

## Trust model

**The page and API have no authentication.** The streamer sits on a trusted local
network, as Core's own API already does: any LAN client can already restart
Core, upgrade it through `PUT /server/upgrade`, or change its settings. This
was a deliberate decision. What the supervisor does instead is narrow who can
reach it and what they can make it do:

- **A closed set of actions.** Unit names, targets and the installer URL are
  constants. The `set_soundcard` action accepts one sound card name from the supervisor's own
  catalog, which the streamer must offer: its overlay has to be on the boot
  partition. Nothing accepts a command or a path. The one package name
  accepted, by `remove_plugin`, must be an installed `kalinka-plugin-*`
  package other than the SDK, and the removal unit checks it again and
  refuses to take any other package along. `set_timezone` accepts one zone
  name, with no leading `/` and no `.`, that the streamer's tzdata has, and
  timedated checks it again.
- **Local peers only.** The peer address must be loopback, link-local,
  private (RFC 1918) or in 100.64.0.0/10, where VPN overlays such as Tailscale
  put LAN peers. A forwarded port does not expose the API to the internet.
  Anything else gets 403 `not_local`.
- **No help for hostile web pages.** A page in the user's browser is not
  covered by the trusted-LAN premise.
  - Requests to `/v1/actions/` require strict JSON. The supervisor's page
    and the web player on the same host can make these requests.
  - [Backup and recovery](#backup-and-recovery) POSTs require the exact
    origin of the supervisor's page, including its port.
  - The `Host` header must be an IP address, `localhost`, a single-label name,
    or end in `.local`, `.lan`, `.home.arpa` or `.internal`. Public DNS cannot
    answer for these, so a DNS-rebinding page cannot reach the API.
  - Every response forbids framing (`frame-ancestors 'none'`, `X-Frame-Options:
    DENY`), so another site cannot overlay the controls and steal a click. A
    content security policy keeps the page to its own files.
- **The right streamer.** An action must repeat the streamer's `server_id`, or
  its `renderer_id` on a streamer that runs only a renderer, so a stale address
  left by a DHCP change cannot act on a different Kalinka streamer. This is a guard,
  not a credential.
- **Bounded requests.** Action bodies are limited to 1 KiB. Encrypted backup
  uploads have a separate limit of 16 GiB and require space on the streamer.
  Requests have read, write and idle timeouts. Responses are never cached.
- **Boot partition access.** Supervisor reads the device tree, ALSA's card
  list, boot files and a few registers on the HAT's I2C bus. Changes to the
  boot configuration run in a helper unit outside its sandbox. Supervisor
  itself can create the backup recovery key at a fixed location on the
  mounted boot partition.
- **An audit line per action:** the path, the peer address and the outcome
  code. The body is never logged.

The Wi-Fi power-saving form requires the dashboard's exact origin, including
the port. A missing or null origin is refused because browsers can submit
ordinary HTML forms without a preflight.

## Discovering the supervisor

`GET /info` is unversioned, and its shape never changes:

```json
{"name": "kalinka-supervisor", "version": "0.2.0",
 "protocol": 1, "min_protocol": 1,
 "server_id": "ee4d496c-3f6c-4388-a02e-f6a2f17829cd",
 "renderer_id": "5c0ffee0-1d2e-4a3b-8c4d-5e6f7a8b9c0d",
 "actions": ["restart_core", "reboot", "poweroff", "reinstall", "set_soundcard", "remove_plugin", "set_timezone"],
 "poweroff_timer": true,
 "poweroff_schedule": true}
```

- `version` is the package version.
- `poweroff_timer` advertises support for Core's inactivity timer. Older
  supervisors omit it; apps hide the timer controls on those streamers.
- `server_id` is Core's identity from `/var/lib/kalinka/server_id`, or `null`
  before there is one. The server's package makes it as it installs; on a
  streamer flashed from an image, `kalinka-server-id.service` makes it on the
  first boot, before the supervisor starts.
- `renderer_id` is the renderer's identity from
  `/var/lib/kalinka-renderer/renderer_id`, or `null` where no renderer has
  created one. It is the `renderer_id` Core lists the renderer under.
- `actions` lists what this streamer can do. A streamer without Core offers no
  `restart_core` or `reinstall`, only a Raspberry Pi offers
  `set_soundcard`, and only a streamer with tzdata and an unmasked
  systemd-timedated offers `set_timezone`. An older supervisor lists no
  `set_timezone`.

**Negotiation** works like the renderer's Hello range. A client that speaks
protocols `a` to `b` uses `v = min(b, protocol)`. It is compatible when
`v >= max(a, min_protocol)`, and then calls the `/v{v}/` paths. Within a
protocol, new actions and fields only get added. A breaking change raises
`protocol`, and the older path prefix stays served for as long as
`min_protocol` allows.

A refused connection on port 8001 means the streamer has no supervisor, or one
older than this API. Ordinary Core installations have no supervisor.

## Endpoints

### Inactivity power-off

Core persists `base_config.server.box_power_off_enabled` (default `false`)
and `base_config.server.box_power_off_minutes` (whole minutes, 1–1440,
default 30). KalinkaAI shows the switch and duration beside **Power off
streamer** in Management, only for a matching supervisor advertising timer
support and a Core exposing these settings. Changes use the usual Apply flow.

Core measures continuous inactivity with a monotonic clock. Paused, stopped
and empty playback count as idle; playing or buffering resets the clock.
An error or failed playback read resets it too. Events include playback
owned by input plugins. Changing the timer settings or restarting Core starts
a full new interval. Demo mode never authorizes automatic shutdown.

Supervisor polls Core's `GET /server/power-off-timer` every five seconds on
Core's configured local interface and port. The uncached response is
`{"server_id":"<Core identity>","due":false}`. A fresh `due: true` for the
identity stored on this streamer requests the same guarded power-off operation as
the manual action. Upgrades, reinstall, plugin removal, setup and other busy
operations still block shutdown. Core is checked again after these guards,
so resuming playback during admission cancels the request. A later attempt
requires another fresh decision. An absent, older, unreachable or unrecognized
Core never triggers power-off. Core exposes only the decision; it never
invokes systemd.

### Control API

| Method | Path | Answer |
|---|---|---|
| GET, HEAD | `/` | The control page, with `/app.js`, `/style.css`, `/logo.svg` and `/icon.svg` |
| POST | `/` | Wi-Fi power-saving form where available, with a 303 redirect on success |
| GET, HEAD | `/info` | Discovery, above |
| GET, HEAD | `/v1/status` | The status object below |
| GET, HEAD | `/v1/dashboard` | The dashboard object below |
| GET, HEAD | `/v1/reinstall/log` | The last 64 KiB of the last reinstall's output, as text; empty if none has run |
| GET, HEAD | `/v1/plugin-removal/log` | The same for the last plugin removal |
| GET, HEAD | `/v1/soundcard` | The sound card object below |
| GET, HEAD | `/v1/timezones` | `{"timezones": ["Africa/Abidjan", …, "UTC"]}`, the zones to choose from for `set_timezone`, on a streamer that offers it |
| POST | `/v1/actions/restart_core` | 202 `{"action": "restart_core"}` once systemd has queued the restart |
| POST | `/v1/actions/reboot` | 202 `{"action": "reboot"}`, then the streamer reboots |
| POST | `/v1/actions/poweroff` | 202 `{"action": "poweroff"}`, then the streamer powers off |
| GET, HEAD | `/v1/power-off` | Current power state and sleep-timer countdown |
| POST | `/v1/actions/schedule_poweroff` | Set or replace a sleep timer; body: `{"server_id":"…","minutes":30}` |
| POST | `/v1/actions/cancel_poweroff` | Cancel the sleep timer; body: `{"server_id":"…"}` |
| POST | `/v1/actions/reinstall` | 202 `{"action": "reinstall"}` once the reinstall has been queued |
| POST | `/v1/actions/remove_plugin` | 202 `{"action": "remove_plugin", "package": "..."}` once the removal has been queued; the body also names the `package` |
| POST | `/v1/actions/set_soundcard` | 202 `{"action": "set_soundcard", "reboot": true}` once the card is set up; when `reboot` is true, the streamer then restarts |
| POST | `/v1/actions/set_timezone` | 202 `{"action": "set_timezone", "timezone": "Asia/Kolkata"}` once the streamer is on that zone; the body also names the `timezone` |
| OPTIONS | any API path | CORS preflight |

The three sleep-timer routes require `poweroff_schedule: true` in `/info`.
Scheduling accepts exactly 30, 60 or 90 minutes; **Now** uses the existing
`poweroff` action. Scheduling again replaces the previous deadline. Scheduling
and cancellation return the same JSON shape as `GET /v1/power-off`:

```json
{"server_id":"…","state":"scheduled","remaining_seconds":1800}
```

`state` is `on`, `scheduled`, `powering_off` or `restarting`;
`remaining_seconds` is null unless scheduled. It rounds up to whole seconds
and stays at zero while a due shutdown waits for an operation guard. All three
routes use the existing LAN/origin protections; mutations require the matching
server identity. Cancellation is idempotent, but returns `shutting_down` once
shutdown has been admitted. An unreachable supervisor cannot report power state.

Supervisor owns this explicit timer with a monotonic deadline. It continues
when the app closes or Core restarts, and clears on a supervisor restart or
change of server identity. While scheduled it takes precedence over Core's
inactivity timer, without changing the saved inactivity settings. Cancelling
resumes the normal inactivity policy. Expiry uses the same shutdown coordinator
as immediate power-off, including update, helper and network guards; refusals
and failed shutdowns are retried on the next five-second tick.

`GET /v1/status` returns:

```json
{"core": "active", "core_port": 8000, "upgrading": false,
 "setup": "running", "radio_problems": {"bluetooth": "radio_blocked"}, "pending": null,
 "reinstall": {"state": "failed", "finished_at": "2026-10-07T09:30:00Z"},
 "plugin_removal": {"state": "succeeded", "package": "kalinka-plugin-qobuz",
                    "finished_at": "2026-10-12T15:02:00Z"},
 "timezone": "Europe/London"}
```

| Field | Meaning |
|---|---|
| `core` | `kalinka.service`'s systemd ActiveState |
| `upgrading` | Whether an upgrade or reinstall is installing packages |
| `setup` | Nearby setup: `running`, `waiting` or `off` |
| `radio_problems` | Each radio, `bluetooth` or `wifi`, whose last attempt to come on failed, with `radio_blocked`, `radio_hard_blocked`, `no_adapter` or `unavailable`, until it next works; empty while nearby setup is off. See [the supervisor](supervisor.md#network-setup-over-the-temporary-hotspot) |
| `pending` | `reboot` or `poweroff` once accepted, otherwise `null` |
| `reinstall.state` | `running`, `succeeded`, `failed`, or `idle` if none has run |
| `reinstall.finished_at` | When the last reinstall ended, or `null` |
| `plugin_removal.state` | The same for the last plugin removal |
| `plugin_removal.package` | The package the last removal was asked for, or `null` |
| `plugin_removal.finished_at` | When the last removal ended, or `null` |
| `timezone` | The zone `/etc/localtime` names, read from the system each time: `UTC` without it, `null` when it names no zone |

`GET /v1/dashboard` returns `host`, `services`, `kalinka` (the totals),
`packages`, `plugins` and `python`. A figure the streamer cannot provide is
`null`; for example, CPU stays `null` until two samples a few seconds apart
exist. Memory is in bytes and CPU in percent of the whole streamer.

An action's body names the streamer. On a streamer with Core it is
`{"server_id": "<id from /info>"}`, and may add the `renderer_id` too. On a
streamer that runs only a renderer it is `{"renderer_id": "<id from /info>"}`.
While `/info` reports neither, it is `{}`. `remove_plugin` adds `"package"`
and `set_timezone` adds `"timezone"`, and no other action accepts either:

```sh
curl -H 'Content-Type: application/json' \
  -d '{"server_id": "ee4d496c-3f6c-4388-a02e-f6a2f17829cd"}' \
  http://192.168.1.50:8001/v1/actions/restart_core
```

**`restart_core`** resets a failed `kalinka.service`, then restarts it. The
reset recovers a Core that systemd gave up on after too many failed starts.
It is a plain restart. Unlike Core's `PUT /server/restart`, it does not ask
plugins for packages to install; installs that are already queued still run
in `bootstrap.sh`. The app keeps using Core's endpoint to apply settings, and
uses this one when Core does not answer.

**`reboot` and `poweroff`** reply first and act second. The supervisor checks
that systemd answers and knows the target. It then writes the 202 with
`Connection: close` and flushes it before it starts the shutdown, so the
reply reaches the client before the network goes down. These two actions are
terminal: until the streamer goes down, every later action is answered
`shutting_down`. If systemd refuses after the reply, which is unlikely, the
audit line says `failed` and `pending` returns to `null`.

**`reinstall`** starts `kalinka-reinstall.service` and returns once it is
queued. That oneshot unit ships with the supervisor package, not with Core,
so it works when Core's own files are what is broken:

1. It fetches the published installer from `https://kalinkaplayer.com/install.sh`.
2. It runs it with `KALINKA_REINSTALL=1`, which turns the installer from an
   upgrade into a repair:
   - Every Kalinka package, the renderer included, is installed again at the
     release's version: `apt-get --reinstall`, which restores their files and
     reruns their maintainer scripts.
   - The server is stopped and its Python environment removed. The server's
     postinst starts it again, and `bootstrap.sh` rebuilds the environment
     from the shipped wheels. If the install fails, the installer still
     starts the server on its way out, so the streamer is never left with it
     stopped.
   - Settings, the library and the music are kept.
   - Optional extras that were installed into the environment come back the
     next time the server is restarted from the app.
   - The supervisor itself is upgraded only when a newer one exists, as on
     any upgrade.
3. Its output goes to `/var/log/kalinka-supervisor/reinstall.log`. When it
   ends, the unit writes its result to
   `/var/lib/kalinka-supervisor/reinstall-result`. systemd forgets a oneshot's
   result once it unloads the unit; this file is what `reinstall.state`
   reports.

The reinstall runs as long as it needs; apt and source builds on a Pi have no
safe bound. While it runs, `upgrading` is true and every other action waits.

**`remove_plugin`** writes the package name to `/var/lib/kalinka-supervisor/plugin-removal-request`, a file only root reads, and starts `kalinka-plugin-removal.service`, which ships with the supervisor package. The unit's script checks the name again, that dpkg lists the package as installed, and that apt's simulation would remove nothing else, since removing a package the server depends on would take the server with it. It then stops Core, runs `apt-get remove`, and starts Core again with `--no-block`, failure or not, so the streamer is never left silent. The plugin's own prerm uninstalls it from Core's environment; its settings in Core's configuration stay. Output goes to `/var/log/kalinka-supervisor/plugin-removal.log` and the result to `/var/lib/kalinka-supervisor/plugin-removal-result`, which `plugin_removal` reports. While the unit runs, `upgrading` is true and every other action waits. The unit does not wait for a Wi-Fi join, as a restart of Core does not. A streamer without Core offers no `remove_plugin`.

## Backup and recovery

The dashboard offers this on the LAN only. The endpoints under `/v1/backup/`
use the dashboard's exact Origin and `X-Kalinka-Server` from `/info` on
each POST. They take no key, password or path. The responses are uncached.

| Method | Suffix | Purpose |
| --- | --- | --- |
| GET | `size` | Estimate the uncompressed files and artwork sizes, cached for one minute |
| POST | `create` | Request a single-use download with `X-Kalinka-Backup-Mode` set to `full` (default) or `settings` |
| GET | `progress?token=…` | Read the percentage of input processed and the final outcome |
| POST | `previous` | Prepare the encrypted copy saved before a restore |
| GET | `download?token=…` | Stream a newly created backup or the safety copy once |
| POST | `verify` | Upload raw `application/octet-stream` with a content length and receive the verified name, time, version and a token |
| POST | `restore` | Apply that upload with its `X-Kalinka-Backup` token |
| POST | `cancel` | Discard that upload with its `X-Kalinka-Backup` token |

Start a new backup download within one minute. Supervisor pauses Core
during the transfer and sends the archive to the browser through a bounded
pipe while a second worker verifies it. No complete download is staged
on the streamer. A stalled browser or failed verification interrupts the
transfer and releases Core.

A new verified upload invalidates the previous confirmation. Unconfirmed
uploads and links to the safety copy expire after ten minutes.
Anyone on the trusted LAN can still initiate them, including a restore of
an older valid archive. Never expose Supervisor to untrusted networks.

Supervisor creates a random 256-bit recovery key on the first download,
at `/boot/firmware/kalinka-recovery.key` or `/boot/efi/kalinka-recovery.key`.
It sends the key over a pipe to the Core worker running as `kalusr`.
The worker derives an archive key with HKDF-SHA256 and a fresh salt.
Format 2 uses zlib level 1 on 1 MiB chunks when it reduces their size.
Already compressed pictures skip this step. AES-256-GCM protects the
manifest, artwork paths and ordered chunks. The reader authenticates
each record before bounded decompression and accepts format 1 archives
without changing existing artwork.

The worker and Core share an exclusive lock. The worker stages only
the selected files, checks SQLite and JSON, and encrypts settings with the
destination's own `config.key`. A journal rolls back interrupted file
replacement before Core opens its data. A successful pre-restore snapshot
replaces `/var/lib/kalinka-supervisor/before-restore.kalinka` and
expires after 24 hours, including across Supervisor restarts. If damaged
settings, saved state or databases prevent the snapshot, Supervisor returns
`409 backup_no_copy` and keeps the original confirmation until it expires.
Only after a separate warning and confirmation can the dashboard retry
with the same token and `X-Kalinka-Without-Copy: yes`. This cannot bypass
space checks, database locks or a failed archive verification.

## The sound card

A Raspberry Pi plays through a DAC HAT once its firmware loads the HAT's
device-tree overlay, named by a `dtoverlay=` line in
`/boot/firmware/config.txt`. The firmware also loads it from the HAT's ID
chip: from the chip itself on Raspberry Pi's own DACs, or from the
firmware's table of boards, which lists most HiFiBerry boards. Any other HAT
needs that line, which the supervisor writes for the card chosen in the app
or on the page.

`GET /v1/soundcard` returns what the streamer knows:

```json
{"supported": true, "name": "HiFiBerry Digi2 Pro",
 "hat": {"vendor": "HiFiBerry", "product": "Digi2 Pro", "product_id": "0x0000",
         "product_ver": "0x0000", "uuid": "5af941bb-4dcf-4eac-82a8-e36e84fcabef"},
 "configured": "hifiberry-digi-pro", "configured_by": "hat",
 "active": {"id": "sndrpihifiberry", "name": "snd_rpi_hifiberry_digi",
            "pcm": "hw:CARD=sndrpihifiberry,DEV=0"},
 "usb": [], "suggested": [],
 "options": [{"name": "hifiberry-digi-pro", "label": "HiFiBerry Digi+ Pro or Digi2 Pro",
              "vendor": "HiFiBerry", "kind": "digital"}]}
```

| Field | Meaning |
|---|---|
| `supported` | `false` off a Raspberry Pi, or without `/boot/firmware/config.txt`; every other field is then empty |
| `name` | The DAC as a person would call it: from the HAT's ID chip when that HAT is the sound card, else the configured card's label, else ALSA's card name; `null` when none is known. Another board's chip, such as a PoE or M.2 HAT's, never names it |
| `hat` | What the HAT's ID chip says, from `/proc/device-tree/hat`; `null` without one |
| `configured` | The catalogued card the boot configuration sets up, else the one the firmware sets up from the HAT's ID chip; `null` for neither |
| `configured_by` | `boot_config` or `hat`, what sets `configured` up; `null` when nothing is configured |
| `active` | The ALSA card that came up for it: `id`, `name` and `pcm`, the name the renderer opens it by. For HDMI, `pcm` is the `default:` device of the port a screen or receiver is plugged into, else of the first port: the `hw:` device takes only IEC958 data, and a port with nothing plugged in does not open |
| `usb` | The USB audio cards plugged in, in the same shape. They play with nothing set up, so no choice here concerns them; the output's own settings pick one |
| `suggested` | The cards the hardware points to, most likely first |
| `options` | Every card this streamer can be set up for: `name`, `label`, `vendor` and `kind` (`dac`, `digital`, `amp`, `onboard` or `none`) |

**Detection** reads, in order:

1. **ALSA's card list.** The first card that is not the Pi's own output, USB
   or virtual is the HAT's. For the Pi's own outputs, `active` is the output
   chosen.
2. **The boot configuration.** The first catalogued overlay in `config.txt`.
   On DietPi, `CONFIG_SOUNDCARD` in `/boot/dietpi.txt` tells the Pi's two own
   outputs apart. Elsewhere the card the helper last applied does, which it
   records in `/var/lib/kalinka-supervisor/soundcard`, while `config.txt`
   keeps `dtparam=audio=on` as the helper left it. That record gives way
   to a HAT fitted since: one the firmware sets up from its ID chip (step 3),
   or any HAT card in ALSA's list that plays.
3. **The HAT's ID chip.** The firmware sets a board up from its chip when
   its table, `overlays/hat_map.dtb`, lists the board's UUID, or its vendor
   and product, and the overlay the table names is on the card. That card is
   then `configured` by `hat`, and nothing is suggested. Raspberry Pi's and
   IQaudIO's chips name their overlay themselves, so nothing is suggested
   either. For a HiFiBerry board the table does not list, as on older
   firmware, the supervisor maps the product to its overlay, as HiFiBerry's
   own tools do.
4. **The I2C bus**, only while no card came up and no chip settled it. The
   supervisor reads a few registers on `/dev/i2c-1`, as HiFiBerry's own
   detection does. A chip that answers names the DAC chip, not the board, so
   the suggestion lists every catalogued board built on it. The images
   switch the bus on; elsewhere it may be off, and the full list remains.

**`set_soundcard`** takes `{"server_id": "…", "soundcard": "<name>"}`, with
a name from `options`. The supervisor runs
`/usr/lib/kalinka-supervisor/soundcard.sh apply <name> [<hat-card>]` as the
transient `kalinka-soundcard-apply.service`, outside its sandbox, and waits
for it, for at most 90 seconds. `<hat-card>` is the card the firmware sets up
from the HAT's ID chip, when there is one:

- **On DietPi**, the cards DietPi knows go through its own
  `dietpi-set_hardware soundcard`, which also writes `CONFIG_SOUNDCARD`.
- **Elsewhere, and for cards DietPi does not know** such as `i2s-dac`, the
  helper edits `config.txt` itself: it removes every audio overlay it could
  have written, switches the Pi's own audio off, and adds the card's
  `dtoverlay=` line where every board reads it.
- **The card the firmware sets up from the HAT's ID chip** is left to the
  chip: the helper removes any audio overlay and `force_eeprom_read=0` that
  would load a second card, and touches nothing else. Any other card on such
  a streamer adds `force_eeprom_read=0`, so the chip's own overlay does not load
  on top. Without such a chip, that line is added for the boards HiFiBerry's
  tools treat so, and removed for any other card.
- `none` removes the HAT's overlay. It is never handed to DietPi, whose
  handling of it removes ALSA.

The reply says whether the boot configuration changed. When it did, the
streamer restarts after the reply, exactly as for `reboot`: `pending` is `reboot`
meanwhile. The firmware loads the overlay at that boot, and the card appears
in `active` and in the renderer's list of output devices.

At boot on a Pi running DietPi, `kalinka-soundcard.service` runs the same helper for the
card `CONFIG_SOUNDCARD` names on the card, before the renderer starts, and
restarts once if that changed the boot configuration. While it runs, every
action is refused as `busy`. While it still waits for the network, only
`set_soundcard` is, since the two would contend for the helper.

When `force_eeprom_read=0` hides the HAT's ID chip, the helper remembers
which card the chip set up. Choosing that card again hands it back to the
chip rather than writing an overlay that would load a second copy.

## The time zone

The images run on UTC unless `AUTO_SETUP_TIMEZONE` in the card's
`dietpi.txt` names a zone before the first start, and few people edit the
card. The clock itself is set over the network by NTP; the zone decides which
time the streamer shows, such as on the now-playing display, and when the
server's quiet hours fall.

**`set_timezone`** takes `{"server_id": "…", "timezone": "<zone>"}`. The
name must have the shape of a tzdata name, with no leading `/` and no `.`,
or the request is `invalid_request`. It must then be a compiled zone under
`/usr/share/zoneinfo`, as timedated itself checks, or a name tzdata links to
one, or it is `unknown_timezone`. Browsers and phones still report some
links, such as `Asia/Calcutta`, whose files Debian 13 ships only in
`tzdata-legacy`; the supervisor reads the links from `tzdata.zi` and sets
the zone they name. The reply names the zone it set.

The supervisor hands the zone to systemd-timedated's `SetTimezone` over
D-Bus. timedated, a system service outside the supervisor's sandbox, writes
`/etc/localtime`, so the supervisor itself writes nothing. The supervisor
then restarts `kalinka-kiosk.service` if it runs, because the display's
clock reads the zone only when it starts; playback carries on. While
automatic upgrades are on, the server reads the zone again at its hourly
check, so its quiet hours move to the new zone within the hour, without a
restart. The change leaves the network alone, so a Wi-Fi join does not hold
it up; a package install does.

`timezone` in `/v1/status` is read from `/etc/localtime` on each request, as
timedated reads it, so a zone set with `dietpi-config` shows there too.
`GET /v1/timezones` lists UTC and every zone in tzdata's `zone.tab` that the
streamer has, sorted: one per country and region, the list people choose from.

## Refusals

Every error has Core's shape, `{"detail": {"code": "...", "message": "..."}}`:

| Status | Code | When |
|---|---|---|
| 400 | `invalid_request` | The body is not a JSON object with only the streamer's identity and, for `set_soundcard`, a `soundcard` name, for `remove_plugin`, a `package`, or, for `set_timezone`, a `timezone` name, or is over 1 KiB |
| 400 | `unknown_timezone` | A time zone the streamer's tzdata has neither as a zone nor as a link to one |
| 403 | `not_local` | The peer is not on a local network |
| 403 | `host_not_allowed` | The `Host` name could be a DNS-rebinding page's |
| 403 | `origin_not_allowed` | A page this streamer did not serve |
| 404 | `not_found` | An unknown path, or an action this streamer does not offer |
| 405 | `method_not_allowed` | The wrong method; `Allow` names the right one |
| 409 | `wrong_server` | `server_id` or `renderer_id` is missing, or does not name this streamer |
| 409 | `busy` | Another action or a sound card helper is still running, or, for `set_soundcard`, the boot hook is still waiting to apply its card |
| 409 | `shutting_down` | A reboot or power-off has been accepted |
| 409 | `upgrade_in_progress` | `kalinka-reinstall.service`, `kalinka-plugin-removal.service`, `kalinka-upgrade.service` or `kalinka-renderer-upgrade.service` is running, stopping or queued |
| 400 | `invalid_package` | `remove_plugin` named something other than a `kalinka-plugin-*` package, or named the SDK |
| 409 | `not_installed` | `remove_plugin` named a package dpkg does not list as installed |
| 409 | `network_change_in_progress` | Reboot, power-off or reinstall while nearby setup is joining a network or rolling one back |
| 415 | `unsupported_media_type` | An action without `Content-Type: application/json` |
| 422 | `unknown_soundcard` | A sound card this streamer does not offer |
| 429 | `too_soon` | A `restart_core` within 15 s of one that succeeded; `Retry-After` says when |
| 500 | `log_unreadable` | The reinstall or removal log exists but could not be read |
| 500 | `soundcard_failed` | The sound card helper failed; the supervisor's journal has its output |
| 503 | `unavailable` | systemd or timedated did not answer, or refused |

The upgrade refusal protects package installs. The upgrade and reinstall
units run apt or pip with no timeout, and cutting them off can leave a broken
installation. A wedged one needs SSH or a power cycle. Core itself starting
does **not** block a reboot or a reinstall, because a `bootstrap.sh` stuck
installing packages is one of the main reasons to use either.

Reboot, power-off, reinstall and a sound card change wait for a Wi-Fi join
or rollback to finish. A restart of Core and a time zone change do not, as
they leave the network alone.

## Where it listens

The page and API listen where Core does, on their own port, and follow Core's
configuration file. The file is reread when it changes, checked every two
seconds:

- **Interface.** `base_config.server.interface` set to `all` (the default)
  binds `0.0.0.0:8001`. A named interface binds that interface's IPv4 address.
  Until the interface has one, the API waits rather than failing.
- **Port.** If Core is configured to use the API's own port, the API
  releases it and waits until Core moves. The API must never stop Core from
  starting. `--listen-port` in the unit changes the API's port.
- **A broken file.** If Core's configuration is missing or unreadable, the
  API follows Core's defaults.

`systemctl status kalinka-supervisor` shows the current binding and the state
of nearby setup.

## Turning it off

Set `KALINKA_CONTROL_API=0` in `/etc/default/kalinka-supervisor` or in
`/boot/dietpi.txt`, then restart the supervisor. That turns off the page as
well. Nearby setup has its own switch, `KALINKA_BLE_SETUP=0`, and the
supervisor exits cleanly when both are off. A firewall must allow TCP 8001
from the LAN for the page to be reachable.

## Using it from the app

The Kalinka app shows the streamer under **Management** on the **Streamer** tab of **Settings**:
- **Streamer dashboard** opens this page in the browser. That covers the
  dashboard and reinstalling, so the app has no copy of either.
- **Restart streamer** and **Power off streamer** run through the app's own
  confirmation dialogs.
- **Time zone** shows the streamer's zone and opens a picker of the zones it
  offers. The setup wizard's **Network** step proposes the phone's own zone,
  or the browser's in the browser player, and sets it once confirmed. On a
  streamer without a supervisor that offers `set_timezone`, the row is shown
  disabled with the reason.

**Sound card** is a row in an output's own settings, opened with its gear in
the output switcher. On a Raspberry Pi, the row shows the DAC's name and opens
a picker with the detected cards first. After the restart a change needs, the
app points the streamer's own renderer at the new card. The row is there for
the server's own Pi as well as for a streamer that runs only a renderer and has a
supervisor.

When Core stops answering, the app's "unavailable" card offers **Restart server** through the supervisor.

None of this appears for a demo server, for a server reached over HTTPS, or
for a streamer whose supervisor does not match the server. Another client
should follow the same steps:

1. **Find the streamer.** Probe `http://<core-host>:8001/info`. Use the
   streamer only if:
   - it answers as `kalinka-supervisor`;
   - its protocol range overlaps the client's;
   - its `server_id` is Core's own, which Core reports at
     `GET /renderer/sessions`.

   The app records that id under the server's address on every connect.
   While Core is down, it can then still tell its own streamer from another
   one that has taken over the address.

   **A renderer's streamer.** For a renderer whose `local` is true, the
   streamer is Core's own. For any other, `GET /renderer/list` gives its
   `address`, the IPv4 address it connected from. Probe
   `http://<address>:8001/info`, and use the streamer only if its
   `renderer_id` is the renderer's own.
2. **Act.** Send the action with that `server_id`, or the `renderer_id` on a
   streamer without Core.
3. **Wait for the result:**
   - **`restart_core`:** first check `/v1/status`, and leave a Core that is
     `activating` to finish starting: on a Pi that takes up to a minute.
     After the restart, poll `/v1/status` until `core` is `active`, then
     reconnect to Core.
   - **`reboot`:** wait for `/info` to answer again.
   - **`reinstall`:** poll `/v1/status` until `reinstall.state` leaves
     `running`, showing `/v1/reinstall/log` meanwhile.
   - **`remove_plugin`:** the same with `plugin_removal.state` and
     `/v1/plugin-removal/log`, then wait for `core` to be `active` again.
   - **`poweroff`:** there is nothing to wait for.
   - **`set_soundcard`:** the reply arrives once the card is set up. When
     its `reboot` is true, wait as for `reboot`, then poll `/v1/soundcard`
     until `active` is set. Point the streamer's renderer at `active.pcm` by
     setting its `output.device` through Core's
     `PUT /renderer/{id}/config`.
   - **`set_timezone`:** the reply arrives once the streamer is on the zone it
     names, which `/v1/status` then reports.
4. **Handle refusals.** Treat 409 and 429 as "not now": show the reason and
   keep the button. A 503 means systemd refused, so offer the action again.
   A 422 means the streamer cannot take that sound card; read
   `/v1/soundcard` again. An `unknown_timezone` means the streamer's tzdata
   lacks that zone;
   offer the list from `/v1/timezones`.

The web player runs on Core's port. A request from it to port 8001 is
cross-origin, and the API allows exactly that origin.

## Extending it

New privileged operations, such as restoring a known-good release, go
through the same `Controller` in `internal/control`. It admits one operation
at a time, refuses during installs, and coordinates with nearby setup. Adding
one to `actions` keeps protocol 1, as `remove_plugin` did. An operation that
takes a parameter follows that one's pattern: a narrow shape checked in the
controller, handed to a unit of its own through a root-only file, and checked
again by the unit's script. A system service's own D-Bus method, which
checks its input again itself, serves as well: `set_timezone` uses
timedated's. An operation that has to run inside the supervisor rather than in
a unit of its own would need the unit's `ProtectSystem=strict` relaxed, which
belongs in that change's threat model.

## Testing

- **Unit tests.** `make supervisor-test` covers:
  - the policy and the HTTP layer;
  - the page and its security headers;
  - rejection of the former SSH setup form even from an old dashboard tab;
  - the Wi-Fi power-saving form against a fake switch, and the switch itself
    against a staged streamer and a fake NetworkManager bus: the choice saved,
    read back, applied with `iw`, and reported as saved only when it is not;
  - plugin removal: the package rules, the request file, the unit and its script against simulated apt, dpkg and systemctl;
  - the host and origin rules;
  - the systemd calls against a fake bus;
  - the reinstall record and unit;
  - the sound card: the catalog against the overlays the images ship,
    detection against staged streamers and a fake I2C bus, and the packaged
    helper setting up every catalogued card so that detection reads it back;
  - the time zone: the names accepted, links resolved through `tzdata.zi`,
    the zone list and the current zone against a staged tzdata, and the
    timedated call and the display's restart against fake buses;
  - the dashboard against a staged streamer;
  - the binding, and the composed process serving and stopping.

  The installer's reinstall mode is covered in
  `packages/kalinka-server/tests/test_maintainer_scripts.py`. The sound card
  helper's boot and apply modes, with DietPi's tool stubbed, are covered by
  `packages/kalinka-supervisor/tests/test_soundcard.sh`, which
  `make supervisor-test` runs too.
- **Host check.** `KALINKA_TEST_HOST_SYSTEMD=1 go test ./internal/control`
  reads unit state from the host's real systemd, and never acts on it.
- **Laptop run.** `run-test.sh` serves the page with simulated actions. Any
  unprivileged run simulates them too, because only root may drive systemd.
  `run-live.sh` turns the page and API off, since as root they would act on the
  laptop.
- **VM.** The PC image's VM boot test:
  1. loads the page and reads `/info`;
  2. sets the guest's time zone through `POST /v1/actions/set_timezone` and
     reads it back from `/v1/status`;
  3. powers the guest off through `POST /v1/actions/poweroff`.

  This proves the supervisor can read Core's identity, drive systemd and
  have timedated write `/etc/localtime` on a real image. The inspection step
  then finds both audit lines in the guest's journal, and the zone in
  `/etc/localtime` on its disk.
