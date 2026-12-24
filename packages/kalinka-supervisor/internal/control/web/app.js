"use strict";

const byId = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let info = null;
let status = null;
let soundcard = null;
let soundcardList = "";
let timezoneList = null;
// The streamer's zone at the last render, which the picker follows until someone changes it.
let timezoneShown = null;
let busy = false;
// Each progress flow polls until a newer flow, or a dismiss, takes over.
let flow = 0;

const UNIT_NAMES = {
  "kalinka.service": "Server",
  "kalinka-renderer.service": "Renderer",
  "kalinka-transcoder.service": "Transcoder",
  "kalinka-supervisor.service": "Supervisor",
  "kalinka-kiosk.service": "Kiosk",
  "kalinka-kiosk-cec.service": "Kiosk CEC",
  "kalinka-plugins.service": "Plugin installation or removal",
  "kalinka-upgrade.service": "Upgrade",
  "kalinka-renderer-upgrade.service": "Renderer upgrade",
  "kalinka-os-check.service": "System update check",
  "kalinka-os-cleanup.service": "Package cleanup",
  "kalinka-os-update.service": "System update",
  "kalinka-reinstall.service": "Reinstall",
  "kalinka-soundcard.service": "Sound card",
  "kalinka-soundcard-apply.service": "Sound card setup",
  "kalinka-plugin-removal.service": "Plugin removal",
};

const STATES = {
  active: ["Running", "ok"],
  activating: ["Starting", "wait"],
  reloading: ["Reloading", "wait"],
  deactivating: ["Stopping", "wait"],
  failed: ["Failed", "bad"],
  inactive: ["Stopped", "off"],
};

const SETUP = { running: "On", waiting: "Waiting", off: "Off" };

const RADIOS = { bluetooth: "Bluetooth", wifi: "Wi-Fi" };

// Past tense, as a radio stays listed until it next works; a missing adapter is rechecked every ten seconds.
const RADIO_PROBLEMS = {
  radio_blocked: "was switched off",
  radio_hard_blocked: "was off at a hardware switch",
  no_adapter: "has no adapter",
  unavailable: "did not respond",
};

function setupFact(s) {
  const problems = Object.entries(s.radio_problems || {}).map(([radio, code]) =>
    `${RADIOS[radio] || radio} ${RADIO_PROBLEMS[code] || RADIO_PROBLEMS.unavailable}`);
  return [SETUP[s.setup], ...problems].filter(Boolean).join(" · ");
}

const ACTIONS = {
  restart_core: {
    icon: "i-restart",
    title: "Restart server?",
    body: "Kalinka's server starts again. Playback stops for a moment, and the app reconnects by itself.",
    go: "Restart",
    follow: followRestart,
  },
  reboot: {
    icon: "i-reboot",
    title: "Restart the streamer?",
    body: "The whole player restarts. Playback stops, and the streamer is back in a minute or two.",
    go: "Restart",
    follow: followReboot,
  },
  poweroff: {
    icon: "i-power",
    danger: true,
    title: "Power off the streamer?",
    body: "The player shuts down safely. To start it again, unplug it and plug it back in.",
    go: "Power off",
    follow: followPowerOff,
  },
  preview_os_cleanup: { follow: followCleanup },
  cleanup_os: {
    icon: "i-reinstall",
    danger: true,
    title: "Remove the listed packages?",
    body: "APT will recheck the list before removal. Software installed outside APT may still use these packages.",
    go: "Remove packages",
    follow: followCleanup,
  },
  check_os_updates: {
    follow: followOSCheck,
  },
  update_os: {
    icon: "i-reinstall",
    title: "Update the operating system?",
    body: "The streamer will verify and install the listed packages. Playback and network access may stop briefly. Keep the power on. You can choose when to restart.",
    go: "Update now",
    follow: followOSUpdate,
  },
  reinstall: {
    icon: "i-reinstall",
    danger: true,
    title: "Reinstall Kalinka?",
    body: "Downloads the installer from kalinkaplayer.com, installs the server, its plugins and the renderer again, and rebuilds the server's Python environment. Settings and music stay. It takes several minutes, and playback stops until it finishes.",
    go: "Reinstall",
    follow: followReinstall,
  },
  set_soundcard: {
    icon: "i-sound",
    title: "Change the sound card?",
    body: (label) => `Sets the streamer up for ${label}. If its boot configuration has to change, the streamer restarts once, which takes a minute or two.`,
    go: "Apply",
    during: { title: "Setting up the sound card", body: "Writing the boot configuration…" },
    follow: followSoundcard,
  },
  set_timezone: {
    icon: "i-clock",
    title: "Change the time zone?",
    body: (zone) => `The streamer shows the time in ${zone} from now on. A now-playing display restarts to follow; playback carries on.`,
    go: "Apply",
    during: { title: "Setting the time zone", body: "Waiting for the streamer…" },
    follow: followTimezone,
  },
  remove_plugin: {
    icon: "i-remove",
    danger: true,
    title: (name) => `Remove ${name}?`,
    body: (name) => `The ${name} plugin's package is removed and the server starts again without it. Its settings stay, and it can be installed again from the app. Playback stops until the server is back.`,
    go: "Remove",
    follow: followRemoval,
  },
};

// Pickers group a maker's boards, then the Pi's own outputs, then no HAT at all.
const SOUNDCARD_GROUPS = { onboard: "The Pi's own outputs", none: "No HAT" };

// A plugin package the supervisor may remove: never the SDK the server depends on.
function removable(name) {
  return /^kalinka-plugin-[a-z0-9][a-z0-9+.-]*$/.test(name) && name !== "kalinka-plugin-sdk";
}

function pluginName(name) {
  return name.replace(/^kalinka[-_]plugin[-_]/i, "");
}

function unitName(unit) {
  if (UNIT_NAMES[unit]) return UNIT_NAMES[unit];
  const wifi = /^kalinka-wifi@(.+)\.service$/.exec(unit);
  if (wifi) return `Wi-Fi (${wifi[1]})`;
  if (unit.startsWith("kalinka-journal-reader@")) return "Log reader";
  return unit;
}

function stateLook(state) {
  return STATES[state] || ["Unknown", "off"];
}

function bytes(n) {
  if (n == null) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

function percent(p) {
  if (p == null) return "–";
  return `${p < 10 ? p.toFixed(1) : Math.round(p)}%`;
}

function duration(seconds) {
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (d) return `${d} day${d === 1 ? "" : "s"} ${h} h`;
  if (h) return `${h} h ${m} min`;
  return `${m} min`;
}

async function getJSON(path) {
  const response = await fetch(path, { cache: "no-store" });
  if (!response.ok) throw new Error(`${path} answered ${response.status}`);
  return response.json();
}

let setup = null;
let networkRequest = 0;
let changingRadio = false;
let radioMessage = "";

async function changeWiFi() {
  const enable = byId("wifi-enable").checked;
  changingRadio = true;
  networkRequest++;
  radioMessage = enable ? "Enabling Wi-Fi…" : "Disabling Wi-Fi…";
  renderConnection();
  try {
    const response = await fetch("/v1/setup", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Kalinka-Setup-Client": "supervisor-dashboard" },
      body: JSON.stringify({ v: 1, op: enable ? "enable_wifi" : "disable_wifi" }),
    });
    const result = await response.json();
    if (!response.ok) {
      const reasons = {
        ethernet_required: "Open Supervisor through Ethernet to turn Wi-Fi off.",
        radio_hard_blocked: "Wi-Fi is disabled by a hardware switch. Turn that switch on and try again.",
        busy: "Network setup is busy. Wait for it to finish and try again.",
      };
      radioMessage = reasons[result.error] || "Could not change Wi-Fi. Check the adapter and try again.";
    } else {
      radioMessage = "";
    }
  } catch (_) {
    radioMessage = "The supervisor could not be reached. Check your connection and try again.";
  } finally {
    // NetworkManager can acknowledge the change before the kernel switch follows it.
    setup = await readNetwork();
    for (let i = 0; i < 3 && !radioMessage && setup?.wifi_enabled === !enable; i++) {
      await sleep(300);
      setup = await readNetwork();
    }
    if (!radioMessage && setup?.wifi_enabled !== enable) {
      radioMessage = "Could not confirm the change. Check the connection and try again.";
    }
    changingRadio = false;
    renderConnection();
  }
}

async function getLog(unit) {
  const response = await fetch(`/v1/${unit}/log`, { cache: "no-store" });
  return response.ok ? response.text() : "The log could not be read.";
}

// The streamer's identity, so an address that now leads to another streamer acts on nothing.
function identity() {
  const id = {};
  if (info && info.server_id) id.server_id = info.server_id;
  if (info && info.renderer_id) id.renderer_id = info.renderer_id;
  return id;
}

async function post(action, extra = {}) {
  const response = await fetch(`/v1/actions/${action}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...identity(), ...extra }),
  });
  if (response.status === 202) return response.json();
  let message = "The supervisor did not accept the request.";
  try {
    message = (await response.json()).detail.message;
  } catch (_) {
    // The fixed message above stands.
  }
  throw new Error(message);
}

function notice(kind, text, button) {
  const el = document.createElement("div");
  el.className = `notice notice-${kind}`;
  const span = document.createElement("span");
  span.textContent = text;
  el.append(span);
  if (button) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "button neutral";
    b.textContent = button.label;
    b.addEventListener("click", button.onClick);
    el.append(b);
  }
  return el;
}

function renderNotices() {
  const list = byId("notices");
  list.replaceChildren();
  if (!status) return;
  const s = status;
  if (s.pending === "poweroff") list.append(notice("wait", "The streamer is powering off."));
  if (s.pending === "reboot") list.append(notice("wait", "The streamer is restarting."));
  const removal = s.plugin_removal;
  const removing = pluginName(removal.package || "a plugin");
  if (s.reinstall.state === "running") {
    list.append(notice("wait", "Kalinka is being reinstalled.", { label: "Show progress", onClick: () => followReinstall(null) }));
  } else if (removal.state === "running") {
    list.append(notice("wait", `${removing} is being removed.`, { label: "Show progress", onClick: () => followRemoval(null, { package: removal.package || "" }) }));
  } else if (s.os_update?.state === "running") {
    list.append(notice("wait", "The operating system is updating.", { label: "Show progress", onClick: showOSLog }));
  } else if (s.os_cleanup?.state === "running") {
    list.append(notice("wait", "Package cleanup is in progress.", { label: "Show progress", onClick: showCleanupLog }));
  } else if (s.os_check?.state === "running") {
    list.append(notice("wait", "Checking for system updates.", { label: "Show progress", onClick: showOSCheckLog }));
  } else if (s.upgrading) {
    list.append(notice("wait", "Packages are being installed. The controls wait until that finishes."));
  }
  if (s.reinstall.state === "failed") {
    list.append(notice("error", `The last reinstall failed${finishedAt(s.reinstall)}.`, { label: "Show log", onClick: () => showUnitLog("reinstall", "The last reinstall failed", "Reinstall again once the cause is fixed.") }));
  }
  if (removal.state === "failed") {
    list.append(notice("error", `Removing ${removing} failed${finishedAt(removal)}.`, { label: "Show log", onClick: () => showUnitLog("plugin-removal", "The plugin was not removed", "Try again once the cause is fixed.") }));
  }
  if (s.os_cleanup?.state === "failed") {
    list.append(notice("error", `Package cleanup stopped${finishedAt(s.os_cleanup)}.`, { label: "Show log", onClick: showCleanupLog }));
  }
  if (s.os_check?.state === "failed") {
    list.append(notice("error", `The system update check failed${finishedAt(s.os_check)}.`, { label: "Show log", onClick: showOSCheckLog }));
  }
  if (s.os_update?.state === "failed") {
    list.append(notice("error", `The system update stopped${finishedAt(s.os_update)}.`, { label: "Show log", onClick: showOSLog }));
  }
  if (s.os_update?.reboot_required && !s.upgrading && !s.pending) {
    if (s.os_update.restart_pending) {
      list.append(notice("wait", "System updates installed. The streamer will restart automatically."));
    } else {
      list.append(notice("wait", "Restart the streamer to finish applying system updates.", { label: "Restart", onClick: () => confirmAction("reboot") }));
    }
  }
  if (s.core === "failed") {
    list.append(notice("error", "Kalinka's server stopped after an error. Restarting it often helps; if it keeps failing, reinstall or remove the plugin that broke it."));
  }
}

function finishedAt(outcome) {
  return outcome.finished_at ? ` on ${new Date(outcome.finished_at).toLocaleString()}` : "";
}

// A streamer that runs only a renderer has no server to restart or reinstall.
function serverInstalled() {
  return !info || info.actions.includes("restart_core");
}

function renderStatus() {
  const [label, look] = status ? stateLook(status.core) : ["Unknown", "off"];
  const offline = !byId("unreachable").hidden;
  byId("core-pill").className = `pill ${offline || !serverInstalled() ? "off" : look}`;
  byId("core-label").textContent = !serverInstalled() ? "Renderer only"
    : offline ? "Offline" : status?.core === "active" ? "Online" : status ? label : "Checking";
  const open = byId("open-core");
  open.hidden = offline || !serverInstalled() || !status || status.core !== "active";
  byId("network-setup").hidden = open.hidden;
  if (status) open.href = `${location.protocol}//${location.hostname}:${status.core_port}/`;
  renderNotices();
  renderOSUpdates();
  renderConnection();
  renderAddresses();
  lockActions();
  byId("soundcard-apply").disabled = locked() || !soundcardChanged();
  renderTimezone();
}

function locked() {
  return !status || !byId("unreachable").hidden || status.upgrading || status.pending != null || busy;
}

// Every control waits while something privileged runs, and stays off when this streamer does not offer it.
function lockActions() {
  for (const button of document.querySelectorAll("[data-backup-action]")) {
    const estimating = button.id === "backup-create" && byId("backup-full").checked && byId("backup-size").hasAttribute("aria-busy");
    button.disabled = locked() || !info || estimating;
  }
  for (const button of document.querySelectorAll("[data-action]")) {
    const available = button.dataset.action !== "update_os" || status?.os_check?.packages?.length > 0;
    const offered = available && info && info.actions.includes(button.dataset.action);
    const waitForRestart = button.dataset.action === "preview_os_cleanup" && status?.os_update?.reboot_required;
    button.disabled = locked() || !offered || waitForRestart;
    button.hidden = !available || (info != null && !offered);
    if (button.dataset.action === "reinstall") byId("reinstall-hint").hidden = !offered;
  }
}

function fact(list, label, value) {
  if (value == null || value === "") return;
  const node = byId("fact").content.firstElementChild.cloneNode(true);
  node.querySelector("dt").textContent = label;
  node.querySelector("dd").textContent = value;
  list.append(node);
}

function versions(id, items, label) {
  const list = byId(id);
  list.replaceChildren();
  for (const item of items) fact(list, label(item.name), item.version);
  byId(`${id}-empty`).hidden = items.length > 0;
}

function renderView() {
  const sections = byId("sections");
  sections.querySelector('[href="#plugins"]').hidden = !serverInstalled() && !byId("plugins").children.length;
  sections.querySelector('[href="#updates"]').hidden = !info?.actions.includes("update_os");
  const links = [...sections.querySelectorAll("a")];
  const aliases = { "wifi-powersave": "network", soundcard: "audio", "backup-restore": "backups" };
  const fragment = location.hash.slice(1);
  const target = aliases[fragment] || fragment;
  const link = links.find(a => !a.hidden && a.hash === "#" + target) || links[0];
  const view = link.hash.slice(1);
  byId("page-title").textContent = link.textContent;
  byId("page-description").textContent = link.dataset.desc || "";
  for (const a of links) {
    if (a === link) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  document.querySelector(".panels").dataset.view = view;
  for (const panel of document.querySelectorAll("[data-views]")) {
    panel.hidden = !panel.dataset.views.split(" ").includes(view);
  }
  lockActions();
}

function initNavigation() {
  const nav = byId("sections");
  const menu = nav.querySelector("button");
  const closeMenu = () => menu.setAttribute("aria-expanded", "false");
  menu.hidden = false;
  menu.addEventListener("click", () => {
    menu.setAttribute("aria-expanded", String(menu.getAttribute("aria-expanded") !== "true"));
  });
  nav.addEventListener("keydown", e => {
    if (e.key === "Escape" && menu.getAttribute("aria-expanded") === "true") {
      closeMenu();
      menu.focus();
    }
  });
  nav.addEventListener("click", e => {
    const link = e.target.closest("a");
    if (!link) return;
    closeMenu();
    if (link.hash === location.hash) navigate();
  });

  const power = byId("power");
  const toggle = power.querySelector("summary");
  const dismiss = (e) => {
    if (!power.contains(e.target)) power.open = false;
    if (!nav.contains(e.target)) closeMenu();
  };
  document.addEventListener("click", dismiss);
  document.addEventListener("focusin", dismiss);
  power.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      power.open = false;
      toggle.focus();
    }
  });
  function navigate() {
    renderView();
    window.scrollTo(0, 0);
    const overview = document.querySelector(".panels").dataset.view === "overview";
    byId(overview ? "hero-title" : "page-title").focus({ preventScroll: true });
  }
  window.addEventListener("hashchange", () => {
    closeConfirm();
    closeMenu();
    if (byId("address-dialog").open) closeAddress();
    const backup = byId("backup-dialog");
    if (backup?.open) {
      // Back can hide the dialog's parent. Allow a pending restore to cancel
      // or a running download to minimise before switching sections.
      backup.addEventListener("close", navigate, {once: true});
      byId("backup-close").click();
      return;
    }
    navigate();
  });
  renderView();
}

function capacity(id, used, total) {
  const known = total > 0;
  const unit = total >= 1024 ** 4 ? "TB" : total >= 1024 ** 3 ? "GB" : "MB";
  const divisor = { MB: 1024 ** 2, GB: 1024 ** 3, TB: 1024 ** 4 }[unit];
  const format = value => (value / divisor).toFixed(1);
  byId(id + "-value").textContent = known ? format(used) : "–";
  byId(id + "-total").textContent = known ? `/ ${format(total)} ${unit}` : "";
  byId(id + "-fill").style.width = known ? Math.max(0, Math.min(100, used * 100 / total)) + "%" : "0";
}

function sparkline(id, readings) {
  const values = readings.filter(Number.isFinite);
  const low = id === "cpu" ? 0 : Math.min(...values) - 0.5;
  const span = Math.max(id === "cpu" ? 2 : 1, Math.max(...values) - low);
  const lines = [], areas = [];
  let points = [];
  // Break the line at missing readings instead of inventing samples.
  for (let i = 0; i < readings.length; i++) {
    const value = readings[i];
    if (!Number.isFinite(value)) continue;
    const x = (280 * i / Math.max(1, readings.length - 1)).toFixed(1);
    const y = (40 - (value - low) / span * 34).toFixed(1);
    points.push([x, y]);
    if (!Number.isFinite(readings[i + 1])) {
      if (points.length > 1) {
        const path = "M" + points.join(" L");
        lines.push(path);
        areas.push(path + ` V44 H${points[0][0]} Z`);
      }
      points = [];
    }
  }
  byId(id + "-line").setAttribute("d", lines.join(" "));
  byId(id + "-area").setAttribute("d", areas.join(" "));
}

function renderReadings(h, history) {
  const cpu = history.at(-1)?.cpu_percent ?? h.cpu_percent;
  byId("cpu-value").textContent = percent(cpu);
  byId("temp-value").textContent = h.temperature_c == null ? "–" : `${h.temperature_c.toFixed(1)} °C`;
  sparkline("cpu", history.map(p => p.cpu_percent));
  sparkline("temp", history.map(p => p.temperature_c));
  capacity("mem", h.memory_total - h.memory_available, h.memory_total);
  capacity("disk", h.disk_total - h.disk_free, h.disk_total);
}

function setState(el, text, look) {
  el.className = "state " + look;
  el.textContent = text;
}

function renderConnection() {
  const n = setup?.network;
  const wifi = n?.kind === "wifi";
  byId("connection-name").textContent = wifi ? "Wi-Fi" : n?.kind === "wired" ? "Ethernet" : "Connection";
  byId("connection-detail").textContent = [n?.address, n?.ssid || n?.interface].filter(Boolean).join(" · ");
  const connection = byId("connection-state");
  if (!n) setState(connection, "Unavailable", "off");
  else if (n.connected) setState(connection, "Connected", "ok");
  else setState(connection, "Disconnected", "wait");
  byId("network-summary").textContent = n?.connected
    ? [byId("connection-name").textContent, n.address].filter(Boolean).join(" · ") : connection.textContent;
  const radio = byId("wifi-enable");
  const enabled = setup?.wifi_enabled;
  const needsEthernet = enabled && !setup.wifi_can_disable;
  byId("wifi-radio").hidden = !info?.network_setup || enabled == null;
  if (!changingRadio) radio.checked = !!enabled;
  radio.disabled = locked() || changingRadio || needsEthernet;
  const hint = needsEthernet && info?.network_setup ? "Open Supervisor using its Ethernet IP address to turn Wi-Fi off." : "";
  byId("wifi-enable-status").textContent = radioMessage || hint;
  const saving = document.querySelector("#wifi-powersave button");
  if (saving) saving.disabled = locked() || changingRadio || enabled === false;
}

function readNetwork() {
  return getJSON("/v1/setup").catch(() => null);
}

async function refreshNetwork() {
  if (changingRadio) return;
  const request = ++networkRequest;
  const latest = await readNetwork();
  if (changingRadio || request !== networkRequest) return;
  setup = latest;
  renderConnection();
}

let addresses = null;
let hostName = "";
let editing = null;
// A change being sent goes on whatever the page does, so the dialog stays until the answer.
let applyingAddress = false;

const CHANGE_REASONS = {
  not_applied: "The network service refused the new settings.",
  not_confirmed: "The new address was not confirmed in time.",
  no_address: "The router did not give the streamer an address.",
  not_saved: "The new settings could not be saved.",
  interrupted: "The supervisor restarted during the change.",
};

function changeOpen() {
  return ["applying", "confirming", "reverting"].includes(addresses?.change?.state);
}

function interfaceLabel(iface) {
  const label = iface.kind === "wifi" ? "Wi-Fi" : "Ethernet";
  const alike = addresses.interfaces.filter((other) => other.kind === iface.kind).length;
  return alike > 1 ? `${label} (${iface.interface})` : label;
}

// The streamer's name on the network, which follows it to any address.
function nameAddress() {
  const port = location.port ? `:${location.port}` : "";
  return hostName ? `http://${hostName}.local${port}` : "the streamer by its .local name";
}

function mask(prefix) {
  const bits = (0xffffffff << (32 - prefix)) >>> 0;
  return [24, 16, 8, 0].map((shift) => (bits >>> shift) & 255).join(".");
}

function addressRow(iface) {
  const row = document.createElement("div");
  row.className = "line";
  const text = document.createElement("div");
  const name = document.createElement("h4");
  name.textContent = interfaceLabel(iface);
  const detail = document.createElement("p");
  const c = iface.connection;
  const method = c && (c.ipv4.method === "manual" ? `Fixed ${c.ipv4.address}` : "Automatic");
  detail.textContent = iface.connected && c
    ? [method, c.current.address !== c.ipv4.address && c.current.address, c.ssid].filter(Boolean).join(" · ")
    : [method, "Not connected"].filter(Boolean).join(" · ");
  text.append(name, detail);
  const change = document.createElement("button");
  change.className = "button neutral";
  change.type = "button";
  change.textContent = "Change";
  change.setAttribute("aria-label", `Change the ${name.textContent} address`);
  change.disabled = !changeable(iface) || locked() || changeOpen();
  change.addEventListener("click", () => openAddress(iface, change));
  row.append(text, change);
  return row;
}

// Ethernet with nothing up keeps its settings for when a cable goes in; Wi-Fi with nothing up has nowhere to keep them.
function changeable(iface) {
  return iface.connected ? Boolean(iface.connection) : iface.kind === "wired";
}

let addressesShown = "";
function renderAddresses() {
  byId("addresses").hidden = !addresses;
  if (!addresses) return;
  // Rebuilt only on a change, so a focused Change button keeps its focus.
  const shown = JSON.stringify([addresses.interfaces, addresses.change?.state, addresses.change?.interface, locked()]);
  if (shown === addressesShown) return;
  addressesShown = shown;
  byId("address-rows").replaceChildren(...addresses.interfaces.map(addressRow));
  const note = byId("address-change");
  const c = addresses.change;
  note.hidden = !changeOpen();
  if (!changeOpen()) return;
  note.className = "notice notice-wait";
  const label = interfaceLabel(addresses.interfaces.find((i) => i.interface === c.interface) || { kind: "", interface: c.interface });
  note.textContent = c.state === "reverting" ? `The ${label} connection is going back to its saved settings.`
    : `The ${label} connection is trying a new address. It goes back to its saved settings unless the change is confirmed.`;
}

async function refreshAddresses() {
  try {
    addresses = await getJSON("/v1/network");
  } catch (_) {
    return;
  }
  renderAddresses();
}

function addressMethod() {
  return byId("address-form").elements["address-method"].value;
}

function describeAddress() {
  const manual = addressMethod() === "manual";
  const offline = editing && !editing.iface.connected;
  byId("address-fixed").hidden = !manual;
  const missing = [];
  if (manual && !byId("address-gateway").value.trim()) missing.push("a gateway");
  if (manual && !byId("address-dns1").value.trim() && !byId("address-dns2").value.trim()) missing.push("a DNS server");
  byId("address-hint").textContent = missing.length
    ? `Without ${missing.join(" or ")}, the streamer cannot reach streaming services or updates. It can still play music from your network.`
    : offline ? "The streamer saves these settings now and uses them when a cable is connected."
    : !manual
      ? "Your router assigns the address. This page follows the streamer to it. If your device cannot reach it there, the streamer goes back to its current settings within 3 minutes."
      : "After you apply, this page opens the streamer at its new address. If that fails, the streamer goes back to its current settings within 2 minutes.";
}

function openAddress(iface, opener) {
  editing = { iface, opener };
  const c = iface.connection;
  const blank = { address: null, prefix: null, gateway: null, dns: [] };
  const saved = !c ? blank : c.ipv4.method === "manual" ? c.ipv4 : c.current;
  byId("address-title").textContent = `${interfaceLabel(iface)} address`;
  byId("address-connection").textContent = !iface.connected ? "Not connected. The settings apply when a cable is connected."
    : [c.ssid ? `Network ${c.ssid}` : c.name, c.current.address && `now ${c.current.address}`].filter(Boolean).join(" · ");
  const form = byId("address-form");
  form.elements["address-method"].value = c ? c.ipv4.method : "auto";
  byId("address-ip").value = saved.address || "";
  byId("address-prefix").value = String(saved.prefix || 24);
  byId("address-gateway").value = saved.gateway || "";
  byId("address-dns1").value = saved.dns[0] || "";
  byId("address-dns2").value = saved.dns[1] || "";
  byId("address-error").hidden = true;
  byId("address-ip").removeAttribute("aria-invalid");
  holdAddress(false);
  describeAddress();
  byId("address-dialog").showModal();
  byId("address-title").focus();
}

function holdAddress(held) {
  applyingAddress = held;
  for (const id of ["address-apply", "address-cancel", "address-close"]) byId(id).disabled = held;
}

function closeAddress() {
  if (applyingAddress) return;
  byId("address-dialog").close();
  editing?.opener.focus();
  editing = null;
}

async function applyAddress(event) {
  event.preventDefault();
  const error = byId("address-error");
  const method = addressMethod();
  const { iface } = editing;
  const body = { interface: iface.interface, method };
  if (method === "manual") {
    const ip = byId("address-ip");
    if (!ip.value.trim()) {
      ip.setAttribute("aria-invalid", "true");
      error.textContent = "Enter the address the streamer should use.";
      error.hidden = false;
      ip.focus();
      return;
    }
    body.address = ip.value.trim();
    body.prefix = Number(byId("address-prefix").value);
    const gateway = byId("address-gateway").value.trim();
    if (gateway) body.gateway = gateway;
    body.dns = [byId("address-dns1").value.trim(), byId("address-dns2").value.trim()].filter(Boolean);
  }
  holdAddress(true);
  let result;
  try {
    result = await post("set_ipv4", body);
  } catch (e) {
    error.textContent = e.message;
    error.hidden = false;
    return;
  } finally {
    holdAddress(false);
  }
  const label = interfaceLabel(iface);
  byId("address-dialog").close();
  editing = null;
  if (result.state === "kept") {
    ++flow;
    showProgress({ title: "Settings saved", body: "" });
    finishProgress({ ok: true, title: "Settings saved", body: `The streamer uses them when ${label} is connected.` });
    refreshAddresses();
  } else if (method === "manual") followFixedAddress(result);
  else followAutomaticAddress(result);
}

function followFixedAddress(result) {
  // Time for the network to take the address, and for this page's server to listen on it.
  moveTo(result.address, result.token, result.confirm_within, 5000);
}

// moveTo opens this page at the streamer's new address, which keeps the change token names.
async function moveTo(address, token, within, settle) {
  const step = ++flow;
  const target = new URL(location.href);
  // A preview moves to no address, so it confirms where it is.
  if (!byId("addresses").hasAttribute("data-simulated")) target.hostname = address;
  target.search = "";
  // In the fragment, the token never reaches a server log or a Referer.
  target.hash = `confirm_ipv4=${token}`;
  showProgress({
    title: `Moving to ${address}`,
    body: `This page opens the streamer at its new address to keep it. If your device cannot reach that address, the streamer goes back to its previous settings within ${duration(within)} and answers here again.`,
  });
  await sleep(settle);
  if (step !== flow) return;
  // A page already at the new address would only change its fragment, and load nothing.
  if (target.origin === location.origin) confirmAddress(token);
  else location.assign(target);
}

async function followAutomaticAddress(result) {
  const step = ++flow;
  showProgress({
    title: "Switching to an automatic address",
    body: "The streamer is asking your router for an address. This page follows it there.",
  });
  const started = Date.now();
  while (step === flow) {
    await sleep(2000);
    let report = null;
    try {
      report = await getJSON("/v1/network");
    } catch (_) {
      // Its old address goes once the change settles, which another client may have done.
    }
    const c = report?.change;
    if (c?.state === "confirming" && c.address) {
      moveTo(c.address, result.token, c.remaining_seconds, 0);
      return;
    }
    if (c?.state === "kept") {
      addresses = report;
      renderAddresses();
      finishProgress({ ok: true, title: "Automatic address kept", body: "The router assigns the streamer its address from now on." });
      return;
    }
    if (c?.state === "reverted") {
      addresses = report;
      renderAddresses();
      finishProgress({ ok: false, title: "The fixed address stays", body: `${CHANGE_REASONS[c.reason] || "The change did not work."} The streamer went back to its previous settings.` });
      return;
    }
    if (Date.now() - started > (result.confirm_within + 30) * 1000) {
      finishProgress({ ok: true, title: "The streamer has a new address", body: `This address no longer answers. Open ${nameAddress()} to reach the streamer.` });
      return;
    }
  }
}

async function confirmAddress(token, thenPlayer = false) {
  ++flow;
  showProgress({ title: "Keeping the new address", body: "The streamer answered at its new address. Saving the settings…" });
  try {
    const result = await post("confirm_ipv4", { token });
    await Promise.all([refreshDashboard(), refreshStatus()]);
    if (thenPlayer && status?.core === "active") {
      showProgress({ title: "New address kept", body: `The streamer now uses ${result.address}. Opening the player there…` });
      location.assign(`${location.protocol}//${location.hostname}:${status.core_port}/`);
      return;
    }
    finishProgress({ ok: true, title: "New address kept", body: `The streamer now uses ${result.address}. Update your bookmarks, or open it by name: ${nameAddress()}.` });
  } catch (e) {
    finishProgress({ ok: false, title: "The address was not kept", body: `${e.message.replace(/\.$/, "")}. The streamer goes back to its previous settings.` });
  }
  refreshAddresses();
}

function initAddresses() {
  const select = byId("address-prefix");
  for (let prefix = 30; prefix >= 8; prefix--) {
    select.add(new Option(`${mask(prefix)} (/${prefix})`, String(prefix)));
  }
  const form = byId("address-form");
  form.addEventListener("input", describeAddress);
  form.addEventListener("change", describeAddress);
  form.addEventListener("submit", applyAddress);
  byId("address-ip").addEventListener("input", (e) => e.target.removeAttribute("aria-invalid"));
  byId("address-close").addEventListener("click", closeAddress);
  byId("address-cancel").addEventListener("click", closeAddress);
  byId("address-dialog").addEventListener("cancel", (e) => {
    e.preventDefault();
    closeAddress();
  });
}

function renderHero(h) {
  hostName = h.hostname || "";
  byId("hero-title").textContent = h.hostname || "Kalinka";
  const model = h.model.replace(/ Rev [0-9.]+$/, "");
  const os = h.dietpi ? "DietPi " + h.dietpi : h.os.replace(/^Debian GNU\/Linux (\d+) \(.*\)$/, "Debian $1");
  const sub = byId("hero-sub");
  sub.replaceChildren();
  for (const text of [model, os, h.uptime_seconds ? "Up " + duration(h.uptime_seconds) : ""]) {
    if (!text) continue;
    const part = document.createElement("span");
    part.textContent = text;
    sub.append(part);
  }
}

const COMPONENTS = new Map([
  ["kalinka-server", "Kalinka Server"],
  ["kalinka-renderer", "Renderer"],
  ["kalinka-transcoder", "Transcoder"],
  ["kalinka-web", "Web player"],
  ["kalinka-supervisor", "Supervisor"],
  ["kalinka-kiosk", "Kiosk display"]
]);

function pluginLabel(pkg) {
  const name = pluginName(pkg);
  return ({
    bluetooth: "Bluetooth", dummydevice: "Dummy device", jamendo: "Jamendo",
    localfiles: "Local files", musiccast: "MusicCast", qobuz: "Qobuz",
    tidal: "TIDAL", upnp: "UPnP", webradio: "Web radio"
  })[name] || name;
}

let softwareShown = "";
function renderSoftware(d) {
  const software = JSON.stringify([d.packages, d.plugins, d.python]);
  if (software === softwareShown) return;
  softwareShown = software;
  const core = Array.from(COMPONENTS.keys(), name => d.packages.find(p => p.name === name)).filter(Boolean);
  versions("packages", core, name => COMPONENTS.get(name));
  const main = core[0];
  byId("player-summary").textContent = main ? COMPONENTS.get(main.name) + " " + main.version.split("+")[0] : "Installed versions";
  const support = byId("support-versions");
  support.replaceChildren();
  fact(support, "Python", d.python);
  for (const p of d.packages) {
    if (COMPONENTS.has(p.name) || removable(p.name)) continue;
    fact(support, p.name === "kalinka-plugin-sdk" ? "Plugin SDK" : p.name, p.version);
  }
  support.parentElement.hidden = !support.children.length;
  renderPlugins(d);
}

function renderDashboard(d) {
  const h = d.host;
  byId("freshness").textContent = "Updated " + new Date().toLocaleTimeString();
  renderHero(h);
  renderReadings(h, d.history || []);

  const count = d.services.length;
  const running = d.services.filter(s => s.state === "active").length;
  const summary = byId("services-summary");
  summary.classList.toggle("summary-ok", count > 0 && count === running);
  if (!count) summary.textContent = "No services found";
  else if (count === 1 && running) summary.textContent = "1 service running";
  else summary.textContent = running === count ? `All ${count} services running` : `${running} of ${count} services running`;
  const rows = byId("services");
  rows.replaceChildren();
  for (const svc of d.services) {
    const row = byId("service-row").content.firstElementChild.cloneNode(true);
    const name = row.querySelector(".service-name");
    name.textContent = unitName(svc.unit);
    name.title = svc.unit;
    const [label, look] = stateLook(svc.state);
    setState(row.querySelector(".state"), label, look);
    row.querySelector(".mem").textContent = bytes(svc.memory);
    row.querySelector(".cpu").textContent = percent(svc.cpu_percent);
    rows.append(row);
  }

  const host = byId("host");
  host.replaceChildren();
  fact(host, "Hostname", h.hostname);
  fact(host, "Model", h.model);
  const os = h.dietpi ? `DietPi ${h.dietpi} · ${h.os}` : h.os;
  fact(host, "Operating system", os);
  byId("os-name").textContent = os || "Operating system";
  fact(host, "Kernel", h.kernel);
  fact(host, "Processors", h.cpus ? String(h.cpus) : "");
  fact(host, "Uptime", h.uptime_seconds ? duration(h.uptime_seconds) : "");
  fact(host, "Nearby setup", status ? setupFact(status) : "");
  fact(host, "Control protocol", info?.protocol);
  const metrics = byId("performance-facts");
  metrics.replaceChildren();
  fact(metrics, "Temperature", h.temperature_c == null ? "" : h.temperature_c.toFixed(1) + " °C");
  fact(metrics, "Load (1, 5, 15 min)", h.load.map(l => l.toFixed(2)).join(" · "));
  fact(metrics, "CPU usage", percent(h.cpu_percent));
  fact(metrics, "Kalinka CPU usage", percent(d.kalinka.cpu_percent));
  fact(metrics, "Kalinka memory", bytes(d.kalinka.memory));
  renderSoftware(d);
}

// Plugin packages, each with Remove, then what is in the server's environment without a package of its own.
function renderPlugins(d) {
  const list = byId("plugins");
  list.replaceChildren();
  const packages = d.packages.filter((p) => removable(p.name));
  const packaged = new Set(packages.map((p) => pluginName(p.name).replace(/_/g, "-")));
  for (const p of packages) {
    const row = byId("plugin-row").content.firstElementChild.cloneNode(true);
    row.querySelector("dt").textContent = pluginLabel(p.name);
    row.querySelector(".version").textContent = p.version;
    row.querySelector("button").addEventListener("click", () => confirmAction("remove_plugin", { package: p.name }, pluginLabel(p.name)));
    list.append(row);
  }
  const unpackaged = d.plugins.filter((p) => !packaged.has(pluginName(p.name).replace(/_/g, "-")));
  for (const p of unpackaged) fact(list, pluginLabel(p.name), p.version);
  byId("plugins-empty").hidden = list.children.length > 0;
  renderView();
}

async function refreshStatus() {
  try {
    status = await getJSON("/v1/status");
    byId("unreachable").hidden = true;
  } catch (_) {
    byId("unreachable").hidden = busy;
  }
  renderStatus();
}

function cardLabel(name) {
  const option = soundcard && soundcard.options.find((o) => o.name === name);
  return option ? option.label : name;
}

function soundcardChoice() {
  return byId("soundcard-select").value;
}

function soundcardChanged() {
  return soundcard != null && soundcardChoice() !== "" && soundcardChoice() !== soundcard.configured;
}

function soundcardHint(sc) {
  if (sc.configured && !sc.active) {
    return "No sound card came up for this choice. Check that the HAT sits firmly on the pins, or choose another.";
  }
  if (sc.suggested.length === 1 && sc.suggested[0] !== sc.configured) {
    return `This looks like a ${cardLabel(sc.suggested[0])}. Apply it to switch it on.`;
  }
  if (sc.suggested.length > 1 && !sc.active) {
    return "The chip on this HAT is used by several boards. The likely ones are listed first: choose yours.";
  }
  return "";
}

function option(card, detected) {
  const node = document.createElement("option");
  node.value = card.name;
  node.textContent = detected ? `${card.label} (detected)` : card.label;
  return node;
}

// The USB DAC this streamer plays through: the renderer's own choice, else the
// one plugged in. A chosen card that is gone could have been any kind.
function outputCard(sc) {
  const out = sc.output;
  const plugged = out ? sc.usb.find((card) => card.id === out.card_id) : sc.usb.length === 1 && !sc.active ? sc.usb[0] : null;
  if (plugged) return { name: out?.name || plugged.name, connected: true };
  return out && !out.present ? { name: out.name || "Sound card", connected: false } : null;
}

function hatFitted(sc) {
  if (sc.hat) return true;
  if (!sc.configured) return sc.active != null;
  const kind = sc.options.find((o) => o.name === sc.configured)?.kind;
  return kind !== "onboard" && kind !== "none";
}

function renderSoundcard(sc) {
  const previous = soundcard ? soundcardChoice() : "";
  soundcard = sc;
  const offered = sc.supported && info != null && info.actions.includes("set_soundcard");
  const audio = byId("sections").querySelector('[href="#audio"]');
  if (audio.hidden === offered) {
    audio.hidden = !offered;
    byId("audio-link").hidden = !offered;
    renderView();
  }
  if (!offered) return;
  const card = outputCard(sc);
  const cardState = card && `${card.name} · ${card.connected ? "Connected" : "Disconnected"}`;
  // The renderer can still name a HAT since swapped for the one fitted.
  const headline = card && (card.connected || !hatFitted(sc)) ? cardState : "";
  byId("hat-name").textContent = headline || sc.name || (sc.configured ? cardLabel(sc.configured) : "No HAT detected");
  const facts = byId("soundcard-facts");
  facts.replaceChildren();
  // Without an ID chip the bus names a DAC chip at most, which several boards carry.
  fact(facts, "Sound card", sc.name || (sc.suggested.length ? "A DAC HAT, model unknown" : "No HAT found"));
  const setUp = sc.configured_by === "hat" ? ", by its ID chip" : "";
  fact(facts, "Set up for", sc.configured ? cardLabel(sc.configured) + setUp : "Nothing chosen");
  fact(facts, "Playing through", cardState || (sc.active ? `${sc.active.name} · ${sc.active.pcm}` : ""));
  fact(facts, "USB", sc.usb.map((card) => `${card.name} · ${card.pcm}`).join(", "));
  const hint = byId("soundcard-hint");
  const warning = soundcardHint(sc);
  const automatic = sc.hat && sc.active && (!sc.configured || sc.configured_by === "hat") && sc.suggested.length === 0;
  hint.hidden = !warning && !automatic;
  hint.className = warning ? "notice notice-wait" : "notice notice-ok";
  hint.textContent = warning || "This HAT is ready to use. Kalinka read its settings from the ID chip.";

  // Rebuilt only when it changes: a rebuild closes the list on someone choosing from it.
  const list = JSON.stringify([sc.options.map((o) => o.name), sc.suggested]);
  if (list !== soundcardList) {
    soundcardList = list;
    fillSoundcardSelect(sc, previous);
  }
  renderStatus();
}

function fillSoundcardSelect(sc, previous) {
  const select = byId("soundcard-select");
  const groups = new Map();
  const detected = sc.options.filter((o) => sc.suggested.includes(o.name));
  if (detected.length) groups.set("Found on this streamer", detected.map((o) => option(o, true)));
  for (const o of sc.options) {
    const group = SOUNDCARD_GROUPS[o.kind] || o.vendor;
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(option(o, false));
  }
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "Choose a sound card…";
  placeholder.disabled = true;
  select.replaceChildren(placeholder);
  for (const [label, options] of groups) {
    const node = document.createElement("optgroup");
    node.label = label;
    node.append(...options);
    select.append(node);
  }
  const keep = [previous, sc.suggested[0], sc.configured].find((name) => name && sc.options.some((o) => o.name === name));
  select.value = keep || "";
}

async function refreshSoundcard() {
  try {
    renderSoundcard(await getJSON("/v1/soundcard"));
  } catch (_) {
    // An older supervisor has no sound card to report; the card stays hidden.
  }
}

function zoneLabel(zone) {
  return zone.replace(/_/g, " ");
}

// The browser's own zone is the likely choice for a streamer in the same home.
function browserTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch (_) {
    return "";
  }
}

function timezoneChoice() {
  return byId("timezone-select").value;
}

function timezoneChanged() {
  return status != null && timezoneChoice() !== "" && timezoneChoice() !== status.timezone;
}

function renderTimezone() {
  const link = byId("sections").querySelector('[href="#timezone"]');
  const available = timezoneList != null && status != null;
  if (link.hidden === available) {
    link.hidden = !available;
    renderView();
  }
  if (!available) return;
  const select = byId("timezone-select");
  if (select.options.length === 0) {
    fillTimezoneSelect(select);
  } else if (status.timezone && status.timezone !== timezoneShown && select.value === timezoneShown) {
    // A zone set elsewhere, such as in the app, must not leave Apply offering the old one back.
    showTimezone(select, status.timezone);
  }
  timezoneShown = status.timezone;
  const facts = byId("timezone-facts");
  facts.replaceChildren();
  fact(facts, "This streamer", status.timezone ? zoneLabel(status.timezone) : "Not known");
  if (browserTimezone() !== status.timezone) fact(facts, "This browser", zoneLabel(browserTimezone()));
  byId("timezone-apply").disabled = locked() || !timezoneChanged();
}

// Filled once: a refill closes the list on someone choosing from it.
function fillTimezoneSelect(select) {
  const current = status.timezone;
  const zones = current && !timezoneList.includes(current) ? [current, ...timezoneList] : timezoneList;
  select.replaceChildren(...zones.map(zoneOption));
  const browser = browserTimezone();
  select.value = current || (zones.includes(browser) ? browser : "UTC");
}

function showTimezone(select, zone) {
  if (![...select.options].some((o) => o.value === zone)) select.prepend(zoneOption(zone));
  select.value = zone;
}

function zoneOption(zone) {
  const node = document.createElement("option");
  node.value = zone;
  node.textContent = zoneLabel(zone);
  return node;
}

async function loadTimezones() {
  if (!info.actions.includes("set_timezone")) return;
  try {
    timezoneList = (await getJSON("/v1/timezones")).timezones;
  } catch (_) {
    // The card stays hidden until the page is loaded again.
  }
  renderTimezone();
}

async function refreshDashboard() {
  try {
    renderDashboard(await getJSON("/v1/dashboard"));
  } catch (_) {
    byId("freshness").textContent = "Unable to refresh measurements";
  }
}

function poll(refresh, ms) {
  const tick = async () => {
    if (!document.hidden) await refresh();
    setTimeout(tick, ms);
  };
  tick();
}

let toastTimer = 0;
function toast(message) {
  const el = byId("toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 6000);
}

function confirmAction(action, extra = {}, subject = "") {
  const a = ACTIONS[action];
  byId("confirm-tile").className = `tile big${a.danger ? " danger" : ""}`;
  byId("confirm-icon").setAttribute("href", `#${a.icon}`);
  const text = (value) => (typeof value === "function" ? value(subject) : value);
  byId("confirm-title").textContent = text(a.title);
  byId("confirm-body").textContent = text(a.body);
  const go = byId("confirm-go");
  go.textContent = a.go;
  go.onclick = () => {
    closeConfirm();
    start(action, extra);
  };
  byId("confirm").showModal();
  byId("confirm-cancel").focus();
}

function closeConfirm() {
  byId("confirm").close();
}

async function start(action, extra) {
  const before = status;
  const a = ACTIONS[action];
  if (a.during) showProgress(a.during);
  let result;
  try {
    result = await post(action, extra);
  } catch (e) {
    if (a.during) hideProgress();
    toast(e.message);
    return;
  }
  a.follow(before, result);
}

function showProgress({ title, body, log = false }) {
  busy = true;
  byId("progress-tile").className = "tile big working";
  byId("progress-icon").setAttribute("href", "#i-restart");
  byId("progress-title").textContent = title;
  byId("progress-body").textContent = body;
  const fill = byId("progress-fill");
  fill.className = "bar-fill indefinite";
  fill.style.width = "";
  byId("progress-restart").hidden = true;
  byId("progress-cleanup").hidden = true;
  byId("progress-log").textContent = "";
  byId("progress-log").hidden = !log;
  byId("progress").hidden = false;
  document.querySelector(".page").inert = true;
  document.querySelector(".bar").inert = true;
  byId("progress-dismiss").focus();
  renderStatus();
}

function finishProgress({ ok, title, body }) {
  byId("progress-tile").className = `tile big ${ok ? "done" : "danger"}`;
  byId("progress-icon").setAttribute("href", ok ? "#i-check" : "#i-alert");
  byId("progress-title").textContent = title;
  byId("progress-body").textContent = body;
  const fill = byId("progress-fill");
  fill.className = "bar-fill";
  fill.style.width = "100%";
}

function hideProgress() {
  flow++;
  busy = false;
  byId("progress").hidden = true;
  document.querySelector(".page").inert = false;
  document.querySelector(".bar").inert = false;
  refreshStatus();
}

function showLogText(text, fallback) {
  const pre = byId("progress-log");
  const content = text || fallback;
  if (pre.textContent === content) return;
  const following = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
  pre.textContent = content;
  if (following) pre.scrollTop = pre.scrollHeight;
}

async function followRestart() {
  const token = ++flow;
  showProgress({ title: "Restarting server", body: "Waiting for Kalinka's server to stop and start again…" });
  const started = Date.now();
  let wentDown = false;
  while (token === flow) {
    await sleep(1500);
    let s;
    try {
      s = await getJSON("/v1/status");
    } catch (_) {
      continue;
    }
    status = s;
    const elapsed = Date.now() - started;
    if (s.core !== "active") wentDown = true;
    if (s.core === "active" && (wentDown || elapsed > 10000)) {
      finishProgress({ ok: true, title: "Server restarted", body: "Kalinka's server is running again." });
      return;
    }
    if (s.core === "failed") {
      finishProgress({ ok: false, title: "The server did not start", body: "It stopped with an error. Restart it again, or reinstall Kalinka." });
      return;
    }
    if (elapsed > 180000) {
      finishProgress({ ok: false, title: "Still starting", body: "The server has not come back after three minutes. It may still be installing packages." });
      return;
    }
  }
}

// An accepted shutdown that systemd then refused clears pending while the supervisor still answers.
async function shutdownAbandoned() {
  try {
    status = await getJSON("/v1/status");
    return status.pending == null;
  } catch (_) {
    return false;
  }
}

async function followReboot() {
  const token = ++flow;
  showProgress({ title: "Restarting the streamer", body: "The player is shutting down. This page reconnects when it is back." });
  const started = Date.now();
  let wentDown = false;
  while (token === flow) {
    await sleep(2000);
    try {
      await getJSON("/info");
      if (wentDown) {
        finishProgress({ ok: true, title: "The streamer is back", body: "Reloading this page…" });
        await sleep(1200);
        location.reload();
        return;
      }
    } catch (_) {
      wentDown = true;
    }
    if (!wentDown && (await shutdownAbandoned())) {
      finishProgress({ ok: false, title: "The streamer did not restart", body: "systemd did not carry out the request. Try again." });
      return;
    }
    if (Date.now() - started > 300000) {
      finishProgress({ ok: false, title: "Not back yet", body: "The streamer has not answered for five minutes. Check that it has power and a network connection." });
      return;
    }
  }
}

function followSoundcard(_, result) {
  if (result.reboot) {
    followReboot();
    return;
  }
  finishProgress({ ok: true, title: "Sound card set up", body: "No restart was needed. If the app plays through another device, choose this one in the output's settings." });
  refreshSoundcard();
}

function followTimezone(_, result) {
  finishProgress({ ok: true, title: "Time zone set", body: `The streamer shows the time in ${zoneLabel(result.timezone)}.` });
  refreshStatus();
}

async function followPowerOff() {
  const token = ++flow;
  showProgress({ title: "Powering off", body: "The player is shutting down…" });
  const started = Date.now();
  while (token === flow) {
    await sleep(2000);
    try {
      await getJSON("/info");
    } catch (_) {
      finishProgress({ ok: true, title: "Powered off", body: "Once its lights stop blinking, the streamer can be unplugged. Plug it back in to start it again." });
      return;
    }
    if (await shutdownAbandoned()) {
      finishProgress({ ok: false, title: "The streamer did not power off", body: "systemd did not carry out the request. Try again." });
      return;
    }
    if (Date.now() - started > 120000) {
      finishProgress({ ok: false, title: "Still shutting down", body: "The streamer is still answering after two minutes. Give it a little longer before unplugging it." });
      return;
    }
  }
}

let savingSchedule = false;

let shownOSPackages = "";

function renderOSPackages(packages, links) {
  const key = JSON.stringify([packages, links]);
  if (shownOSPackages === key) return;
  shownOSPackages = key;
  byId("os-details").hidden = !packages.length;
  const list = byId("os-packages");
  list.replaceChildren();
  for (const pkg of packages) {
    const row = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = pkg.name;
    if (pkg.security) {
      const label = document.createElement("small");
      label.textContent = "Security";
      name.append(label);
    }
    const versions = document.createElement("code");
    const from = pkg.installed === "-" ? "New" : pkg.installed;
    versions.textContent = `${from} → ${pkg.candidate} (${pkg.arch})`;
    row.append(name, versions);
    list.append(row);
  }
  const changelogs = byId("os-changelogs");
  changelogs.replaceChildren();
  if (!links || !Object.keys(links).length) return;
  changelogs.append("Package changes");
  for (const [name, href] of Object.entries(links)) {
    const link = document.createElement("a");
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = name;
    changelogs.append(link);
  }
  if (Object.values(links).some(href => href.startsWith("https://tracker.debian.org/"))) {
    const hint = document.createElement("small");
    hint.textContent = "On Debian’s tracker, open the matching version to read the changes.";
    changelogs.append(hint);
  }
}

function renderOSUpdates() {
  const update = status?.os_update;
  const check = status?.os_check;
  const toggle = byId("os-nightly");
  toggle.disabled = savingSchedule || locked() || !update || !info?.actions.includes("set_os_updates");
  if (!update || !check) return;
  if (!savingSchedule) toggle.checked = update.automatic;
  renderCleanup(status.os_cleanup);
  const packages = check.packages || [];
  const count = packages.length;
  const security = packages.filter(p => p.security).length;
  let summary = "Check for available system updates.";
  if (update.state === "running") summary = "Installing updates…";
  else if (check.state === "running") summary = "Checking for updates…";
  else if (check.state === "failed") summary = "Check failed. Review the log and try again.";
  else if (count) {
    summary = `${count} update${count === 1 ? "" : "s"} available`;
    if (security) summary += ` · ${security} security update${security === 1 ? "" : "s"}`;
  } else if (check.packages) summary = "No updates available.";
  byId("os-available").textContent = summary;
  byId("os-checked").textContent = check.finished_at ? "Last checked" + finishedAt(check) : "";
  byId("os-check").className = count ? "button neutral" : "button accent";
  byId("os-check-log").hidden = check.state === "idle";
  byId("os-check-log").textContent = check.state === "running" ? "Show progress" : "Show check log";
  renderOSPackages(packages, check.changelogs);
  const labels = { running: "In progress", succeeded: "Completed", failed: "Stopped" };
  byId("os-last").hidden = update.state === "idle";
  byId("os-result").textContent = (labels[update.state] || "") + finishedAt(update);
  byId("os-log").textContent = update.state === "running" ? "Show progress" : "Show log";
}

function renderCleanup(cleanup) {
  const toggle = byId("cleanup-auto");
  toggle.disabled = savingSchedule || locked() || !cleanup || !info?.actions.includes("set_os_cleanup");
  if (!cleanup) return;
  if (!savingSchedule) toggle.checked = cleanup.automatic;
  let message = "Review unused dependencies and old kernels before removing them.";
  if (cleanup.state === "running") message = "Checking or removing unused packages…";
  else if (cleanup.pending) message = status.os_update.reboot_required
    ? "Automatic cleanup will run after the streamer restarts."
    : "Waiting for Kalinka to start before cleanup.";
  else if (status.os_update.reboot_required) message = "Restart the streamer before cleaning up packages.";
  else if (cleanup.state === "failed") message = "Cleanup stopped. Check the log for details.";
  else if (cleanup.packages) message = cleanup.packages.length
    ? `${cleanup.packages.length} unused package${cleanup.packages.length === 1 ? "" : "s"} found${finishedAt(cleanup)}.`
    : "No unused packages found" + finishedAt(cleanup) + ".";
  else if (cleanup.state === "succeeded") message = "Cleanup completed" + finishedAt(cleanup) + ".";
  byId("cleanup-result").textContent = message;
  byId("cleanup-log").hidden = cleanup.state === "idle";
  byId("cleanup-log").textContent = cleanup.state === "running" ? "Show progress" : "Show log";
}

function showCleanupLog() {
  const result = status.os_cleanup;
  if (result.state === "running") return followCleanup(status);
  const ok = result.state === "succeeded";
  showUnitLog("os-cleanup", ok ? "Package cleanup log" : "Package cleanup stopped", "APT output from the last review or cleanup.", ok);
}

async function followCleanup(before, request) {
  const token = ++flow;
  showProgress({
    title: request?.action === "preview_os_cleanup" ? "Checking unused packages" : "Package cleanup",
    body: "Checking dependencies and kernel versions. Keep the streamer powered on.",
    log: true,
  });
  const result = await followUnit(token, "os-cleanup", before.os_cleanup.finished_at, "Waiting for APT…", {
    ok: { title: "Cleanup complete", body: "See the APT log below." },
    failed: { title: "Cleanup stopped", body: "Review the APT log below before trying again." },
  });
  const cleanup = result?.os_cleanup;
  if (!cleanup?.packages) return;
  const count = cleanup.packages.length;
  finishProgress({
    ok: true,
    title: count ? `Review ${count} unused package${count === 1 ? "" : "s"}` : "No unused packages found",
    body: count ? "APT lists these packages as unused. Review the list before removing anything." : "Nothing to remove.",
  });
  if (!count) return;
  byId("progress-log").textContent = cleanup.packages.join("\n");
  byId("progress-log").scrollTop = 0;
  const button = byId("progress-cleanup");
  button.hidden = false;
  button.onclick = () => {
    hideProgress();
    confirmAction("cleanup_os", { plan_id: cleanup.plan_id });
  };
}

async function changeSchedule(event) {
  const toggle = event.currentTarget;
  const action = toggle.id === "cleanup-auto" ? "set_os_cleanup" : "set_os_updates";
  savingSchedule = true;
  renderOSUpdates();
  try {
    await post(action, { enabled: toggle.checked });
  } catch (e) {
    toast(e.message);
  }
  savingSchedule = false;
  await refreshStatus();
}

function showOSCheckLog() {
  const check = status.os_check;
  if (check.state === "running") return followOSCheck(status);
  const ok = check.state === "succeeded";
  showUnitLog("os-check", ok ? "System update check completed" : "System update check failed", "APT output from the last check.", ok);
}

async function followOSCheck(before) {
  const token = ++flow;
  showProgress({ title: "Checking for system updates", body: "Refreshing package lists and verifying the upgrade plan…", log: true });
  const result = await followUnit(token, "os-check", before.os_check.finished_at, "Waiting for APT…", {
    ok: { title: "Check completed", body: "See the available updates on the System updates page." },
    failed: { title: "Check failed", body: "Review the APT log before trying again." },
  });
  if (result?.os_check.state === "succeeded") hideProgress();
}

function showOSLog() {
  const update = status.os_update;
  if (update.state === "running") return followOSUpdate(status);
  const ok = update.state === "succeeded";
  showUnitLog("os-update", ok ? "System update completed" : "System update stopped", "APT output from the last run.", ok);
}

async function followOSUpdate(before) {
  const token = ++flow;
  showProgress({
    title: "Updating the operating system",
    body: "Keep the streamer powered on. You can close this window and check progress later.",
    log: true,
  });
  const result = await followUnit(token, "os-update", before.os_update.finished_at, "Waiting for APT…", {
    ok: { title: "System update completed", body: "See the APT log below for installed and held packages." },
    failed: { title: "System update stopped", body: "Check the APT log below before trying again." },
  });
  if (result?.os_update.state === "succeeded" && result.os_update.reboot_required) {
    byId("progress-body").textContent = result.os_update.restart_pending
      ? "The streamer will restart automatically."
      : "Restart the streamer now or later to finish applying updates.";
    byId("progress-restart").hidden = result.os_update.restart_pending;
  }
  refreshDashboard();
}

async function followReinstall(before) {
  const token = ++flow;
  const previous = (before || status || { reinstall: {} }).reinstall.finished_at;
  showProgress({
    title: "Reinstalling Kalinka",
    body: "Downloading and installing. This takes several minutes, and this page can stay open.",
    log: true,
  });
  await followUnit(token, "reinstall", previous, "Waiting for the installer to start…", {
    ok: { title: "Kalinka reinstalled", body: "The server is starting again with a fresh installation." },
    failed: { title: "The reinstall failed", body: "The installer's output is below." },
  });
}

// The accepted request names the package; a notice for a removal already under way names it from the status.
async function followRemoval(before, result) {
  const token = ++flow;
  const name = pluginName(result.package) || "the plugin";
  const previous = (before || status || { plugin_removal: {} }).plugin_removal.finished_at;
  showProgress({
    title: `Removing ${name}`,
    body: "The package is being removed, and the server starts again without it.",
    log: true,
  });
  await followUnit(token, "plugin-removal", previous, "Waiting for the removal to start…", {
    ok: { title: `${name} removed`, body: "The server is starting again without it." },
    failed: { title: `${name} was not removed`, body: "The output is below." },
  });
  refreshDashboard();
}

// Reading the log is cheap. A status request queries every maintenance unit over D-Bus.
async function followUnit(token, unit, previous, waiting, ends) {
  const field = unit.replace("-", "_");
  let seenRunning = false;
  let nextStatus = 0;
  while (token === flow) {
    try {
      let s;
      if (performance.now() >= nextStatus) {
        nextStatus = performance.now() + 2000;
        s = await getJSON("/v1/status");
        if (token !== flow) return;
      }
      const log = await getLog(unit);
      if (token !== flow) return;
      showLogText(log, waiting);
      if (s) {
        status = s;
        const r = s[field];
        if (r.state === "running") {
          seenRunning = true;
        } else if (r.state !== "idle" && (seenRunning || r.finished_at !== previous)) {
          finishProgress({ ok: r.state === "succeeded", ...(r.state === "succeeded" ? ends.ok : ends.failed) });
          return s;
        }
      }
    } catch (_) {
      // The supervisor itself may restart while packages install.
    }
    await sleep(document.hidden ? 2000 : 400);
  }
}

async function showUnitLog(unit, title, advice, ok = false) {
  const token = ++flow;
  showProgress({ title, body: "", log: true });
  finishProgress({ ok, title, body: advice });
  try {
    const log = await getLog(unit);
    if (token === flow) showLogText(log, "No output was recorded.");
  } catch (_) {
    if (token === flow) showLogText("", "The log could not be read.");
  }
}

function initBackups() {
  const dialog = byId("backup-dialog");
  const title = byId("backup-title");
  const error = byId("backup-status");
  const resume = byId("backup-resume");
  const full = byId("backup-full");
  const size = byId("backup-size");
  const warning = byId("backup-size-warning");
  const file = byId("backup-file");
  const noCopy = byId("backup-no-copy");
  const progress = byId("backup-progress-label");
  const meter = byId("backup-meter");
  let confirmation = "";
  let opener;

  function show(panel, heading, step) {
    error.hidden = true;
    title.textContent = heading;
    byId("backup-step").hidden = !step;
    byId("backup-step").textContent = step ? `Step ${step} of 2` : "";
    for (const section of dialog.querySelectorAll("[data-panel]")) {
      section.hidden = section.id !== "backup-" + panel;
    }
    byId("backup-create").hidden = panel !== "options";
    byId("backup-playback").hidden = panel !== "options";
    byId("backup-choose").hidden = panel !== "source";
    byId("backup-restore").hidden = panel !== "confirm";
    byId("backup-cancel").hidden = !["source", "confirm", "progress"].includes(panel);
    byId("backup-cancel").textContent = panel === "progress" ? "Hide progress" : "Cancel";
    byId("backup-close").setAttribute("aria-label", panel === "progress" ? "Hide progress" : "Close");
    byId("backup-done").hidden = panel !== "key-guide" && panel !== "result";
    byId("backup-body").scrollTop = 0;
    dialog.scrollTop = 0;
    if (dialog.open) title.focus();
    else resume.textContent = heading + " · View details";
  }

  function minimized(value) {
    resume.hidden = !value;
    byId("backup-help").disabled = value;
    document.querySelector(".backup-actions").hidden = value;
  }

  function open(event) {
    if (event.currentTarget !== resume) opener = event.currentTarget;
    minimized(false);
    dialog.showModal();
    title.focus();
  }

  function dismiss() {
    if (confirmation && !busy) {
      request("cancel");
      return;
    }
    // Downloads and restores can outlast the dialog. Keep their progress reachable.
    minimized(busy);
    dialog.close();
    if (busy) resume.focus();
  }

  function problem(text) {
    error.textContent = text;
    error.hidden = false;
    if (dialog.open) error.scrollIntoView({ block: "nearest" });
    else resume.textContent = "Backup or restore needs attention · View details";
  }

  function describeSize() {
    warning.hidden = !full.checked || !warning.textContent;
    byId("backup-estimate").hidden = !full.checked;
    byId("backup-art").hidden = full.checked;
    lockActions();
  }

  async function updateEstimate() {
    if (size.hasAttribute("aria-busy")) return;
    size.setAttribute("aria-busy", "true");
    size.textContent = "Checking the size of your library…";
    warning.textContent = "";
    describeSize();
    try {
      const estimate = await getJSON("/v1/backup/size");
      const amount = value => bytes(value).replace(" ", "\u00a0");
      const total = amount(estimate.files + estimate.artwork);
      size.textContent = `${total} before compression, including ${amount(estimate.artwork)} of artwork.`;
      if (estimate.artwork >= 512 * 1024 * 1024) {
        size.textContent = `Keep at least ${total} free on your computer or phone.`;
        warning.textContent = `The ${amount(estimate.artwork)} of artwork barely compresses, so the download may take a while.`;
      }
    } catch {
      size.textContent = "Size unavailable. Full recovery may be a large download.";
    } finally {
      size.removeAttribute("aria-busy");
      describeSize();
    }
  }

  async function followDownload(token) {
    while (true) {
      const response = await fetch("/v1/backup/progress?token=" + encodeURIComponent(token), {cache: "no-store"});
      const result = await response.json();
      if (!response.ok) {
        show("options", "Create a backup", 1);
        problem(result.detail?.message || "Download interrupted. Please try again.");
        return false;
      }
      if (result.done) return true;
      if (result.percent >= 0) {
        meter.value = result.percent;
        progress.textContent = result.percent === 100 ? "Checking the backup and restarting the server…"
          : `Compressing, encrypting and downloading… ${result.percent}%`;
        resume.textContent = `Downloading backup · ${result.percent}% · View progress`;
      }
      await sleep(600);
    }
  }

  function preview(result) {
    const b = result.backup;
    confirmation = result.token;
    noCopy.hidden = true;
    byId("backup-restore").textContent = "Restore backup";
    const settings = b.mode === "settings";
    byId("backup-type").textContent = settings ? "Settings only" : b.mode === "full" ? "Full recovery" : "Earlier backup without artwork";
    byId("backup-name").textContent = b.name;
    byId("backup-date").textContent = new Date(b.created).toLocaleString();
    byId("backup-version").textContent = b.version;
    byId("backup-replaces").textContent = settings
      ? "This replaces only server settings and saved passwords. Your library, playlists and artwork will stay as they are."
      : "This replaces settings, passwords, playlists, favourites, queue, library database, renderer preferences and DSP profiles. Missing items will be cleared. " +
        (b.mode === "full" ? `This also replaces saved artwork with ${b.images.toLocaleString()} files from the backup.` : "Your existing artwork will stay on the streamer.");
    show("confirm", "Review your backup", 2);
  }

  function failed(action, result, delay) {
    const code = result.detail?.code;
    if (action === "restore" && ["backup_no_copy", "too_soon", "busy", "upgrade_in_progress"].includes(code)) {
      show("confirm", "Review your backup", 2);
      if (code === "backup_no_copy") {
        noCopy.textContent = result.detail.message;
        noCopy.hidden = false;
        byId("backup-restore").textContent = "Restore without a safety copy";
        if (dialog.open) noCopy.scrollIntoView({block: "nearest"});
        return;
      }
    } else if (action === "create") {
      show("options", "Create a backup", 1);
    } else {
      confirmation = "";
      if (action === "previous" && code === "not_found") byId("backup-previous").hidden = true;
      show("source", "Restore a backup", 1);
    }
    problem(delay ? `The server just restarted. Try again in ${delay} seconds.`
      : result.detail?.message || "The backup request failed.");
  }

  async function request(action, archive) {
    if (busy) return;
    busy = true;
    renderStatus();
    const heading = {
      create: "Downloading backup",
      previous: "Downloading safety copy",
      verify: "Checking your backup",
      restore: "Restoring backup",
      cancel: "Cancelling restore",
    };
    const detail = {
      create: "Preparing your encrypted file…",
      previous: "Preparing your encrypted file…",
      verify: "Uploading and verifying the file with the key on this drive…",
      restore: "Keep the streamer powered on while Kalinka replaces the selected data.",
      cancel: "Discarding the uploaded file…",
    };
    meter.removeAttribute("value");
    progress.textContent = detail[action];
    show("progress", heading[action]);
    resume.textContent = heading[action] + " · View progress";
    try {
      const response = await fetch("/v1/backup/" + action, {
        method: "POST",
        headers: {
          "Content-Type": "application/octet-stream",
          "X-Kalinka-Backup": confirmation,
          "X-Kalinka-Without-Copy": action === "restore" && !noCopy.hidden ? "yes" : "no",
          "X-Kalinka-Backup-Mode": full.checked ? "full" : "settings",
          "X-Kalinka-Server": info.server_id || "",
        },
        body: archive,
      });
      const result = await response.json();
      if (!response.ok) {
        failed(action, result, Number(response.headers.get("Retry-After")));
        return;
      }
      if (action === "verify") {
        preview(result);
      } else if (action === "restore") {
        confirmation = "";
        if (result.saved) byId("backup-previous").hidden = false;
        byId("backup-result").textContent = result.saved
          ? "You have 24 hours to download the encrypted copy made before this restore. Open Restore to find it."
          : "The previous data was unreadable, so Kalinka could not save a copy of it.";
        show("result", "Backup restored");
      } else if (action === "cancel") {
        confirmation = "";
        minimized(false);
        dialog.close();
      } else {
        const link = document.createElement("a");
        link.href = "/v1/backup/download?token=" + encodeURIComponent(result.token);
        link.download = "";
        document.body.append(link);
        link.click();
        link.remove();
        if (action === "create" && !await followDownload(result.token)) return;
        show("key-guide", "Save your recovery key", action === "create" ? 2 : 0);
      }
    } catch {
      confirmation = "";
      show("result", "Connection interrupted");
      byId("backup-result").textContent = "Lost contact with Supervisor. Check the streamer before trying again.";
    } finally {
      busy = false;
      renderStatus();
      if (confirmation && dialog.open) byId("backup-cancel").focus({preventScroll: true});
    }
  }

  byId("backup-open-create").onclick = (event) => {
    full.checked = true;
    dialog.querySelector("#backup-options details").open = false;
    show("options", "Create a backup", 1);
    updateEstimate();
    open(event);
  };
  byId("backup-open-restore").onclick = (event) => {
    show("source", "Restore a backup", 1);
    open(event);
  };
  byId("backup-help").onclick = (event) => {
    show("key-guide", "Save your recovery key");
    open(event);
  };
  resume.onclick = open;
  dialog.onclose = () => {
    if (!dialog.open && resume.hidden) opener.focus({preventScroll: true});
  };
  dialog.oncancel = (event) => {
    event.preventDefault();
    dismiss();
  };
  byId("backup-close").onclick = dismiss;
  byId("backup-cancel").onclick = dismiss;
  byId("backup-done").onclick = dismiss;
  dialog.querySelector(".choices").onchange = describeSize;
  byId("backup-create").onclick = () => request("create");
  byId("backup-previous").onclick = () => request("previous");
  byId("backup-choose").onclick = () => file.click();
  file.onchange = () => {
    const archive = file.files[0];
    file.value = "";
    if (!archive) return;
    if (!archive.name.toLowerCase().endsWith(".kalinka")) {
      problem("Choose a .kalinka backup. Keep the recovery key on the boot drive.");
      return;
    }
    request("verify", archive);
  };
  byId("backup-restore").onclick = () => request("restore");
}

function init() {
  const fragment = new URLSearchParams(location.hash.slice(1));
  const confirmation = fragment.get("confirm_ipv4");
  // The player sends its user here to keep a change, and back once it is kept.
  const thenPlayer = fragment.get("then") === "player";
  if (confirmation) history.replaceState(null, "", `${location.pathname}#network`);
  initNavigation();
  initAddresses();
  if (byId("backups")) initBackups();
  for (const button of document.querySelectorAll("[data-action]")) {
    button.addEventListener("click", () => {
      if (button.closest("#power")) {
        byId("power").open = false;
        byId("power").querySelector("summary").focus();
      }
      if (["check_os_updates", "preview_os_cleanup"].includes(button.dataset.action)) start(button.dataset.action);
      else if (button.dataset.action === "update_os") confirmAction("update_os", { plan_id: status.os_check.plan_id });
      else confirmAction(button.dataset.action);
    });
  }
  byId("os-check-log").addEventListener("click", showOSCheckLog);
  byId("os-log").addEventListener("click", showOSLog);
  byId("os-nightly").addEventListener("change", changeSchedule);
  byId("cleanup-auto").addEventListener("change", changeSchedule);
  byId("cleanup-log").addEventListener("click", showCleanupLog);
  byId("wifi-enable").addEventListener("change", changeWiFi);
  byId("soundcard-select").addEventListener("change", renderStatus);
  byId("soundcard-apply").addEventListener("click", () =>
    confirmAction("set_soundcard", { soundcard: soundcardChoice() }, cardLabel(soundcardChoice())));
  byId("timezone-select").addEventListener("change", renderTimezone);
  byId("timezone-apply").addEventListener("click", () =>
    confirmAction("set_timezone", { timezone: timezoneChoice() }, zoneLabel(timezoneChoice())));
  byId("confirm-cancel").addEventListener("click", closeConfirm);
  const dialog = byId("confirm");
  dialog.addEventListener("click", (e) => {
    if (e.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) dialog.close();
  });
  byId("progress-restart").addEventListener("click", () => {
    hideProgress();
    confirmAction("reboot");
  });
  byId("progress-dismiss").addEventListener("click", hideProgress);
  getJSON("/info")
    .then((i) => {
      info = i;
      byId("foot").textContent = `Kalinka Supervisor ${i.version}`;
      renderView();
      renderStatus();
      poll(refreshSoundcard, 5000);
      loadTimezones();
      if (i.actions.includes("set_ipv4")) poll(refreshAddresses, 15000);
      if (confirmation) confirmAddress(confirmation, thenPlayer);
    })
    .catch(() => {
      byId("unreachable").hidden = false;
    });
  poll(refreshStatus, 3000);
  poll(refreshNetwork, 15000);
  poll(refreshDashboard, 5000);
}

init();
