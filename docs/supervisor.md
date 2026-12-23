# Kalinka Supervisor

`kalinka-supervisor` replaces the experimental Python provisioning service.
It provides nearby streamer setup and a LAN [control page and API](supervisor-control.md)
on port 8001. They show how the streamer is doing, and restart Core, reboot or
power off the streamer, [update the operating system](supervisor-control.md#system-updates),
reinstall Kalinka, remove a plugin package, set a
Raspberry Pi up for its sound card, or set the streamer's time zone. It runs independently
of Core, its Python interpreter, its virtual environment and its plugins.
Core still owns its HTTP API, mDNS, its identity and the existing OOBE. Nearby
setup keeps the BLE protocol unchanged and adds an HTTP transport; see
[the BLE contract and test flow](ble-provisioning.md).

## Build and install

The source is in `packages/kalinka-supervisor`. Go 1.25 or newer is required
at build time. Runtime needs a Linux kernel, system D-Bus and the chosen
network backend; Bluetooth additionally uses BlueZ. Hotspots use hostapd on
DietPi and dnsmasq-base for DHCP/DNS on both backends; neither Go nor Python is needed on the target.

```sh
make supervisor-test
make supervisor-build
packages/kalinka-supervisor/build/kalinka-supervisor --version
GOARCH=arm64 packages/kalinka-supervisor/build.sh /tmp/kalinka-supervisor-arm64
make supervisor-deb
```

`GO=/path/to/go` selects a toolchain. `VERSION=0.1.0` sets the binary/package
version. The Debian package is written under the module's `build/` directory.
It depends on BlueZ and networking tools, with `network-manager | ifupdown` as
alternatives. An existing DietPi ifupdown installation satisfies that dependency;
installing the supervisor does not require migrating DietPi to NetworkManager.
Generic ifupdown hosts are not supported: outside DietPi, install
`network-manager` explicitly even if ifupdown satisfies apt's alternative.
Without the selected backend's executable, nearby setup stays off and the
journal says what to install; the rest of the supervisor keeps running, and
setup starts by itself once the backend appears.
The DietPi backend also requires DietPi's own `dietpi-network apply --no-restart`
API. The package enables and starts the service. It also carries the sound
card helper and `kalinka-soundcard.service`, which applies `CONFIG_SOUNDCARD`
from `dietpi.txt` at boot; the package enables that unit where DietPi's
`dietpi-set_hardware` exists. It also carries a NetworkManager default that
turns [Wi-Fi power saving](#wi-fi-power-saving) off. The Pi images keep the serial console off the
Bluetooth UART and switch the HAT's I2C bus on for sound card detection.

All image targets install an architecture-specific Debian package containing the same static Go service. `--backend auto`
selects DietPi when `/boot/dietpi/dietpi-network` exists, otherwise NetworkManager.
Use `--backend dietpi` or `--backend nm` to select explicitly. The service runs
on every streamer, radios or not. Nearby setup is a component inside it. It starts
while a wireless interface and its backend exist. Bluetooth is retried separately,
so a missing adapter or BlueZ failure does not prevent hotspot or HTTP setup.
`--adapter` defaults to `hci0`. A component failure is retried after 10 seconds;
hotspot startup failures are retried after 30 seconds.
`KALINKA_BLE_SETUP=0` disables Bluetooth setup, `KALINKA_WIFI_AP_SETUP=0`
disables the hotspot, and `KALINKA_CONTROL_API=0` disables the LAN API. All
three are read from the environment or `/boot/dietpi.txt`. With all off, the
service exits. `--no-ble` and `--no-ap` provide equivalent radio switches.

## Network setup over the temporary hotspot

The app always includes a **Network** step, even for an already selected or
configured streamer. It shows the current Ethernet or Wi-Fi connection and lets
the user keep it or choose Wi-Fi. **Set up a streamer** offers Bluetooth and the
temporary Wi-Fi hotspot. The same Flutter Network panel runs in the native app
and web UI.

After the existing offline grace period (30 seconds on a new streamer, five
minutes on a previously networked streamer), the supervisor opens `Kalinka-Setup-XXXX` when
no usable home-network address exists. Setup opened from the home network skips
the grace period. The supervisor checks for an address again after the scan it
makes before opening the hotspot, since a network can come back meanwhile. A
working Ethernet connection suppresses the hotspot. The AP's own address is
excluded from this decision. The hotspot uses WPA2 with the public setup
password `kalinka-setup`; proximity authorizes setup, and this shared password
is not proof of ownership.

Radio soft blocks are preserved by default. Losing Ethernet, waiting for DHCP,
opening setup, scanning and joining do not authorize clearing a block. A refused
NetworkManager scan reports failure instead of a successful empty network list.
If Wi-Fi was disabled, connect over Ethernet and use **Wi-Fi disabled or no
networks found? → Enable Wi-Fi** in the supervisor page on port 8001, then open
Network setup. This explicit action is available while the streamer is online.
NetworkManager's Wi-Fi switch is global and persistent: enabling it allows all
Wi-Fi adapters and saved networks to reconnect. Bluetooth is left alone.

Automatic radio recovery is a separate policy, selected by `--radio-recovery`
or `KALINKA_RADIO_RECOVERY` in `/etc/default/kalinka-supervisor`. The command-line
option takes precedence. Restart the supervisor after changing the environment:

| Value | Behaviour |
|---|---|
| `off` (package default) | Preserve OS radio blocks; enable Wi-Fi explicitly when needed. |
| `first-run` (new appliance images) | Recover radios only during offline setup before the streamer has ever had a usable network. |
| `always` | Opt in to recovering radios during every offline setup window, including previously configured streamers. |

Recovery requires an open setup window and no usable network address. Automatic
setup still waits 30 seconds on a new streamer and five minutes on a previously
networked one. An Ethernet address permanently
ends first-run recovery, just as a Wi-Fi address does; the existing `networked`
marker keeps that decision across restarts. Package upgrades do not opt
existing installations into recovery. Test and `--always-advertise` modes never
recover radios automatically.

Recovery runs outside the supervisor heartbeat, with up to three attempts per
radio, ten seconds apart and bounded to ten seconds per attempt. Successful
steps are not repeated within the same offline setup window. It allows another
ten seconds for a saved network to reconnect before starting the hotspot;
returning connectivity cancels recovery. Wi-Fi recovery follows the hotspot
switch (`--no-ap`/`KALINKA_WIFI_AP_SETUP=0`), and Bluetooth follows its own setup
switch. Bluetooth unblocking is limited to `--adapter`; DietPi Wi-Fi unblocking
is limited to the selected interface's physical radio. DietPi restarts that
interface's networking service after clearing a block, since DHCP may have
failed while it was disabled. Hardware blocks are reported and left intact.

A radio that fails says why. Each failed recovery attempt logs `Radio recovery
failed` with `wifi:` or `bluetooth:` and the reason, and every `Bluetooth setup
unavailable; retrying` line carries BlueZ's or the bus's reason. A streamer
without the `--adapter` Bluetooth adapter in `/sys/class/bluetooth`, as a PC or
a VM usually is, logs that line once, not every ten seconds. It still looks
every ten seconds, so a USB adapter plugged in later comes up, and one
unplugged again is logged again. Clients get one fixed code per radio in
`radio_problems`, in `GET /v1/setup` and in the control API's `/v1/status`, and
the control page shows it beside nearby setup:

| Code | Meaning |
|---|---|
| `radio_blocked` | The radio is switched off in software and stayed off: by rfkill, or for Wi-Fi by NetworkManager refusing to switch it on |
| `radio_hard_blocked` | A hardware switch blocks the radio |
| `no_adapter` | Bluetooth only: the streamer has no adapter by the `--adapter` name (`hci0` by default) |
| `unavailable` | Anything else, such as an adapter BlueZ cannot drive; the log has the detail |

A radio is listed from its last failed attempt, by recovery, **Enable Wi-Fi**
or a Bluetooth setup session, until it next works: until recovery or Enable
Wi-Fi succeeds for Wi-Fi, and until recovery clears its block or nearby setup
advertises for Bluetooth. Clearing a block leaves an `unavailable` Bluetooth
listed, since only advertising shows BlueZ works; `no_adapter` goes as soon as
BlueZ opens the adapter, even while nearby setup is waiting. A cancelled or
`busy` attempt changes nothing, and neither does bluetoothd restarting; an
attempt that runs out of time is `unavailable`.

Join the hotspot in the phone/computer's Wi-Fi settings. DHCP and local DNS
trigger the operating system's captive Wi-Fi activation page, which opens
`http://192.168.4.1/activate` and then the standard Kalinka web app at
`/?setup=network`. Devices that do not open it automatically can use
`http://192.168.4.1` directly. The supervisor serves `/usr/share/kalinka-web`
itself, independently of Core, on the AP address's port 80. The activation page
is that package's `activate.html`, in the app's colours; a streamer
without `kalinka-web`, or with one that predates the page, gets a plain page
built into the supervisor instead. Install the updated
`kalinka-web` package with the supervisor for this flow. Flutter's bundled
CanvasKit and fonts need no internet connection. HTTPS sites are not intercepted.
On hosts with a firewall, the AP interface must permit DHCP (UDP 67), DNS
(UDP/TCP 53) and activation (TCP 80). The AP listener exposes setup and web assets, not the supervisor's power or
package-management actions.

A single radio changes from AP to client mode during joining. HTTP acknowledges the credentials, and the hotspot stays up five more seconds before it closes, so the page can say where the player will be: the chosen network, and `http://<host name>.local` on Core's port. A phone's captive-portal window closes with the hotspot, so the page says this before **Connect** as well. The user reconnects to the chosen home network; the native app can return to discovery. Once it can no longer reach the streamer, a page left open in a browser tab looks for the player at that name, and at the numbered names avahi gives a streamer whose name another device already has, `-2` to `-5`. It opens the one where Core's `GET /server/name` reports this streamer's `server_id`, so never another device. This takes a browser that resolves `.local` names: Safari, desktop browsers, and Android 12 or later. A failed join rolls back the existing configuration and restores the hotspot for retry. A fixed address whose gateway does not answer counts as failed, since the phone that chose it could not reach the streamer to correct it. A browser is sent to the fixed address rather than the name. Successful joining leaves it closed. Startup recovery removes a stale AP profile/address before recovering interrupted joins. Saved Wi-Fi profiles and DietPi files are preserved by AP activation.

The Network step also renames the streamer, before the hotspot closes or at any time on the home network. Its two names are separate:

- The **host name** is the box's name on the network, `<host name>.local`: one DNS label of letters, digits and hyphens, at most 63 characters. `{"v":1,"op":"set_host_name","name":"livingroom"}` gives it to systemd-hostnamed, which keeps it in `/etc/hostname` and sets the kernel's; then the supervisor rewrites Debian's `127.0.1.1` line in `/etc/hosts`, as the image's card settings do, and tells a running avahi, which otherwise reads the name only when it starts. The renderer on the box reads it only when it starts too, for its default name "Kalinka Renderer on <host name>", so a running renderer is restarted, which stops anything it plays. Once hostnamed has the name, a failure in any of the last three is logged and the rename stands. A streamer without hostnamed, or with it masked, reports the name as not editable.
- The **service name** is the name the app shows, which receivers without a name of their own inherit: Core's `base_config.server.service_name`. `{"v":1,"op":"set_server_name","name":"Living Room"}` saves it through Core's own `PUT /server/config` on Core's local address, after Core's `GET /server/name` has answered with the identity stored on this streamer, so Core re-announces the streamer and tells its receivers as a save from Settings does. `GET /server/name` answers `{"server_id":"<Core identity>","name":"…"}`, uncached; the supervisor asks it on every `GET /v1/setup`, for at most a second. Any page may read it across origins (`Access-Control-Allow-Origin: *`), as the setup page looking for the streamer must; it holds only what the streamer announces over mDNS. An absent, older or unrecognized Core leaves `server_name` out of the status and refuses the rename.

A rename answers 200 `{"status":"renamed"}` once it is done, 400 `invalid_request` for a name refused, by the supervisor or by Core, and 503 `unavailable` for a streamer that cannot take one. It runs to the end once begun, whether or not the client waits for it, and needs no setup window: it works with nearby setup off. The old `.local` name stops answering at once, so a browser page opened at it moves itself to the new one, found as after leaving the hotspot. If another device on the network already uses the name, avahi gives this streamer a numbered name, such as `livingroom-2.local`, once it joins. The app suggests host names that start with `kalinka-`, since a TV or speaker named for the same room often has the bare name.

The network list is scanned before starting the AP and cached while it is active,
because single-radio drivers cannot reliably scan all channels while serving an
AP. A Pi's radio leaves out channels 12 and 13 until it has a Wi-Fi country, so a
streamer that has none yet scans again under the country most nearby access points
announce in their beacons (802.11d), and serves that list. The setup's own
country still wins: when a scan asks for a country the list was not scanned
under, and nobody is on the hotspot, the supervisor closes the hotspot, scans
under that country and opens the hotspot again. A phone on the hotspot keeps the
cached list. The hotspot itself stays on 2.4 GHz channel 1, which every country
allows. The UI identifies cached results and always permits manual SSID entry.
Bluetooth/HTTP share the same validation, operation ownership, WPA2 support,
progress, rollback and cancellation. AP daemons remain in the supervisor's cgroup.

`GET /v1/setup` returns `available`, `network` (connected, kind, address, interface, and `ssid` when the active Wi-Fi name can be read), `setup` (active, state, reason, stage, address, port, scan_state, networks, `fixed_address`, true where a join may carry a fixed address, and `target_ssid` while joining), `hotspot`, `hotspot_name`, `networks_cached`, `server_id` where available, `wifi_country`, `radio_problems`, above, and the streamer's names: `host_name` with `host_name_editable` where the kernel's name can be read, and `server_name` where Core answers. `wifi_country` is the country the Wi-Fi radio is set to. At start it is the global one `iw reg get` reports, empty for the world domain `00` or when iw cannot say. After that it is each country the radio accepts when setup scans or joins under one, which the networking backend reports as it sets it, so a status read never runs iw. A country the radio refuses leaves it as it was. On DietPi a failed join's rollback restarts wpa_supplicant, which goes back to the `country=` in the restored `wpa_supplicant.conf`, so that is reported. With `--keep-country` the NetworkManager backend sets none, so it stays the host's own. The app opens Wi-Fi setup under it unless the user has chosen a country for that streamer.

On a configured radio, `wifi_enabled` reports the selected adapter’s kernel
radio state. A missing or ambiguous switch gives no reading. On the control
listener, `wifi_can_disable` indicates whether the dashboard connection uses
the address of an active physical Ethernet interface with a default route
and the setup hotspot is off.

`POST /v1/setup` accepts the existing unframed v1 JSON commands, `join` with [`ipv4`](ble-provisioning.md#protocol-v1) where `fixed_address` is true, an extra `{"v":1,"op":"open"}` to explicitly open a setup window on an online streamer, and the two renames above. `{"v":1,"op":"enable_wifi"}` explicitly enables Wi-Fi, including before opening setup. It completes within ten seconds and returns 202 on success, 409 with `busy` for an overlapping setup operation, or 409 with `radio_hard_blocked` for a hardware switch; other enable failures return 503. The dashboard can send `{"v":1,"op":"disable_wifi"}` from its own origin, and the player can send it with `"server_id"` naming the server. Supervisor checks the local socket address again and returns 409 with `ethernet_required` if the connection is unsuitable. An active setup hotspot or network change returns 409 with `busy`. NetworkManager switches off Wi-Fi globally. DietPi soft-blocks the selected radio. Both preserve saved networks.

The existing BLE protocol is unchanged. Clients supply a random, stable
`X-Kalinka-Setup-Client` of 16–64 ASCII letters/digits/hyphens. JSON bodies are limited to 512 bytes. The LAN endpoint
is on port 8001, with the existing local-peer/host/origin checks; the app on
Core's port is allowed. Scan and join responses acknowledge receipt, not connection success.

Physical acceptance still requires a supported Wi-Fi adapter and phone: cold
offline boot, wired boot, captive activation on Android/iOS/Windows, correct and
incorrect passwords, hotspot reconnection, and a reboot during joining. Recorder
and browser tests do not establish radio/driver or OS captive-window behavior.

## Wi-Fi power saving

NetworkManager leaves Wi-Fi power saving to the driver unless told otherwise,
and brcmfmac, the Pi's driver, turns it on. A dozing radio can slow a network
share to a crawl, or stay associated while passing no traffic at all, which
only a power cycle clears. The package therefore ships
`/usr/lib/NetworkManager/conf.d/kalinka-wifi-powersave.conf`, a `[connection]`
default of `wifi.powersave=2` (off). A default governs every profile that
leaves the property at its own default, which every profile Kalinka has ever
written does, so streamers already in service pick it up: the package's
post-install hook has NetworkManager reread its configuration and switches
the running connection with `iw`, and every later activation follows the
default by itself. The setup hotspot sets the property outright and is
unaffected either way.

The control page's **Wi-Fi power saving** row shows the choice in force and
switches it. A choice is written to a file of the same name in
`/etc/NetworkManager/conf.d`, which shadows the package's; the supervisor's
unit opens that directory for writing. Removing the file returns the streamer
to the default. DietPi's ifupdown networking is left alone, and the row is
absent there.

## Current boundaries

| Package | Responsibility |
|---|---|
| `internal/protocol` | Existing v1 validation, framing, status encoding and redacted credentials |
| `internal/machine` | Setup ownership, cancellation, progress, offline policy and handoff |
| `internal/wifi` | Native NetworkManager D-Bus and DietPi supplicant/ifupdown transactions |
| `internal/gatt` | BlueZ exports, pairing policy and advertisement lifecycle |
| `internal/system` | Private directories, process lock, systemd readiness and watchdog |
| `internal/provision` | Nearby setup as one restartable component: its radio gate, recovery, Bluetooth loop and hotspot lifecycle |
| `internal/control` | The control page and API: action policy, systemd operations, reinstall record, HTTP layer, embedded page and listener binding |
| `internal/dashboard` | What runs on the streamer and what it costs, from /proc, cgroups, dpkg and Core's environment; never from Core itself |
| `internal/soundcard` | The sound cards a Pi can be set up for, which one it has, from the device tree, ALSA and the HAT's I2C bus, and applying a choice through the packaged helper |
| `internal/timezone` | The zones the streamer's tzdata offers, the one `/etc/localtime` names, and setting one through systemd-timedated |
| `internal/addressing` | A connection's IPv4 addresses through NetworkManager: tried, then kept or reverted, with a record that outlives a restart |
| `internal/devicetree` | The board model and HAT identity the firmware leaves in the device tree |
| `internal/coreconf` | Core's interface, port and identity, the renderer's identity, and whether Core is installed, read from files without either running |
| `internal/dbusx` | The system-bus call surface shared by NetworkManager, systemd and timedated |
| `cmd/kalinka-supervisor` | Options, component supervision and process lifecycle |

The machine depends on a small networking interface, not D-Bus or shell tools.
Backend failures return fixed reason codes. Cancellation does not open a new
attempt until the previous backend has finished rollback. NetworkManager stages
a new profile and persists it only after DHCP. Its rollback brings the previous
profile back and returns once that has an IPv4 address or has failed, so the
hotspot, which starts when no network is up, cannot take the radio from one
coming back. It waits 15 seconds at most, since a failed join may first wait out
its 75 seconds and the app waits 100 for the outcome. DietPi
snapshots its fixed set of configuration files and restores them on failure or
interrupted startup.
The old Python DietPi rollback directory is recovered before accepting commands.

State lives in `/var/lib/kalinka-supervisor`, runtime sockets/lock in
`/run/kalinka-supervisor`, both private. Non-root laptop runs use the user's
configuration and runtime directories. `--state-dir` and `--runtime-dir` can
isolate a test. Retain the state directory between restarts: it holds rollback
records. Do not run multiple receivers with different state directories on the
same adapter/interface.

## Hardening applied

- Static `CGO_ENABLED=0` binaries; locked Go modules with `go.sum`; no runtime
  dependency installation or imports from Core.
- `Secret` redacts formatting, structured logs and JSON/text serialization.
  Tests cover formatting the containing command as well. Password buffers are
  cleared when possible. Go strings/D-Bus marshaling can retain copies until
  garbage collection; this is not a guaranteed memory-erasure boundary.
- Credentials travel over encrypted GATT or HTTP on the local network (WPA2
  on the setup hotspot), then local OS IPC, never subprocess
  arguments. Supplicant receives a derived WPA2 key through its Unix socket.
  NetworkManager receives settings through D-Bus. Raw command/backend errors
  and profile settings are not logged.
- Only BlueZ's current unique D-Bus owner may call GATT read/write and pairing
  methods. Property enumeration exposes a change marker, not credential data.
  Commands are bounded to 512 bytes, partial writes expire, and one phone owns
  each operation/result. Long reads use bounded per-reader snapshots.
- OS calls, scans, joins and rollback have deadlines. Subprocess cancellation
  kills the process group. Setup recovers pending transactions before BLE
  becomes available. The process restarts a failed setup component itself;
  systemd restarts the process and watches the setup loop, whose stall stops
  the watchdog ping.
- A sound card change runs the packaged `soundcard.sh` as the transient
  `kalinka-soundcard-apply.service`, started through `systemd-run`
  outside the sandbox. It edits the boot partition,
  `/etc/modprobe.d` and `/etc/asound.conf`. The supervisor itself only reads
  the device tree, ALSA's card list, the boot partition and a few registers
  on the HAT's I2C bus. The only input is a name from its own catalog.
- A time zone change is a call to systemd-timedated's `SetTimezone` over
  D-Bus, so timedated, outside the sandbox, writes `/etc/localtime`. The only
  input is a zone name the streamer's tzdata has, which timedated checks again.
- A Wi-Fi power-saving change is the one file the supervisor itself writes
  under `/etc` on a NetworkManager streamer, the snippet in
  `/etc/NetworkManager/conf.d`, which the unit opens for writing. It then asks
  NetworkManager to reread its configuration over D-Bus and runs `iw` on the
  interface names sysfs lists. The only input is `on` or `off`.
- An address change is a NetworkManager reapply of the running connection,
  which leaves the saved profile alone, so a reboot or a supervisor that
  stops mid-change brings the saved settings back. Only a confirmed change
  is written to the profile, by NetworkManager over D-Bus, without its
  secrets passing through the supervisor. The one file it writes is a record
  of the open change in its state directory.
- The control page and API answer local peers only, cannot be framed by other
  sites, and offer a closed set of typed actions;
  [their trust model](supervisor-control.md#trust-model) lists the rest.
- Reinstall runs in its own unit, `kalinka-reinstall.service`, which the
  supervisor package ships with its script. It never runs a script from Core's
  installation, which may be what is broken, and it is not confined by the
  supervisor's sandbox, as installing packages needs the whole system.
- The root unit uses `ProtectSystem=strict`, private temporary storage,
  `ProtectHome`, `NoNewPrivileges`, restricted address families and explicit
  writable networking/state paths. `AF_PACKET` permits AP authentication and DHCP
  in hostapd/dnsmasq. `/run` and DietPi's configuration paths must
  remain writable for ifupdown and DietPi's own tool. The unit sets
  `G_CHECK_ROOTFS_RW_VERIFIED=1` because DietPi's global mount check would reject
  this intentionally read-only root; actual file writes still fail closed.
  DHCP/supplicant start through `kalinka-wifi@.service`, outside the
  supervisor's process group and mount sandbox, and survive its normal restart.
  This helper runs native `ifup --force`/`ifdown --force`, accepting both `auto`
  and `allow-hotplug` configurations. It conflicts with the native `ifup@` unit;
  rollback stops both before restoring files. Normal boot still uses DietPi's
  existing networking configuration. This is a privileged
  network service, not a sandbox against a compromised root/kernel.

BLE Just Works encryption does not prove ownership or prevent active
man-in-the-middle attacks. This iteration authorizes nearby setup while offline;
it does not authorize future destructive recovery. Disable both
`KALINKA_BLE_SETUP` and `KALINKA_WIFI_AP_SETUP` to turn nearby setup off.

## Package updates today

For security fixes and other updates to the installed OS release, open
**Maintenance → System updates** in Supervisor. [System updates](supervisor-control.md#system-updates)
covers daily checks, the package list and changelogs, manual installation
with a restart prompt, optional automatic installation with restart and
live APT logs. The scheduled jobs run in `kalinka-os-check.service` and
`kalinka-os-update.service` after Kalinka's automatic update window.
[Package cleanup](supervisor-control.md#cleaning-up-unused-packages)
can be started manually or scheduled after the next successful update and
restart. The Supervisor package includes the helpers and depends on APT.

On an existing Debian-based installation, **Manage this streamer** (`base_config.server.manage_box`), on the **Streamer** tab of **Settings** with Expert on, opts into Supervisor. It is absent from the simple Server section. **Apply** saves the preference and restarts Kalinka, not the operating system. When enabled it installs Supervisor only if missing; when disabled it removes that package, preserving networking dependencies and persistent setup data. Internet access and a published Supervisor release for amd64 or arm64 are required to install.

The separate read-only `base_config.server.supervisor_status` appears in the simple **Server** section of the same **Streamer** tab and reports the actual package version or absence, pending work and the last failed attempt. An installed package is not a claim that its service is running or reachable; the app continues to discover the controls through the Supervisor API. With no saved preference, existing images and manual installations show the toggle enabled, and ordinary servers show it disabled. A failure leaves the requested preference visible alongside the actual state; restart from the app to retry.

The Debian package adds a pre-start step to `kalinka-restart.service`, using
system Python and a root-owned copy of the verified release installer. Only
the saved boolean is accepted; commands, package names and URLs cannot be
provided through settings. Package work runs outside Core's filesystem sandbox
and stops Core before making changes. The restart proceeds even if package
work fails. Ordinary boots and upgrades do not run this step, so a failed
network request cannot create a startup retry loop.

Core's existing Python update checker watches `kalinka-supervisor-v*` alongside Core and renderer releases. A newer supervisor alone makes the existing update action available. The root-side upgrade script still runs `install-release.sh`; that calls `install-supervisor.sh` only when the supervisor is already installed. Ordinary Core installations do not acquire a supervisor implicitly.

The helper chooses the matching `amd64` or `arm64` package, verifies its release checksum and Debian package identity, refuses downgrades, then lets apt install it. The package's post-install hook reloads systemd, re-enables the unit and restarts the supervisor, which also starts it on streamers where older packages left it off for lack of radios. Neither step can fail the Core upgrade that installs the package. Persistent setup rollback records and Wi-Fi daemons survive that restart. A checksum fetched from the same HTTPS release detects corruption; it is not an independent publisher signature.

Package releases remain cached when the feed rotates, but renderer/supervisor
update offers require a known Core bundle target for the existing upgrade API.
A cold feed containing only package releases therefore offers no upgrade until
a bundle target is known.

Supervisor releases use their own tags and workflow; image builds consume the package job's artifact. See [image builds](../packages/kalinka-image/README.md#ci-and-e2e-artifacts). The update-check integration ships with the next Core release; images built with an older published Core need that Core update before supervisor-only notifications appear.

## Becoming a supervisor

The supervisor runs on every streamer, with nearby setup as one component and the
control page and API as another. Keep these additions behind interfaces
separate from the provisioning machine:

1. A health collector checks link/address, Core's systemd state and HTTP health,
   disk space and recent fixed-category failures. It should distinguish missing
   network, failed Core and an unreachable external service. A failure opens a
   diagnostic state, not an automatic reinstall loop.
2. A recovery policy exposes a small list of typed actions: retry networking,
   restart Core, restore a known-good release, and repair Core's environment.
   No endpoint accepts arbitrary commands, paths or package URLs. The control
   API's `Controller` already admits one action at a time, refuses during
   installs, keeps reboot, power-off, reinstall and sound card changes off a
   Wi-Fi join or rollback, and audits outcomes without secrets. Restarting
   Core, rebooting, powering off, an online reinstall, setting the sound
   card and setting the time zone are delivered; the remaining actions join
   it.
3. The embedded control page and its dashboard keep working when Core is
   absent. BLE can advertise an additional recovery capability without
   changing the existing Wi-Fi UUIDs. The page's actions are served without
   authentication: the streamer is on a trusted LAN, a decision recorded with
   [its trust model](supervisor-control.md#trust-model). Each further action
   that can destroy data restates that decision in its own threat model before
   it ships.
4. Today's reinstall repairs Core online: it fetches the published release and
   rebuilds Core's environment from its wheels, so it needs the network and a
   working system Python. Offline repair uses an independently stored, verified
   release bundle and Python runtime when interpreter recovery is required. Build a replacement
   environment alongside the current one, verify it, switch atomically, health
   check and roll back. A wheel cache alone cannot repair a broken interpreter.
   Supervisor must never execute its own code from Core's environment.
5. Keep the existing scripts responsible for updates until a separate release-checking implementation is justified. A later Go release source can implement the same release-family/version interface without coupling it to BLE or health collection. The unprivileged Core service cannot write the supervisor executable; the existing authorized root upgrade unit can replace its Debian package.
6. Before adding release checks to Go, support offline recovery from one retained known-good Core build. Stage verified packages, wheels and any required Python runtime outside Core's venv. Promote a candidate only after a sustained healthy period **and actual successful use**, such as playback; process startup alone is not enough. Keep the previous known-good build until that confirmation, make promotion atomic, and never overwrite it with a failed update. A recovery request restores that exact retained build without checking GitHub or upgrading packages. Bound retained storage and version the manifest so future update ownership can change without losing recovery data.
7. Updating the supervisor itself remains package-managed. A future signed-release updater needs its own rollback and startup-health mechanism; a broken supervisor cannot restore itself by executing its broken binary. systemd or an independent installer must retain that responsibility.

Beyond the control page's actions, no offline release restore, local
admin socket or self-updater exists yet. These need their own threat model and
failure-injection tests before they gain root actions.

Bluetooth playback stays in a separate component. This service unregisters
only its own GATT application, advertisement and agent; it never shuts down
BlueZ or powers off the adapter. A future pairing coordinator should arbitrate
the shared default agent and adapter alias when audio pairing is introduced.
BLE setup and Classic Bluetooth A2DP can share hardware while using separate
connections/profiles; neither belongs in the other's lifecycle.

## Verification and limits

`make supervisor-test` runs the race detector and `go vet`. Tests cover captured
Python protocol outputs, credential redaction, phone ownership across disconnect,
rollback before retry, persistence recovery, DietPi control operations,
NetworkManager profile staging, which interfaces count as online on a staged
route table, the setup component's gate and restarts, and the control API
(see [its testing notes](supervisor-control.md#testing)).
`tests/capture_reference.py` documents how the frozen Python fixture was
produced; Python is not required to run the Go tests.

Local `run-test.sh` uses real encrypted BLE and simulated Wi-Fi and control
actions. `run-live.sh` uses real NetworkManager and changes the laptop network,
with the control API off. The read-only host NetworkManager smoke test is
opt-in, documented in the BLE guide.

A passing recorder test or ARM64 cross-build does not validate a DietPi radio,
DHCP hooks or the unit's writable-path allowlist on a running image. Before
shipping, exercise the actual DietPi service on a Pi, including power loss,
wrong credentials, failed DHCP, saved-network preservation and reboot recovery.
A VM with USB Wi-Fi and Bluetooth passed through can cover much of this but
cannot validate the Pi's UART Bluetooth firmware and shared radio behavior.

The DietPi integration follows the upstream [network tool](https://github.com/MichaIng/DietPi/blob/master/dietpi/dietpi-network)
and [global filesystem check](https://github.com/MichaIng/DietPi/blob/master/dietpi/func/dietpi-globals).
