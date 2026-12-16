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
  "kalinka-supervisor.service": "Supervisor",
  "kalinka-upgrade.service": "Upgrade",
  "kalinka-renderer-upgrade.service": "Renderer upgrade",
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

async function enableWiFi() {
  const button = byId("wifi-enable");
  const message = byId("wifi-enable-status");
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  message.textContent = "Enabling Wi-Fi…";
  try {
    const response = await fetch("/v1/setup", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Kalinka-Setup-Client": "supervisor-dashboard" },
      body: JSON.stringify({ v: 1, op: "enable_wifi" }),
    });
    const result = await response.json();
    if (!response.ok) {
      const reasons = {
        radio_hard_blocked: "Wi-Fi is disabled by a hardware switch. Turn that switch on and try again.",
        busy: "Network setup is busy. Wait for it to finish and try again.",
      };
      message.textContent = reasons[result.error] || "Wi-Fi could not be enabled. Check that the adapter is available and try again.";
      return;
    }
    message.textContent = button.dataset.simulated === "true"
      ? "Wi-Fi enabling simulated successfully. No radio was changed."
      : "Wi-Fi is enabled. You can now open network setup.";
  } catch (_) {
    message.textContent = "The supervisor could not be reached. Check your connection and try again.";
  } finally {
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
}

async function getLog(unit) {
  const response = await fetch(`/v1/${unit}/log`, { cache: "no-store" });
  return response.ok ? response.text() : "";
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
  } else if (s.upgrading) {
    list.append(notice("wait", "Packages are being installed. The controls wait until that finishes."));
  }
  if (s.reinstall.state === "failed") {
    list.append(notice("error", `The last reinstall failed${finishedAt(s.reinstall)}.`, { label: "Show log", onClick: () => showFailedLog("reinstall", "The last reinstall failed", "Reinstall again once the cause is fixed.") }));
  }
  if (removal.state === "failed") {
    list.append(notice("error", `Removing ${removing} failed${finishedAt(removal)}.`, { label: "Show log", onClick: () => showFailedLog("plugin-removal", "The plugin was not removed", "Try again once the cause is fixed.") }));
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
  byId("core-pill").className = `pill ${serverInstalled() ? look : "off"}`;
  byId("core-label").textContent = !serverInstalled() ? "Renderer only"
    : status ? `Server ${label.toLowerCase()}` : "Checking the server…";
  const open = byId("open-core");
  open.hidden = !serverInstalled() || !status || status.core !== "active";
  if (status) open.href = `${location.protocol}//${location.hostname}:${status.core_port}/`;
  renderNotices();
  lockActions();
  byId("soundcard-apply").disabled = locked() || !soundcardChanged();
  renderTimezone();
}

function locked() {
  return !status || status.upgrading || status.pending != null || busy;
}

// Every control waits while something privileged runs, and stays off when this streamer does not offer it.
function lockActions() {
  for (const button of document.querySelectorAll("[data-backup-action]")) {
    const estimating = button.id === "backup-create" && byId("backup-full").checked && byId("backup-size").hasAttribute("aria-busy");
    button.disabled = locked() || !info || estimating;
  }
  for (const button of document.querySelectorAll("[data-action]")) {
    const offered = info && info.actions.includes(button.dataset.action);
    button.disabled = locked() || !offered;
    const row = button.closest(".action");
    if (row) row.hidden = info != null && !offered;
  }
}

function fact(list, label, value) {
  if (value == null || value === "") return;
  const node = byId("fact").content.firstElementChild.cloneNode(true);
  node.querySelector("dt").textContent = label;
  node.querySelector("dd").textContent = value;
  list.append(node);
}

function meter(id, used, total) {
  const known = total > 0;
  byId(`${id}-text`).textContent = known ? `${bytes(used)} of ${bytes(total)}` : "–";
  byId(`${id}-fill`).style.width = known ? `${Math.min(100, (used / total) * 100)}%` : "0";
}

function versions(id, items, label) {
  const list = byId(id);
  list.replaceChildren();
  for (const item of items) fact(list, label(item.name), item.version);
  byId(`${id}-empty`).hidden = items.length > 0;
}

function heroLine(d) {
  const parts = [];
  const server = d.packages.find((p) => p.name === "kalinka-server");
  if (server) parts.push(`Kalinka ${server.version}`);
  if (d.host.dietpi) parts.push(`DietPi ${d.host.dietpi}`);
  else if (d.host.os) parts.push(d.host.os);
  if (d.host.uptime_seconds) parts.push(`up ${duration(d.host.uptime_seconds)}`);
  return parts.join(" · ");
}

function renderDashboard(d) {
  const h = d.host;
  byId("hero-title").textContent = h.hostname || "Kalinka";
  byId("hero-sub").textContent = heroLine(d);
  byId("bar-host").textContent = h.hostname || "";
  byId("fig-memory").textContent = bytes(d.kalinka.memory);
  byId("fig-cpu").textContent = percent(d.kalinka.cpu_percent);
  byId("fig-host-cpu").textContent = percent(h.cpu_percent);

  const rows = byId("services");
  rows.replaceChildren();
  for (const svc of d.services) {
    const row = byId("service-row").content.firstElementChild.cloneNode(true);
    const name = row.querySelector(".service-name");
    name.textContent = unitName(svc.unit);
    name.title = svc.unit;
    const [label, look] = stateLook(svc.state);
    const chip = row.querySelector(".chip");
    chip.textContent = label;
    chip.className = `chip ${look}`;
    row.querySelector(".mem").textContent = bytes(svc.memory);
    row.querySelector(".cpu").textContent = percent(svc.cpu_percent);
    rows.append(row);
  }

  const host = byId("host");
  host.replaceChildren();
  fact(host, "Name", h.hostname);
  fact(host, "Model", h.model);
  fact(host, "System", h.dietpi ? `DietPi ${h.dietpi} · ${h.os}` : h.os);
  fact(host, "Kernel", h.kernel);
  fact(host, "Up for", h.uptime_seconds ? duration(h.uptime_seconds) : "");
  fact(host, "Load", h.load.map((l) => l.toFixed(2)).join("  "));
  fact(host, "Processors", h.cpus ? String(h.cpus) : "");
  fact(host, "Temperature", h.temperature_c == null ? "" : `${h.temperature_c.toFixed(1)} °C`);
  fact(host, "Nearby setup", status ? setupFact(status) : "");
  meter("mem", h.memory_total - h.memory_available, h.memory_total);
  meter("disk", h.disk_total - h.disk_free, h.disk_total);

  versions("packages", d.packages, (name) => name);
  renderPlugins(d);
  byId("python").textContent = d.python ? `Python ${d.python} in the server's environment` : "";
}

// Plugin packages, each with Remove, then what is in the server's environment without a package of its own.
function renderPlugins(d) {
  const list = byId("plugins");
  list.replaceChildren();
  const packages = d.packages.filter((p) => removable(p.name));
  const packaged = new Set(packages.map((p) => pluginName(p.name).replace(/_/g, "-")));
  for (const p of packages) {
    const row = byId("plugin-row").content.firstElementChild.cloneNode(true);
    row.querySelector("dt").textContent = pluginName(p.name);
    row.querySelector(".version").textContent = p.version;
    row.querySelector("button").addEventListener("click", () => confirmAction("remove_plugin", { package: p.name }, pluginName(p.name)));
    list.append(row);
  }
  const unpackaged = d.plugins.filter((p) => !packaged.has(pluginName(p.name).replace(/_/g, "-")));
  for (const p of unpackaged) fact(list, pluginName(p.name), p.version);
  byId("plugins-empty").hidden = list.children.length > 0;
  lockActions();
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
  if (sc.hat && sc.active && (!sc.configured || sc.configured_by === "hat") && sc.suggested.length === 0) {
    return "This HAT set itself up from its ID chip. Nothing needs choosing.";
  }
  return "";
}

function option(card, detected) {
  const node = document.createElement("option");
  node.value = card.name;
  node.textContent = detected ? `${card.label} (detected)` : card.label;
  return node;
}

function renderSoundcard(sc) {
  const previous = soundcard ? soundcardChoice() : "";
  soundcard = sc;
  const offered = sc.supported && info != null && info.actions.includes("set_soundcard");
  byId("soundcard").hidden = !offered;
  if (!offered) return;
  const facts = byId("soundcard-facts");
  facts.replaceChildren();
  // Without an ID chip the bus names a DAC chip at most, which several boards carry.
  fact(facts, "Sound card", sc.name || (sc.suggested.length ? "A DAC HAT, model unknown" : "No HAT found"));
  const setUp = sc.configured_by === "hat" ? ", by its ID chip" : "";
  fact(facts, "Set up for", sc.configured ? cardLabel(sc.configured) + setUp : "Nothing chosen");
  fact(facts, "Playing through", sc.active ? `${sc.active.name} · ${sc.active.pcm}` : "");
  fact(facts, "USB", sc.usb.map((card) => `${card.name} · ${card.pcm}`).join(", "));
  const hint = soundcardHint(sc);
  byId("soundcard-hint").hidden = hint === "";
  byId("soundcard-hint").textContent = hint;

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
  const card = byId("timezone");
  card.hidden = timezoneList == null || status == null;
  if (card.hidden) return;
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
  fact(facts, "This device", zoneLabel(browserTimezone()));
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
    // The status poll reports an unreachable supervisor.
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
  byId("confirm").hidden = false;
  byId("confirm-cancel").focus();
}

function closeConfirm() {
  byId("confirm").hidden = true;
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
  byId("progress-log").hidden = !log;
  byId("progress").hidden = false;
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
  refreshStatus();
}

function showLogText(text, fallback) {
  const pre = byId("progress-log");
  const following = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
  pre.textContent = text || fallback;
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

// Polls until the unit's outcome changes from what it was before the action, showing its log meanwhile.
async function followUnit(token, unit, previous, waiting, ends) {
  const field = unit.replace("-", "_");
  let seenRunning = false;
  while (token === flow) {
    try {
      const [s, log] = await Promise.all([getJSON("/v1/status"), getLog(unit)]);
      if (token !== flow) return;
      status = s;
      showLogText(log, waiting);
      const r = s[field];
      if (r.state === "running") {
        seenRunning = true;
      } else if (r.state !== "idle" && (seenRunning || r.finished_at !== previous)) {
        finishProgress({ ok: r.state === "succeeded", ...(r.state === "succeeded" ? ends.ok : ends.failed) });
        return;
      }
    } catch (_) {
      // The supervisor itself may restart while packages install.
    }
    await sleep(2000);
  }
}

async function showFailedLog(unit, title, advice) {
  ++flow;
  showProgress({ title, body: "", log: true });
  finishProgress({ ok: false, title, body: `Its output is below. ${advice}` });
  try {
    showLogText(await getLog(unit), "No output was recorded.");
  } catch (_) {
    showLogText("", "The log could not be read.");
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
      size.textContent = `${total} before compression · ${amount(estimate.artwork)} of artwork`;
      if (estimate.artwork >= 512 * 1024 * 1024) {
        warning.textContent = `Artwork takes up ${amount(estimate.artwork)} and barely compresses. Allow extra time and at least ${total} of free space on your computer or phone.`;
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
  dialog.querySelector(".backup-scopes").onchange = describeSize;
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
  if (byId("backups")) initBackups();
  for (const button of document.querySelectorAll(".actions [data-action]")) {
    button.addEventListener("click", () => confirmAction(button.dataset.action));
  }
  byId("wifi-enable").addEventListener("click", enableWiFi);
  byId("soundcard-select").addEventListener("change", renderStatus);
  byId("soundcard-apply").addEventListener("click", () =>
    confirmAction("set_soundcard", { soundcard: soundcardChoice() }, cardLabel(soundcardChoice())));
  byId("timezone-select").addEventListener("change", renderTimezone);
  byId("timezone-apply").addEventListener("click", () =>
    confirmAction("set_timezone", { timezone: timezoneChoice() }, zoneLabel(timezoneChoice())));
  byId("confirm-cancel").addEventListener("click", closeConfirm);
  byId("confirm").addEventListener("click", (e) => {
    if (e.target === byId("confirm")) closeConfirm();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeConfirm();
  });
  byId("progress-dismiss").addEventListener("click", hideProgress);
  getJSON("/info")
    .then((i) => {
      info = i;
      byId("foot").textContent = `Kalinka Supervisor ${i.version} · control protocol ${i.protocol}`;
      renderStatus();
      poll(refreshSoundcard, 15000);
      loadTimezones();
    })
    .catch(() => {
      byId("unreachable").hidden = false;
    });
  poll(refreshStatus, 3000);
  poll(refreshDashboard, 5000);
}

init();
