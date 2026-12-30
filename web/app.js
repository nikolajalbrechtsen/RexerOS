// RexerOS dashboard. All text reaches the page through text nodes, never as HTML.
const root = document.getElementById("app");
const S = { data: null, images: null, storage: null, apps: null, network: null, system: null, backups: null, firewall: null, users: null, servers: null, node: sessionStorage.getItem("node") || "", home: sessionStorage.getItem("home") || "", tab: {}, search: "", seen: new Map() };
let closeConsole = null;

// --- helpers -------------------------------------------------------------
function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "value" || key === "checked") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
  return el;
}
function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", `/static/icons.svg${new URL(import.meta.url).search}#${name}`); // as new as this file
  svg.append(use);
  return svg;
}
const button = (label, ico, onclick, cls = "") => h("button", { type: "button", class: cls, onclick }, ico && icon(ico), label);
function bytes(n) {
  if (!n) return "0 GB";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let u = 0;
  while (n >= 1024 && u < 4) { n /= 1024; u++; }
  return `${n >= 100 || u < 3 ? Math.round(n) : n.toFixed(1)} ${units[u]}`;
}
function ago(seconds) {
  const d = Math.floor(seconds / 86400), hr = Math.floor(seconds / 3600) % 24, m = Math.floor(seconds / 60) % 60;
  return d ? `${d} d ${hr} h` : hr ? `${hr} h ${m} min` : `${m} min`;
}
function toast(text, bad = false) {
  const el = h("div", { class: bad ? "toast err" : "toast" }, text);
  document.getElementById("toasts").append(el);
  setTimeout(() => el.remove(), bad ? 9000 : 4500);
}
// Requests about guests go to the server being looked at; sessions and the cluster belong to the one signed in to.
const address = (path) => (S.node && !/^\/(login|logout|account|cluster)\b/.test(path) ? `/api/nodes/${S.node}${path}` : `/api${path}`);
function lookAt(node, hash) {
  if (node === S.home) node = "";
  if (hash) history.replaceState(null, "", hash);
  if (node !== S.node) {
    closeConsole?.();
    closeShell();
    S.node = node;
    document.getElementById("where")?.removeAttribute("data-sign");
    drawn = ""; // draw everything again, also the chooser
    sessionStorage.setItem("node", node);
    Object.assign(S, { images: null, storage: null, apps: null, network: null, system: null, backups: null, firewall: null, users: null, tab: {}, search: "", seen: new Map() });
  }
  return refresh(true);
}
async function api(method, path, body) {
  const options = { method, headers: { "X-RexerOS": "1" } };
  if (body !== undefined) { options.body = JSON.stringify(body); options.headers["Content-Type"] = "application/json"; }
  let reply;
  try { reply = await fetch(address(path), options); } catch { throw new Error("The server is not answering."); }
  const data = await reply.json().catch(() => ({}));
  if (reply.status === 401 && path !== "/login") { S.data = null; login(); }
  if (!reply.ok) throw Object.assign(new Error(data.error || `Request failed (${reply.status}).`), { needCode: data.need_code, status: reply.status });
  return data;
}
async function attempt(work, message) {
  try { const result = await work(); if (message) toast(message); await refresh(); return result ?? true; }
  catch (err) { toast(err.message, true); return false; }
}
const can = (role) => ["viewer", "operator", "admin"].indexOf(S.data?.role) >= ["viewer", "operator", "admin"].indexOf(role);
const when = (seconds) => new Date(seconds * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
const storageSelect = (name = "storage") => select(name, S.data.storages.map((n) => [n, n === "local" ? "local (system disk)" : `${n} (ZFS)`]), "local");
const table = (heads, rows) => h("div", { class: "scroll" }, h("table", {}, heads && h("thead", {}, h("tr", {}, heads.map((t) => h("th", {}, t)))),
  h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((c) => h("td", {}, c)))))));
const FOLLOW = "Started. Follow it under Dashboard.";
const page = () => location.hash.slice(2).split("/");
const status = (s) => h("span", { class: s === "running" ? "ok" : s === "partial" || s === "paused" ? "warn" : "dim" },
  { running: "Running", stopped: "Stopped", paused: "Paused", partial: "Partly running", unknown: "Unknown" }[s]);

// --- dialogs -------------------------------------------------------------
function dialog(title, content, submit, label = "Save", cls = "main") {
  const error = h("p", { class: "err", role: "alert" });
  const ok = submit && h("button", { type: "submit", class: cls }, label);
  const form = h("form", {
    onsubmit: async (event) => {
      event.preventDefault();
      if (!submit) return;
      ok.disabled = true; error.textContent = "";
      try { await submit(form); box.close(); await refresh(); } catch (err) { error.textContent = err.message; }
      ok.disabled = false;
    },
  }, h("h2", {}, title), content, error, h("div", { class: "actions" }, button(submit ? "Cancel" : "Close", null, () => box.close()), ok));
  const box = h("dialog", { "aria-label": title, onclose: () => box.remove() }, form);
  document.body.append(box);
  box.showModal();
  return box;
}
const field = (label, control, wide) => h("label", { class: wide ? "wide" : null }, label, control);
const text = (name, value = "", extra = {}) => h("input", { name, value, required: true, autocomplete: "off", ...extra });
const number = (name, value, min, max) => h("input", { name, type: "number", value, min, max, required: true });
const tick = (name, label, checked) => h("label", { class: "tick wide" }, h("input", { type: "checkbox", name, checked }), label);
const select = (name, options, value, extra = {}) => h("select", { name, ...extra },
  options.map(([v, l]) => h("option", { value: v, selected: v === value }, l)));
const confirmBox = (title, message, label, work) => dialog(title, h("p", { class: "dim", style: "margin:14px 0" }, message), work, label, "bad");

const cpuSelect = (value) => select("cpu_type", [["host", "Same as this server (fastest)"], ["portable", "Portable (moves between different processors while running)"]], value);
async function createVM() {
  let isos;
  try { isos = (await api("GET", "/storage")).isos; } catch (err) { return toast(err.message, true); }
  const firmware = select("firmware", [["bios", "BIOS"], ["uefi", "UEFI"]], "bios");
  const os = select("os", [["linux", "Linux"], ["windows", "Windows"], ["other", "Other"]], "linux", {
    onchange: () => { firmware.value = os.value === "windows" ? "uefi" : "bios"; },
  });
  dialog("Create virtual machine", h("div", { class: "form" },
    field("Name", text("name", "", { maxlength: 63, placeholder: "my-server" }), true),
    field("Installation image", select("iso", [["", isos.length ? "None" : "None. Add one under Storage"], ...isos.map((i) => [i.name, i.name])]), true),
    field("System type", os), field("Firmware", firmware),
    field("CPU cores", number("cores", 2, 1, 128)), field("Memory (MB)", number("memory", 2048, 128, 4194304)),
    field("Disk size (GB)", number("disk", 32, 1, 65536)), field("Storage", storageSelect()), S.data.cluster && field("Processor type", cpuSelect("host"), true),
    tick("autostart", "Start with server"), tick("start", "Start now", true)),
  async (f) => {
    const e = f.elements;
    const made = await api("POST", "/vms", {
      name: e.name.value, iso: e.iso.value, os: e.os.value, firmware: e.firmware.value,
      cores: +e.cores.value, memory: +e.memory.value, disk: +e.disk.value, storage: e.storage.value,
      autostart: e.autostart.checked, start: e.start.checked, cpu_type: e.cpu_type?.value || "host",
    });
    location.hash = `#/vms/${made.id}`;
  }, "Create");
}

async function createContainer() {
  try { S.images ||= await api("GET", "/containers/images"); } catch (err) { return toast(err.message, true); }
  const release = h("select", { name: "release" });
  const fill = () => release.replaceChildren(...(S.images[distro.value] || []).map((r) => h("option", { value: r }, r)));
  const distro = select("distro", Object.keys(S.images).map((d) => [d, d]), "debian", { onchange: fill });
  fill();
  dialog("Create container", h("div", { class: "form" },
    field("Name", text("name", "", { maxlength: 63, placeholder: "web-proxy" }), true),
    field("System", distro), field("Release", release),
    field("CPU cores", number("cores", 1, 1, 128)), field("Memory (MB)", number("memory", 512, 64, 4194304)),
    tick("autostart", "Start with server"), tick("start", "Start when ready", true)),
  async (f) => {
    const e = f.elements;
    await api("POST", "/containers", {
      name: e.name.value, distro: e.distro.value, release: e.release.value,
      cores: +e.cores.value, memory: +e.memory.value, autostart: e.autostart.checked, start: e.start.checked,
    });
    toast("Creating the container. Follow it under Dashboard.");
  }, "Create");
}

async function editGuest(g) {
  const vm = g.kind === "vm";
  let isos = [];
  if (vm) try { isos = (await api("GET", "/storage")).isos; } catch (err) { return toast(err.message, true); }
  dialog(`Edit ${g.name}`, h("div", { class: "form" },
    field("Name", text("name", g.name, { maxlength: 63 }), true),
    field("CPU cores", number("cores", g.cores, 1, 128)),
    field("Memory (MB)", number("memory", Math.round(g.memory / 1048576), 64, 4194304)),
    vm && field("Disc in drive", select("iso", [["", "Empty"], ...isos.map((i) => [i.name, i.name])], g.iso || ""), true),
    vm && field("Processor type", cpuSelect(g.cpu_type || "host"), true),
    tick("autostart", "Start with server", g.autostart),
    vm && g.status !== "stopped" && h("p", { class: "dim wide" }, "Shut the VM down to change CPU, memory or processor type.")),
  async (f) => {
    const e = f.elements;
    const body = { name: e.name.value, cores: +e.cores.value, memory: +e.memory.value, autostart: e.autostart.checked };
    if (vm) Object.assign(body, { iso: e.iso.value, cpu_type: e.cpu_type.value });
    await api("PATCH", `/${vm ? "vms" : "containers"}/${g.id}`, body);
    toast("Saved");
  });
}

function moveGuest(g) {
  const vm = g.kind === "vm", on = g.status !== "stopped";
  const others = S.data.cluster.members.filter((m) => !m.me);
  const ready = others.filter((m) => m.online);
  if (!ready.length) return toast("The other servers are not answering.", true);
  const storage = h("select", { name: "storage" });
  const fill = () => storage.replaceChildren(...(ready.find((m) => m.id === node.value).storages || ["local"]).map((n) => h("option", { value: n }, n === "local" ? "local (system disk)" : n)));
  const node = select("node", ready.map((m) => [m.id, m.name]), ready[0].id, { onchange: fill });
  fill();
  dialog(`Move ${g.name}`, h("div", { class: "form" }, field("To server", node, !vm), vm && field("Storage", storage),
    vm && g.status === "running" && field("How", select("mode", [["live", "While it runs"], ["off", "Shut down, move, start again"]], "live"), true),
    h("p", { class: "dim wide" }, vm ? "Its disk, settings, firewall rules and network card address go along. Backups stay on this server."
      : `Its files, snapshots, settings and firewall rules go along. Backups stay on this server.${on ? " It is off during the move and starts again on the other server." : ""}`)),
  async (f) => {
    await api("POST", `/${vm ? "vms" : "containers"}/${g.id}/move`, { node: node.value, mode: f.elements.mode?.value || "off", storage: vm ? storage.value : "local" });
    toast(FOLLOW);
  }, "Move");
}

// --- consoles ------------------------------------------------------------
function openConsole(title, start) {
  closeConsole?.();
  const screen = h("div", { class: "screen" });
  const tools = h("div", { class: "row" });
  const note = h("span", { class: "dim grow" }, "Connecting");
  const view = h("div", { class: "console" }, h("header", {}, icon("terminal-2"), h("strong", {}, title), note, tools,
    button("Close", "x", () => closeConsole())), screen);
  document.body.append(view);
  let stop = null;
  closeConsole = () => { closeConsole = null; view.remove(); stop?.(); };
  start(screen, note, tools).then((fn) => { stop = fn; if (!view.isConnected) fn(); })
    .catch((err) => { note.textContent = err.message; });
}
const wsURL = (path) => `${location.protocol === "http:" ? "ws" : "wss"}://${location.host}${address(`/ws/${path}`)}`;
function vmConsole(g) {
  openConsole(g.name, async (screen, note, tools) => {
    const { default: RFB } = await import("/novnc/core/rfb.js");
    const rfb = new RFB(screen, wsURL(`vnc/${g.id}`));
    rfb.scaleViewport = true;
    rfb.addEventListener("connect", () => { note.textContent = "Connected"; rfb.focus(); });
    rfb.addEventListener("disconnect", () => { note.textContent = "Disconnected. The VM may be off."; });
    tools.append(button("Ctrl+Alt+Del", "keyboard", () => rfb.sendCtrlAltDel()));
    return () => rfb.disconnect();
  });
}
// A text terminal in this element. Returns how to end it.
function connect(screen, path, say, ended) {
  const term = new Terminal({ cursorBlink: true, fontSize: 14, fontFamily: "ui-monospace, Consolas, monospace",
    theme: { background: "#000000", foreground: "#e6f2ea", cursor: "#3ddc84", green: "#3ddc84" } });
  term.open(screen);
  // Leave these keys to the browser: Ctrl+C copies when text is selected, and Ctrl+V pastes.
  term.attachCustomKeyEventHandler((e) => !(e.ctrlKey && !e.altKey && !e.shiftKey && (e.code === "KeyV" || (e.code === "KeyC" && term.hasSelection()))));
  const ws = new WebSocket(wsURL(path));
  ws.binaryType = "arraybuffer";
  const fitter = new FitAddon.FitAddon();
  term.loadAddon(fitter);
  const fit = () => {
    if (!screen.offsetWidth) return; // not on the page now
    fitter.fit();
    if (ws.readyState === 1) ws.send(JSON.stringify({ rows: term.rows, cols: term.cols }));
  };
  const encoder = new TextEncoder();
  let opened = false;
  ws.onopen = () => { opened = true; say("Connected"); fit(); term.focus(); };
  ws.onmessage = (event) => term.write(new Uint8Array(event.data));
  ws.onclose = () => { say(opened ? "Session ended" : "Could not connect"); ended?.(); };
  term.onData((data) => { if (ws.readyState === 1) ws.send(encoder.encode(data)); });
  const sizes = new ResizeObserver(fit);
  sizes.observe(screen);
  return { focus: () => term.focus(), stop: () => { ws.onclose = null; sizes.disconnect(); ws.close(); term.dispose(); } };
}
function textConsole(title, path) {
  openConsole(title, async (screen, note) => connect(screen, path, (text) => { note.textContent = text; }).stop);
}

// The Terminal page. Its session stays open while other pages are shown.
let shell = null;
function closeShell() { shell?.stop(); shell = null; }
function openShell() {
  closeShell();
  const screen = h("div", { class: "screen" }), note = h("span", { class: "dim grow", role: "status" }, "Connecting");
  const again = button("New session", "refresh", () => { openShell(); showShell(); });
  shell = { view: h("div", { class: "term" }, h("div", { class: "row" }, note, again), screen), stop: () => {} };
  const mine = shell;
  // The terminal measures its letters, so it must be on the page before it starts.
  mine.start = () => {
    mine.start = null;
    const live = connect(screen, "shell", (text) => { note.textContent = text; });
    mine.stop = live.stop;
    mine.focus = live.focus;
  };
}
function showShell() {
  const place = document.getElementById("terminal");
  if (!place) return;
  if (!shell) openShell();
  if (shell.view.parentNode !== place) place.replaceChildren(shell.view);
  if (shell.start) shell.start(); else shell.focus?.();
}
function terminalPage() {
  const name = S.data.node.hostname;
  if (!can("admin")) return [h("h1", {}, "Terminal"), h("p", { class: "dim" }, "Only administrators can use the terminal.")];
  return [h("h1", {}, "Terminal"), h("p", { class: "dim" }, `You are root on ${name}. Commands run on the server itself.`), h("div", { id: "terminal" })];
}

// --- pages ---------------------------------------------------------------
function meter(label, percent, big, small) {
  const value = Math.max(0, Math.min(100, percent || 0));
  return h("div", { class: "panel stat" }, h("p", {}, label), h("strong", {}, big), h("p", {}, small),
    h("div", { class: "bar" }, h("i", { class: value > 90 ? "high" : null, style: `width:${value}%` })));
}
function guestTable(guests) {
  return h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["ID", "Name", "Type", "Memory", "Address", "Status"].map((t) => h("th", {}, t)))),
    h("tbody", {}, guests.map((g) => {
      const link = `#/${g.kind === "vm" ? "vms" : "containers"}/${g.id}`;
      return h("tr", { class: "go", onclick: () => { location.hash = link; } }, h("td", {}, g.id), h("td", {}, h("a", { href: link }, g.name)),
        h("td", {}, g.kind === "vm" ? "VM" : g.app ? "App" : "Container"), h("td", {}, bytes(g.memory)), h("td", {}, g.ip || "–"), h("td", {}, status(g.status)));
    }))));
}
function taskList(tasks) {
  const names = { running: "Running", ok: "Done", error: "Failed" };
  return h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, tasks.map((t) => h("tr", {},
    h("td", {}, t.title, h("small", { class: "dim", style: "display:block;overflow-wrap:anywhere" }, t.log.at(-1) || "")),
    h("td", { class: t.state === "error" ? "err" : t.state === "ok" ? "ok" : "warn" }, names[t.state], t.state === "running" && t.progress ? ` ${t.progress}%` : ""),
    h("td", {}, button("Details", null, () => dialog(t.title, h("pre", { style: "margin:14px 0" }, t.log.join("\n") || "No output")))))))));
}
function dashboard() {
  const { node: n, guests, tasks } = S.data;
  return [
    h("div", { class: "row" }, h("h1", {}, `Node ${n.hostname}`), h("span", { class: "ok grow" }, "online"),
      can("admin") && [button("Create VM", "plus", createVM, "main"), button("Create container", "plus", createContainer)]),
    !n.kvm && h("div", { class: "panel warn" }, "Hardware virtualization is off, so VMs will be very slow. Turn on AMD-V or VT-x in the BIOS. If RexerOS runs inside Proxmox, set the VM's CPU type to host."),
    S.data.guest_error && h("div", { class: "panel err" }, S.data.guest_error),
    h("div", { class: "cards" }, meter("CPU", n.cpu, `${Math.round(n.cpu)}%`, `${n.cores} cores`),
      meter("Memory", 100 * n.memory_used / n.memory, bytes(n.memory_used), `of ${bytes(n.memory)}`),
      meter("Storage", 100 * n.disk_used / n.disk, bytes(n.disk_used), `of ${bytes(n.disk)}`)),
    h("div", { class: "panel" }, h("h2", { style: "margin-bottom:8px" }, "Virtual machines and containers"),
      guests.length ? guestTable(guests) : h("p", { class: "empty" }, "Nothing here yet. Create a VM or a container to get started.")),
    tasks.length && h("div", { class: "panel" }, h("h2", { style: "margin-bottom:8px" }, "Recent tasks"), taskList(tasks.slice(0, 8))),
  ];
}
function guestPage(kind, id) {
  const vm = kind === "vms";
  const guests = S.data.guests.filter((g) => (g.kind === "vm") === vm);
  const g = guests.find((x) => String(x.id) === id) || guests[0];
  const tab = TABS.some(([t]) => t === page()[2]) ? page()[2] : "summary";
  const create = can("admin") && button(vm ? "Create VM" : "Create container", "plus", vm ? createVM : createContainer, "main");
  const head = h("div", { class: "row" }, h("h1", { class: "grow" }, vm ? "Virtual machines" : "Containers"), create);
  if (!g) return [head, h("div", { class: "panel empty" }, vm ? "No virtual machines yet." : "No containers yet.")];
  const base = `/${kind}/${g.id}`, on = g.status === "running";
  const act = (action, message) => () => attempt(() => api("POST", `${base}/action`, { action }), message);
  const used = g.memory ? 100 * g.memory_used / g.memory : 0;
  const facts = [["ID", g.id], ["Address", g.ip || "Not known"], ["Network", g.bridge], ["MAC address", g.mac],
    ["Start with server", g.autostart ? "Yes" : "No"],
    ...(vm ? [["System type", { linux: "Linux", windows: "Windows", other: "Other" }[g.os]], ["Firmware", g.firmware.toUpperCase()], ["Disc in drive", g.iso || "Empty"]] : [])];
  return [head, h("div", { class: "split" },
    h("div", { class: "panel list" }, guests.map((x) => h("a", { href: `#/${kind}/${x.id}`, "aria-current": x === g ? "true" : null }, x.name, h("small", {}, status(x.status))))),
    h("div", { style: "display:flex;flex-direction:column;gap:16px;min-width:0" },
      h("h2", {}, g.name, " ", status(g.status)),
      can("operator") && h("div", { class: "row" },
        on ? [button("Console", "terminal-2", () => (vm ? vmConsole(g) : textConsole(g.name, `container/${g.id}`)), "main"),
          button("Restart", "refresh", act("reboot", "Restarting")), button("Shut down", "power", act("shutdown", "Shutting down")),
          button("Force stop", "player-stop", () => confirmBox(`Force stop ${g.name}?`, "This is like pulling the power cord. Unsaved work is lost.", "Force stop",
            () => api("POST", `${base}/action`, { action: "stop" })), "bad")]
          : [button("Start", "player-play", act("start", "Starting"), "main"),
            can("admin") && button("Delete", "trash", () => confirmBox(`Delete ${g.name}?`, "This also deletes its disk. It cannot be undone.", "Delete",
              async () => { await api("DELETE", base); location.hash = `#/${kind}`; }), "bad")],
        can("admin") && button("Edit", "settings", () => editGuest(g)),
        can("admin") && S.data.cluster?.members.length > 1 && button("Move", "server-2", () => moveGuest(g)),
        can("admin") && vm && button("Devices", "cpu", () => vmDevices(g))),
      h("div", { class: "tabs", role: "navigation", "aria-label": g.name }, TABS.map(([t, label]) => h("a", { href: `#/${kind}/${g.id}/${t}`, "aria-current": t === tab ? "page" : null }, label))),
      tab !== "summary" ? guestTab(g, base, tab) : [h("div", { class: "cards" }, meter("CPU", g.cpu, `${Math.round(g.cpu)}%`, `${g.cores} ${g.cores === 1 ? "core" : "cores"}`),
        meter("Memory", used, bytes(g.memory_used), `of ${bytes(g.memory)}`),
        vm && meter("Disk", g.disk_size ? 100 * g.disk_used / g.disk_size : 0, bytes(g.disk_used), `of ${bytes(g.disk_size)}`)),
      h("dl", { class: "panel facts" }, facts.map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, String(v)))))]))];
}
const TABS = [["summary", "Summary"], ["snapshots", "Snapshots"], ["backups", "Backups"], ["firewall", "Firewall"]];
function guestTab(g, base, tab) {
  const data = tab === "backups" ? S.backups : S.tab[`${base}/${tab}`];
  if (!data) return h("p", { class: "dim" }, "Loading");
  if (tab === "backups") {
    return h("div", { class: "panel" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Backups"), can("operator") && button("Back up now", "download", () => backupNow(g, base), "main")),
      backupTable(data.backups.filter((b) => b.guest === g.id), false));
  }
  if (tab === "snapshots") {
    const vm = g.kind === "vm";
    return h("div", { class: "panel" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Snapshots"), can("operator") && button("Take snapshot", "photo", () => dialog("Take snapshot",
      h("div", { class: "form" }, field("Name", text("name", "", { maxlength: 63, placeholder: "before-update" }), true),
        h("p", { class: "dim wide" }, vm ? "Saves the disk as it is now. Memory is not included." : "Saves a full copy of the container's files. A running container pauses meanwhile.")),
      async (f) => { await api("POST", `${base}/snapshots`, { name: f.elements.name.value }); toast(FOLLOW); }, "Take snapshot"), "main")),
    data.length ? table(null, data.map((s) => [s.name, when(s.time), can("admin") && h("div", { class: "row" },
      button("Go back", "refresh", () => confirmBox(`Go back to ${s.name}?`, "Everything changed since then is lost. The guest must be shut down first.", "Go back", async () => { await api("POST", `${base}/snapshots/${s.name}/restore`, {}); toast(FOLLOW); })),
      button("Delete", "trash", () => confirmBox(`Delete snapshot ${s.name}?`, "The guest itself is not changed.", "Delete", () => api("DELETE", `${base}/snapshots/${s.name}`)), "bad"))]))
      : h("p", { class: "empty" }, "No snapshots yet. Take one before you change something risky."));
  }
  return h("div", { class: "panel" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Firewall ", h("span", { class: data.enabled ? "ok" : "dim" }, data.enabled ? "On" : "Off")),
    can("admin") && button("Edit", "settings", () => firewallDialog(`Firewall for ${g.name}`, data, `${base}/firewall`))),
  h("p", { class: "dim", style: "margin:8px 0" }, data.enabled ? "Only these incoming connections are let in. Ping and replies always work." : "All incoming connections are let in."),
  data.enabled && ruleTable(data.rules));
}
const ruleTable = (rules) => (rules.length ? table(["Protocol", "Ports", "From", "Note"], rules.map((r) => [r.protocol.toUpperCase(), r.ports, r.source || "Anywhere", r.note || "–"])) : h("p", { class: "empty" }, "No rules, so nothing gets in."));
function firewallDialog(title, data, path, server) {
  const list = h("div", { class: "wide", style: "display:flex;flex-direction:column;gap:8px" });
  const add = (r = {}) => {
    const row = h("div", { class: "rule" }, h("select", { "aria-label": "Protocol" }, ["tcp", "udp"].map((p) => h("option", { value: p, selected: p === r.protocol }, p.toUpperCase()))),
      h("input", { "aria-label": "Ports", placeholder: "443", value: r.ports || "", required: true }), h("input", { "aria-label": "From", placeholder: "Anywhere", value: r.source || "" }),
      h("input", { "aria-label": "Note", placeholder: "Note", value: r.note || "", maxlength: 80 }), h("button", { type: "button", class: "bad", "aria-label": "Remove rule", onclick: () => row.remove() }, icon("trash")));
    list.append(row);
  };
  data.rules.forEach(add);
  dialog(title, h("div", { class: "form" }, tick("enabled", "Block incoming connections, except these", data.enabled),
    server && field("Allow the dashboard from", h("input", { name: "source", value: data.source, placeholder: "Anywhere" }), true),
    server && h("p", { class: "dim wide" }, `You are connected from ${data.you}. Port 8006 always stays open for the addresses above. Add port 22 below if you use SSH.`),
    list, h("div", { class: "wide" }, button("Add rule", "plus", () => add()))),
  async (f) => {
    const rules = [...list.children].map((row) => { const [protocol, ports, source, note] = [...row.querySelectorAll("select,input")].map((i) => i.value); return { protocol, ports, source, note }; });
    await api("PUT", path, { enabled: f.elements.enabled.checked, source: server ? f.elements.source.value : undefined, rules });
    toast("Saved");
  });
}
function backupNow(g, base) {
  dialog(`Back up ${g.name}`, h("div", { class: "form" }, field("Save to", storageSelect(), true)),
    async (f) => { await api("POST", `${base}/backup`, { storage: f.elements.storage.value }); toast(FOLLOW); }, "Back up");
}
function backupTable(list, names) {
  if (!list.length) return h("p", { class: "empty" }, "No backups yet.");
  return table([names && "Guest", "Made", "Size", "Storage", ""].filter((x) => x !== false), list.map((b) => [names && `${b.guest_name} (${b.guest})`, when(b.time), bytes(b.size), b.storage,
    can("admin") ? h("div", { class: "row" }, button("Restore", "refresh", () => restoreBackup(b)), button("Delete", "trash", () => confirmBox("Delete this backup?", `${b.guest_name}, made ${when(b.time)}. This cannot be undone.`, "Delete", () => api("DELETE", `/backups/${b.storage}/${b.name}`)), "bad")) : ""].filter((x) => x !== false)));
}
function restoreBackup(b) {
  const exists = S.data.guests.some((g) => g.id === b.guest);
  const mode = select("mode", [...(b.guest === 900 && b.kind === "vm" ? [] : [["copy", "As a new copy"]]), ["same", exists ? `Replace ${b.guest_name} (${b.guest})` : `As ${b.guest_name} (${b.guest})`]], exists ? "copy" : "same");
  dialog(`Restore ${b.guest_name}`, h("div", { class: "form" }, field("Restore", mode, true), b.kind === "vm" && field("Put the disk on", storageSelect(), true),
    exists && h("p", { class: "warn wide" }, "Replacing loses everything changed since the backup. The guest must be shut down first.")),
  async (f) => { await api("POST", "/backups/restore", { storage: b.storage, name: b.name, copy: mode.value === "copy", target: f.elements.storage?.value }); toast(FOLLOW); }, "Restore");
}
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
function scheduleDialog(job) {
  const j = job || { guests: "all", time: "02:00", days: [0, 1, 2, 3, 4, 5, 6], storage: "local", keep: 7, enabled: true };
  const picks = h("fieldset", { class: "wide", hidden: j.guests === "all" }, h("legend", {}, "Guests"), S.data.guests.map((g) => h("label", { class: "tick" }, h("input", { type: "checkbox", name: "guest", value: String(g.id), checked: j.guests !== "all" && j.guests.includes(g.id) }), `${g.name} (${g.id})`)));
  const all = select("scope", [["all", "All guests, also new ones"], ["some", "Chosen guests"]], j.guests === "all" ? "all" : "some", { onchange: () => { picks.hidden = all.value === "all"; } });
  const store = storageSelect();
  store.value = j.storage;
  dialog(job ? "Edit schedule" : "New backup schedule", h("div", { class: "form" }, field("Back up", all, true), picks, field("Time", h("input", { name: "time", type: "time", value: j.time, required: true })),
    field("Backups to keep per guest", number("keep", j.keep, 1, 365)), field("Save to", store, true),
    h("fieldset", { class: "wide row" }, h("legend", {}, "Days"), DAYS.map((d, i) => h("label", { class: "tick" }, h("input", { type: "checkbox", name: "day", value: String(i), checked: j.days.includes(i) }), d))),
    tick("enabled", "Schedule is on", j.enabled)),
  async (f) => {
    const marked = (name) => [...f.querySelectorAll(`input[name=${name}]:checked`)].map((i) => +i.value);
    await api(job ? "PATCH" : "POST", job ? `/backup-jobs/${job.id}` : "/backup-jobs", { guests: all.value === "all" ? "all" : marked("guest"), time: f.elements.time.value, keep: +f.elements.keep.value, storage: store.value, days: marked("day"), enabled: f.elements.enabled.checked });
  });
}
function backupsPage() {
  const b = S.backups;
  if (!b) return [h("h1", {}, "Backups"), h("p", { class: "dim" }, "Loading")];
  const name = (id) => S.data.guests.find((g) => g.id === id)?.name || id;
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "Backups"), can("admin") && button("New schedule", "plus", () => scheduleDialog(), "main")),
    S.data.storages.length === 1 && h("div", { class: "panel dim" }, "Backups on the system disk do not help if that disk fails. Add a ZFS pool on other disks under Storage, and copy important backups elsewhere."),
    h("div", { class: "panel" }, h("h2", {}, "Schedules"), b.jobs.length ? table(["When", "What", "Storage", "Keep", "Last run", ""], b.jobs.map((j) => [
      `${j.days.length === 7 ? "Every day" : j.days.map((d) => DAYS[d]).join(", ")} at ${j.time}`, j.guests === "all" ? "All guests" : j.guests.map(name).join(", "), j.storage, j.keep,
      !j.enabled ? h("span", { class: "dim" }, "Off") : j.result ? h("span", { class: j.result.ok ? "ok" : "err" }, `${j.result.text}, ${when(j.result.time)}`) : "Not yet",
      can("admin") ? h("div", { class: "row" }, button("Run now", "player-play", () => attempt(() => api("POST", `/backup-jobs/${j.id}/run`, {}), FOLLOW)), button("Edit", "settings", () => scheduleDialog(j)),
        button("Delete", "trash", () => confirmBox("Delete this schedule?", "Its backups are kept.", "Delete", () => api("DELETE", `/backup-jobs/${j.id}`)), "bad")) : ""])) : h("p", { class: "empty" }, "No schedules yet.")),
    h("div", { class: "panel" }, h("h2", {}, "All backups"), backupTable(b.backups, true))];
}
function firewallPage() {
  const f = S.firewall;
  if (!f) return [h("h1", {}, "Firewall"), h("p", { class: "dim" }, "Loading")];
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "Firewall"), can("admin") && button("Edit", "settings", () => firewallDialog("Server firewall", f, "/firewall", true), "main")),
    h("div", { class: "panel" }, h("h2", {}, "This server ", h("span", { class: f.enabled ? "ok" : "dim" }, f.enabled ? "On" : "Off")),
      h("p", { class: "dim", style: "margin:8px 0" }, f.enabled ? `The dashboard is open to ${f.source || "everyone on the network"}. Other incoming connections need a rule.` : "All incoming connections to the server are let in."), f.enabled && ruleTable(f.rules)),
    h("div", { class: "panel" }, h("h2", {}, "VMs and containers"), h("p", { class: "dim", style: "margin-top:8px" }, "Each guest has its own firewall. Open the guest and choose Firewall."))];
}
const ROLES = [["viewer", "Viewer: can only look"], ["operator", "Operator: start, stop, console, snapshots, backups"], ["admin", "Admin: everything"]];
function usersPage() {
  const list = S.users;
  if (!list) return [h("h1", {}, "Users"), h("p", { class: "dim" }, "Loading")];
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "Users"), button("Add user", "plus", () => dialog("Add user", h("div", { class: "form" }, field("User name", text("name", "", { pattern: "[a-z][a-z0-9_\\-]{1,31}", title: "2 to 32 lowercase letters, numbers, dashes or underscores" }), true),
    field("Password", h("input", { name: "password", type: "password", minlength: 8, required: true, autocomplete: "new-password" }), true), field("Role", select("role", ROLES, "operator"), true)),
  async (f) => api("POST", "/users", { name: f.elements.name.value, password: f.elements.password.value, role: f.elements.role.value }), "Add"), "main")),
  h("div", { class: "panel" }, table(["Name", "Role", "Two-factor", ""], list.map((u) => [u.name, u.role[0].toUpperCase() + u.role.slice(1), h("span", { class: u.totp ? "ok" : "dim" }, u.totp ? "On" : "Off"), h("div", { class: "row" },
    u.name !== "root" && [button("Edit", "settings", () => dialog(`Edit ${u.name}`, h("div", { class: "form" }, field("Role", select("role", ROLES, u.role), true), field("New password (optional)", h("input", { name: "password", type: "password", minlength: 8, autocomplete: "new-password" }), true)),
      async (f) => api("PATCH", `/users/${u.name}`, { role: f.elements.role.value, ...(f.elements.password.value ? { password: f.elements.password.value } : {}) }))),
    button("Remove", "trash", () => confirmBox(`Remove ${u.name}?`, "They are signed out at once.", "Remove", () => api("DELETE", `/users/${u.name}`)), "bad")],
    u.totp && u.name !== S.data.user && button("Turn off two-factor", "key", () => confirmBox(`Turn off two-factor for ${u.name}?`, "They can then sign in with only a password, until they set it up again.", "Turn off", () => api("PATCH", `/users/${u.name}`, { reset_totp: true })), "bad"))])))];
}
function qrImage(rows) {
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), path = document.createElementNS(ns, "path"), size = rows.length + 8;
  svg.setAttribute("viewBox", `0 0 ${size} ${size}`); svg.setAttribute("class", "qr"); svg.setAttribute("role", "img"); svg.setAttribute("aria-label", "QR code for your authenticator app");
  path.setAttribute("d", rows.flatMap((row, y) => [...row].map((c, x) => (c === "1" ? `M${x + 4} ${y + 4}h1v1h-1z` : ""))).join(""));
  svg.append(path);
  return svg;
}
async function setupTotp() {
  let start;
  try { start = await api("POST", "/account/totp", { step: "start" }); } catch (err) { return toast(err.message, true); }
  dialog("Turn on two-factor sign-in", [h("p", { class: "dim", style: "margin-top:10px" }, "Scan this with an authenticator app, then enter the code it shows."), qrImage(start.qr),
    h("p", { class: "dim" }, "Or type this key: ", h("code", {}, start.secret)), h("div", { class: "form" }, field("Code", text("code", "", { inputmode: "numeric", autocomplete: "one-time-code" }), true))],
  async (f) => {
    const { recovery } = await api("POST", "/account/totp", { step: "confirm", code: f.elements.code.value });
    dialog("Save your recovery codes", [h("p", { class: "dim", style: "margin:10px 0" }, "Two-factor sign-in is on. If you lose your phone, each of these codes works once in place of a code. They are not shown again."), h("pre", { style: "margin-bottom:14px;color:var(--text)" }, recovery.join("\n"))]);
  }, "Turn on");
}
async function account() {
  const { user, role, totp } = S.node ? await (await fetch("/api/overview")).json() : S.data;
  const box = dialog("Your account", h("div", { style: "display:flex;flex-direction:column;gap:14px;margin:14px 0" }, h("p", { class: "dim" }, `Signed in as ${user}, ${role}. Two-factor sign-in is ${totp ? "on" : "off"}.`),
    h("div", { class: "row" }, totp ? button("Turn off two-factor", "key", () => { box.close(); dialog("Turn off two-factor sign-in", h("div", { class: "form" }, field("Code from your app", text("code", "", { autocomplete: "one-time-code" }), true)), async (f) => api("POST", "/account/totp", { step: "disable", code: f.elements.code.value }), "Turn off", "bad"); }, "bad")
      : button("Turn on two-factor", "key", () => { box.close(); setupTotp(); }, "main"),
    user !== "root" && button("Change password", "settings", () => { box.close(); dialog("Change password", h("div", { class: "form" }, field("Current password", h("input", { name: "old", type: "password", required: true, autocomplete: "current-password" }), true), field("New password", h("input", { name: "new", type: "password", minlength: 8, required: true, autocomplete: "new-password" }), true)),
      async (f) => { await api("POST", "/account/password", { old: f.elements.old.value, new: f.elements.new.value }); toast("Password changed"); }); }))));
}
async function createPool() {
  let disks;
  try { disks = await api("GET", "/disks"); } catch (err) { return toast(err.message, true); }
  if (!disks.length) return void dialog("Create ZFS pool", h("p", { class: "dim", style: "margin:14px 0" }, "No empty disks were found. Disks that already hold data are not offered, so nothing is erased by mistake."));
  dialog("Create ZFS pool", h("div", { class: "form" }, field("Name", text("name", "tank", { pattern: "[a-z][a-z0-9\\-]{1,30}", title: "2 to 31 lowercase letters, numbers and dashes" })),
    field("Layout", select("layout", [["stripe", "Single or striped: no protection"], ["mirror", "Mirror: survives all but one disk failing"], ["raidz1", "RAID-Z1: survives 1 failed disk, needs 3"], ["raidz2", "RAID-Z2: survives 2 failed disks, needs 4"]], disks.length > 1 ? "mirror" : "stripe")),
    h("fieldset", { class: "wide" }, h("legend", {}, "Disks"), disks.map((d) => h("label", { class: "tick" }, h("input", { type: "checkbox", name: "disk", value: d.path }), `${d.path}, ${bytes(d.size)} ${d.model}`))),
    h("p", { class: "dim wide" }, "In a mirror or RAID-Z, the smallest disk decides how much of each disk is used.")),
  async (f) => { await api("POST", "/pools", { name: f.elements.name.value, layout: f.elements.layout.value, disks: [...f.querySelectorAll("input[name=disk]:checked")].map((i) => i.value) }); toast("Pool created"); }, "Create");
}
function installApp(app) {
  const env = (app.settings || []).filter((s) => s.type !== "secret");
  dialog(`Install ${app.name}`, [h("p", { class: "dim", style: "margin-top:10px" }, "It gets its own Debian container and its own address on your network.", app.note && ` ${app.note}`),
    h("div", { class: "form" }, env.map((s) => field(s.label, s.type === "port" ? number(s.key, s.default, 1, 65535) : text(s.key, s.default, { required: false }))))],
  async (f) => {
    const settings = Object.fromEntries(env.map((s) => [s.key, s.type === "port" ? +f.elements[s.key].value : f.elements[s.key].value]));
    await api("POST", `/apps/${app.id}/deploy`, { settings });
    toast(`Installing ${app.name}. Follow it under Dashboard.`);
  }, "Install");
}
function customApp() {
  dialog("Custom compose app", h("div", { class: "form" }, field("Name", text("name", "", { pattern: "[a-z0-9][a-z0-9-]*", placeholder: "my-app" })),
    field("Web port (optional)", h("input", { name: "port", type: "number", min: 1, max: 65535 })),
    field("Compose file", h("textarea", { name: "compose", required: true, spellcheck: "false", placeholder: "services:\n  web:\n    image: nginx\n    ports: [\"8088:80\"]" }), true)),
  async (f) => {
    const e = f.elements;
    await api("POST", "/apps/custom", { name: e.name.value, port: e.port.value ? +e.port.value : null, compose: e.compose.value });
    toast(`Installing ${e.name.value}`);
  }, "Deploy");
}
function manageApp(a) {
  const secrets = Object.entries(a.env || {}).filter(([k]) => /PASSWORD/.test(k));
  const go = (action) => async () => { if (await attempt(() => api("POST", `/apps/${a.id}/action`, { action }), "Started. Follow it under Dashboard.")) box.close(); };
  const box = dialog(a.name, h("div", { style: "display:flex;flex-direction:column;gap:14px;margin:14px 0" },
    a.note && h("p", { class: "dim" }, a.note),
    secrets.length && h("dl", { class: "facts" }, secrets.map(([k, v]) => h("div", {}, h("dt", {}, k === "ADMIN_PASSWORD" ? "Admin password" : "Database password"), h("dd", {}, h("code", {}, v))))),
    a.old && can("admin") && h("div", { class: "row" }, h("p", { class: "dim grow" }, "This app is in the old docker-apps VM. Moving copies its data; the app is off meanwhile, and its address changes."),
      button("Move to its own container", "box", async () => { if (await attempt(() => api("POST", `/apps/${a.id}/move`, {}), FOLLOW)) box.close(); }, "main")),
    h("div", { class: "row" }, a.state === "running" ? button("Stop", "player-stop", go("stop")) : button("Start", "player-play", go("start")),
      button("Restart", "refresh", go("restart")), button("Update", "download", go("update")),
      button("Logs", "list-details", async () => {
        try { const log = await api("GET", `/apps/${a.id}/logs`); dialog(`${a.name} logs`, h("pre", { style: "margin:14px 0" }, log.text || "No output")); } catch (err) { toast(err.message, true); }
      }),
      can("admin") && button("Remove", "trash", () => {
        box.close();
        confirmBox(`Remove ${a.name}?`, a.old ? "This deletes the app and all its data. It cannot be undone." : "This deletes the app, its container and all its data. It cannot be undone. Take a backup first if you may want it back.", "Remove",
          async () => { await api("DELETE", `/apps/${a.id}`); toast(`Removing ${a.name}`); });
      }, "bad"))));
}
function store() {
  const a = S.apps;
  if (!a) return [h("h1", {}, "App store"), h("p", { class: "dim" }, "Loading")];
  const find = S.search.toLowerCase();
  const shown = a.catalog.filter((c) => `${c.name} ${c.description} ${c.category}`.toLowerCase().includes(find));
  const old = a.installed.filter((i) => i.old);
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "App store"),
    h("input", { id: "search", type: "search", placeholder: "Search apps", "aria-label": "Search apps", style: "width:220px", value: S.search, oninput: (e) => { S.search = e.target.value; render(); } }),
    can("admin") && button("Custom compose", "file-code", customApp)),
  old.length > 0 && h("div", { class: "panel" }, h("p", {}, "Apps marked “old VM” still share the docker-apps VM. Open Manage to move each one into its own container, with its data. Then you can delete that VM."),
    a.vm && a.vm.status !== "running" && h("div", { class: "row", style: "margin-top:8px" }, h("p", { class: "warn grow" }, "The docker-apps VM is off."), can("operator") && button("Start", "player-play", () => attempt(() => api("POST", `/vms/${a.vm.id}/action`, { action: "start" }), "Starting"), "main"))),
  a.installed.length > 0 && h("div", { class: "panel" }, h("h2", { style: "margin-bottom:8px" }, "Installed"),
    table(["App", "State", "Address", "Container", ""], a.installed.map((i) => [i.name, status(i.state),
      i.url && i.state !== "stopped" ? h("a", { href: i.url, target: "_blank", rel: "noopener noreferrer" }, i.url) : "–",
      i.old ? h("span", { class: "dim" }, "old VM") : h("a", { href: `#/containers/${i.id}` }, `${i.guest} (${i.id})`),
      can("operator") && button("Manage", "settings", () => manageApp(i))]))),
  h("div", { class: "store" }, shown.map((c) => {
    const count = a.installed.filter((i) => i.app === c.id).length;
    return h("div", { class: "panel app" }, icon(c.icon), h("h3", {}, c.name, count > 0 && h("span", { class: "ok", style: "font-weight:400;font-size:13px" }, count > 1 ? ` ${count} installed` : " Installed")), h("p", {}, c.description),
      can("admin") && button(count ? "Install another" : "Install", null, () => installApp(c), count ? "" : "main"));
  })),
  !shown.length && h("p", { class: "empty" }, "No apps match your search.")];
}
function addServer() {
  const code = h("label", { class: "wide", hidden: true }, "Two-factor code", h("input", { name: "code", inputmode: "numeric", autocomplete: "off" }));
  let found = null;
  dialog("Add a server", h("div", { class: "form" }, field("Address of the other server", text("address", "", { placeholder: "192.168.1.51" }), true),
    h("p", { class: "dim wide" }, "It must run RexerOS 0.4 or newer and must not be in another cluster. Its VMs and containers stay as they are.")),
  async (f) => {
    found = await api("POST", "/cluster/look", { address: f.elements.address.value });
    setTimeout(() => dialog(`Add ${found.address}`, h("div", { class: "form" },
      h("p", { class: "wide" }, "Compare this fingerprint with the one on that server's own screen, or on its Servers page:"),
      h("pre", { class: "wide" }, found.readable),
      field("Its root password", h("input", { name: "password", type: "password", required: true, autocomplete: "off" }), true), code,
      h("p", { class: "dim wide" }, "The password is used once and not stored. Administrators of one server become administrators of both.")),
    async (g) => {
      try { await api("POST", "/cluster/members", { address: found.address, fingerprint: found.fingerprint, password: g.elements.password.value, code: g.elements.code.value || undefined }); }
      catch (err) { if (err.needCode) { code.hidden = false; g.elements.code.focus(); } throw err; }
      toast("Server added");
    }, "Fingerprint matches, add"));
  }, "Look it up");
}
function serversPage() {
  const s = S.servers;
  if (!s) return [h("h1", {}, "Servers"), h("p", { class: "dim" }, "Loading")];
  const members = s.cluster?.members || [], local = !S.node, mine = S.data.node;
  const row = (m) => {
    const n = m.me ? (local ? mine : null) : m.node, guests = m.me ? (local ? S.data.guests : null) : m.guests;
    const running = guests?.filter((g) => g.status === "running").length;
    return [h("a", { href: "#/dashboard", onclick: (e) => { e.preventDefault(); lookAt(m.id, "#/dashboard"); }, style: "white-space:nowrap" }, m.name), m.me ? h("span", { class: "ok" }, "This server") : m.online ? h("span", { class: "ok" }, "Online") : h("span", { class: "err", title: m.error || "" }, m.online === false ? "Not answering" : "Connecting"),
      m.address || "–", n ? `${Math.round(n.cpu)}%` : "–", n ? `${bytes(n.memory_used)} of ${bytes(n.memory)}` : "–", n ? `${bytes(n.disk_used)} of ${bytes(n.disk)}` : "–", guests ? `${running} of ${guests.length} running` : "–",
      can("admin") && !m.me && h("div", { class: "row" }, button("Address", "settings", () => dialog(`Address of ${m.name}`, h("div", { class: "form" }, field("Address", text("address", m.address), true)), (f) => api("PATCH", `/cluster/members/${m.id}`, { address: f.elements.address.value }))),
        button("Remove", "trash", () => confirmBox(`Remove ${m.name} from the cluster?`, "It keeps running with all its guests, but is managed by itself again. The other servers must be online.", "Remove", async () => { const { told } = await api("DELETE", `/cluster/members/${m.id}`); toast(told ? "Removed" : "Removed. That server did not answer; choose Leave the cluster on it."); }), "bad"))];
  };
  const elsewhere = members.filter((m) => !m.me).flatMap((m) => (m.guests || []).map((g) => ({ ...g, node: m })));
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "Servers"), can("admin") && button("Add a server", "plus", addServer, "main")),
    members.length ? h("div", { class: "panel" }, table(["Server", "State", "Address", "CPU", "Memory", "Storage", "Guests", ""], members.map(row)))
      : h("div", { class: "panel" }, h("p", {}, "This server stands alone. Add another RexerOS server to manage both from either dashboard and to move VMs and containers between them.")),
    elsewhere.length > 0 && h("div", { class: "panel" }, h("h2", { style: "margin-bottom:8px" }, "On the other servers"),
      table(["Name", "Server", "Type", "Address", "Status"], elsewhere.map((g) => [h("a", { href: "#/servers", onclick: (e) => { e.preventDefault(); lookAt(g.node.id, `#/${g.kind === "vm" ? "vms" : "containers"}/${g.id}`); } }, g.name), g.node.name, g.kind === "vm" ? "VM" : g.app ? "App" : "Container", g.ip || "–", status(g.status)]))),
    h("div", { class: "panel" }, h("h2", {}, "Fingerprint of the server you signed in to"), h("pre", { style: "margin-top:8px" }, s.fingerprint),
      h("p", { class: "dim", style: "margin-top:8px" }, "Compare it when you add this server to another one."),
      members.length > 0 && can("admin") && h("div", { class: "row", style: "margin-top:10px" }, button("Leave the cluster", "logout", () => confirmBox("Leave the cluster?", "Only this server forgets the cluster. Use this when it was removed while it was off. Otherwise remove it from another server.", "Leave", async () => { await api("POST", "/cluster/leave", {}); lookAt(""); }), "bad")))];
}
const uploadISO = () => uploadFile("Upload image", "ISO file", ".iso,.img", (file) => `/isos/${encodeURIComponent(file.name.replace(/[^A-Za-z0-9._+-]/g, "-"))}`);
function uploadFile(title, label, accept, path, then) {
  const pick = h("input", { type: "file", accept, required: true, name: "file" });
  const progress = h("p", { class: "dim" });
  dialog(title, h("div", { class: "form" }, h("label", { class: "wide" }, label, pick), progress), () => new Promise((done, fail) => {
    const file = pick.files[0], xhr = new XMLHttpRequest();
    xhr.open("PUT", address(path(file)));
    xhr.setRequestHeader("X-RexerOS", "1");
    xhr.upload.onprogress = (e) => { progress.textContent = `${Math.round(100 * e.loaded / e.total)}% sent`; };
    xhr.onload = () => { if (xhr.status < 300) { done(); then?.(JSON.parse(xhr.responseText)); return; } let m; try { m = JSON.parse(xhr.responseText).error; } catch { m = null; } fail(new Error(m || "The upload failed.")); };
    xhr.onerror = () => fail(new Error("The connection was lost during the upload."));
    xhr.send(file);
  }), "Upload");
}
function storagePage() {
  const s = S.storage;
  if (!s) return [h("h1", {}, "Storage"), h("p", { class: "dim" }, "Loading")];
  const names = new Map(S.data.guests.map((g) => [`${g.id}.qcow2`, g.name]));
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "Storage"), can("admin") && [button("Upload image", "upload", uploadISO, "main"),
    button("Download from address", "download", () => dialog("Download image", h("div", { class: "form" },
      field("Address of the ISO file", text("url", "", { type: "url", placeholder: "https://" }), true)),
    async (f) => { await api("POST", "/isos", { url: f.elements.url.value }); toast("Downloading. Follow it under Dashboard."); }, "Download")), button("Create ZFS pool", "database", createPool)]),
  h("div", { class: "cards" }, s.pools.map((p) => meter(p.kind === "zfs" ? `ZFS pool ${p.name}` : "Local (system disk)", p.total ? 100 * p.used / p.total : 0, bytes(p.used), `of ${bytes(p.total)}`))),
  s.pools.length > 1 && h("div", { class: "panel" }, h("h2", {}, "ZFS pools"), table(["Name", "Health", ""], s.pools.filter((p) => p.kind === "zfs").map((p) => [p.name, h("span", { class: p.health === "ONLINE" ? "ok" : "err" }, p.health), h("div", { class: "row" },
    button("Details", "list-details", () => dialog(`Pool ${p.name}`, h("pre", { style: "margin:14px 0" }, p.detail || "The pool was not found."))),
    can("admin") && [button("Check for errors", "shield-check", () => attempt(() => api("POST", `/pools/${p.name}/scrub`, {}), "Checking. See Details for progress.")),
      button("Destroy", "trash", () => confirmBox(`Destroy pool ${p.name}?`, "The pool must be empty. Its disks can then be used for something else.", "Destroy", () => api("DELETE", `/pools/${p.name}`)), "bad")])]))),
  h("div", { class: "panel" }, h("h2", {}, "Installation images"), s.isos.length ? h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, s.isos.map((i) => h("tr", {},
    h("td", {}, i.name), h("td", {}, bytes(i.size)), h("td", {}, can("admin") && button("Delete", "trash", () => confirmBox(`Delete ${i.name}?`, "The file is removed from this server.", "Delete", () => api("DELETE", `/isos/${encodeURIComponent(i.name)}`)), "bad"))))))) : h("p", { class: "empty" }, "No images yet. Upload an ISO file to install a VM from it.")),
  s.disks.length > 0 && h("div", { class: "panel" }, h("h2", {}, "VM disks"), h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, s.disks.map((d) => h("tr", {}, h("td", {}, d.name), h("td", {}, names.get(d.name) || "–"), h("td", {}, d.storage), h("td", {}, bytes(d.used))))))))];
}
function networkPage() {
  const n = S.network;
  if (!n) return [h("h1", {}, "Network"), h("p", { class: "dim" }, "Loading")];
  return [h("h1", {}, "Network"), h("div", { class: "panel" }, h("p", { class: "dim" }, `Gateway ${n.gateway || "not set"}. VMs and containers join your network through vmbr0.`),
    h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Name", "Type", "Address", "MAC address", "State"].map((t) => h("th", {}, t)))),
      h("tbody", {}, n.interfaces.map((i) => h("tr", {}, h("td", {}, i.name), h("td", {}, i.is_bridge ? "Bridge" : i.guest ? "Guest" : i.bridge ? `Port of ${i.bridge}` : "Network card"),
        h("td", {}, i.addresses.join(", ") || "–"), h("td", {}, i.mac), h("td", { class: i.up ? "ok" : "dim" }, i.up ? "Up" : "Down")))))))];
}
function systemPage() {
  const n = S.data.node;
  const power = (action, label, message) => button(label, action === "reboot" ? "refresh" : "power", () => confirmBox(`${label}?`, message, label, () => api("POST", "/power", { action })), "bad");
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "System"), can("admin") && [button("Terminal", "terminal-2", () => { location.hash = "#/terminal"; }, "main"),
    power("reboot", "Restart server", "All VMs and containers are shut down first."), power("poweroff", "Turn off server", "All VMs and containers are shut down. You need physical access to turn it on again.")]),
  h("dl", { class: "panel facts" }, [["RexerOS version", n.version], ["Host name", n.hostname], ["Processor", n.cpu_model], ["Cores", n.cores], ["Kernel", n.kernel], ["Uptime", ago(n.uptime)],
    ["Load", n.load.toFixed(2)], ["Hardware virtualization", n.kvm ? "On" : "Off"]].map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, String(v))))),
  S.system ? devicesPanel(S.system.passthrough) : h("p", { class: "dim" }, "Loading")];
}
function settingsPage() {
  if (!S.system) return [h("h1", {}, "Settings"), h("p", { class: "dim" }, "Loading")];
  const u = S.system.updates;
  return [h("h1", {}, "Settings"), updatesPanel(u),
    h("div", { class: "panel" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Update settings"), can("admin") && button("Change", "settings", updateSettings)),
      h("dl", { class: "facts", style: "margin-top:8px" }, [["Look for updates every day", u.auto ? "On" : "Off"], ["GitHub access token", u.token ? "Saved" : "Not set"]].map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, v)))),
      h("p", { class: "dim", style: "margin-top:8px" }, "Updates install on this server as it is. You do not need to reinstall it, and your VMs, containers, apps and settings stay."))];
}
const RESTARTS = "The dashboard restarts and you sign in again. VMs and containers keep running. If this server is a VM itself, take a snapshot of it first.";
const install = (what) => async () => { await api("POST", "/updates/install", { what }); toast("The update has started"); };
function updatesPanel(u) {
  const admin = can("admin"), idle = !u.running && !u.checking;
  return h("div", { class: "panel" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Updates"),
    admin && idle && [button("Check now", "refresh", () => attempt(() => api("POST", "/updates/check", {}), "Checked for updates")),
      button("Install from file", "upload", () => uploadFile("Install from file", "RexerOS update file", ".img", () => "/api/updates/file", ({ version }) =>
        confirmBox(`Install RexerOS ${version}?`, `The file is signed by the project. ${RESTARTS}`, "Install", install("file"))))]),
  u.running && h("p", { class: "ok" }, "Updating. This can take up to 20 minutes. Do not turn the server off."),
  u.checking && h("p", { class: "dim" }, "Checking"),
  u.restart && !u.running && h("p", { class: "warn" }, "A new kernel is installed. Restart the server to use it."),
  !u.running && u.result === false && h("p", { class: "err" }, "The last update failed. The end of its log is below. You can start it again."),
  !u.running && u.result === true && !u.latest && h("p", { class: "ok" }, "The last update was installed."),
  u.error && h("div", { class: "row" }, h("p", { class: "warn grow" }, u.error), admin && u.denied && button(u.token ? "Replace token" : "Add token", "settings", updateSettings, "main")),
  table(null, [["RexerOS", u.latest ? `Version ${u.latest.version} is available` : u.checked && !u.error ? `${u.version} is the newest version` : `Version ${u.version}`,
    u.latest && h("div", { class: "row" }, button("What is new", "list-details", () => dialog(`RexerOS ${u.latest.version}`, h("pre", { class: "notes" }, u.latest.notes || "No notes."))),
      admin && idle && button("Install", "download", () => confirmBox(`Install RexerOS ${u.latest.version}?`, RESTARTS, "Install", install("latest")), "main"))],
  ["System packages", u.packages.length ? `${u.packages.length} ${u.packages.length === 1 ? "update" : "updates"}` : u.checked ? "Up to date" : "Not checked yet",
    u.packages.length > 0 && h("div", { class: "row" }, button("Show", "list-details", () => dialog("System packages", h("pre", { class: "notes" }, u.packages.join("\n")))),
      admin && idle && button("Install", "download", () => confirmBox("Install the system updates?", "These are security and bug fixes from Debian. The dashboard can be away for a moment.", "Install", install("packages")), "main"))]]),
  h("p", { class: "dim" }, u.checked ? `Last checked ${when(u.checked)}.` : "Not checked yet."),
  u.log.length > 0 && (u.running || u.result === false) && h("pre", { class: "notes" }, u.log.join("\n")));
}
function updateSettings() {
  const u = S.system.updates;
  const token = h("input", { name: "token", type: "password", autocomplete: "off", placeholder: u.token ? "Saved. Type to replace it" : "" });
  const forget = tick("forget", "Forget the saved token", false);
  dialog("Update settings", h("div", { class: "form" }, tick("auto", "Look for updates every day. Nothing is installed by itself", u.auto),
    field("GitHub access token", token, true), h("p", { class: "dim wide" }, "Needed only while the RexerOS project is private. On GitHub, make a fine-grained token for the RexerOS repository alone, with read-only access to Contents."), u.token && forget),
  async (f) => {
    const e = f.elements;
    await api("PUT", "/updates/settings", { auto: e.auto.checked, ...(e.forget?.checked ? { token: null } : e.token.value ? { token: e.token.value.trim() } : {}) });
    toast("Saved");
  });
}
function devicesPanel(p) {
  const admin = can("admin"), title = h("h2", { class: "grow" }, "Devices for VMs");
  if (!p.iommu) return h("div", { class: "panel" }, h("div", { class: "row" }, title, admin && !p.iommu_set && button("Turn on", "power", () => confirmBox("Turn on the IOMMU?", "This lets a VM use a graphics card or another PCI device directly. It takes effect at the next restart.", "Turn on", async () => { await api("POST", "/passthrough/iommu", {}); toast(FOLLOW); }), "main")),
    h("p", { class: "dim", style: "margin-top:8px" }, p.iommu_set ? "Restart the server. If this message stays, turn on VT-d or AMD-Vi (IOMMU) in the BIOS." : "Give a graphics card or another PCI device to a VM. The IOMMU must be on first."));
  const reserve = (d, on) => confirmBox(on ? `Reserve ${d.name}?` : `Give back ${d.name}?`,
    on ? `${d.with.length ? `These share its IOMMU group and come along: ${d.with.join(", ")}. ` : ""}The server cannot use it after the next restart. If this is the only graphics card, the server's own screen goes dark; the dashboard still works.` : "The server can use it again after the next restart.",
    on ? "Reserve" : "Give back", async () => { await api("PUT", `/passthrough/${d.address}`, { reserve: on }); toast(FOLLOW); });
  return h("div", { class: "panel" }, title,
    h("p", { class: "dim", style: "margin:8px 0" }, "Reserve a device, restart the server, then choose Devices on a VM that is shut down."),
    p.restart && h("p", { class: "warn" }, "Restart the server to finish the change."),
    p.missing.length > 0 && h("p", { class: "warn" }, `Reserved devices that are gone or replaced: ${p.missing.join(", ")}.`),
    table(["Device", "Address", "State", ""], p.devices.map((d) => [h("span", {}, d.name, h("br"), h("span", { class: "dim" }, d.type)), d.address,
      d.vm ? h("span", { class: "ok" }, `Used by ${d.vm}`) : d.ready ? h("span", { class: "ok" }, "Ready for a VM") : d.reserved ? h("span", { class: "warn" }, "Reserved after a restart") : h("span", { class: "dim" }, d.problem || "Used by the server"),
      admin && (d.reserved ? !d.vm && button("Give back", "refresh", () => reserve(d, false)) : !d.problem && button("Reserve", "cpu", () => reserve(d, true)))])));
}
async function vmDevices(g) {
  let p;
  try { p = (await api("GET", "/system")).passthrough; } catch (err) { return toast(err.message, true); }
  const list = p.devices.filter((d) => d.ready && (!d.vm || g.pci.includes(d.address)));
  dialog(`Devices for ${g.name}`, h("div", { class: "form" }, list.length ? h("fieldset", { class: "wide" }, h("legend", {}, "PCI devices"), list.map((d) => h("label", { class: "tick" }, h("input", { type: "checkbox", name: "pci", value: d.address, checked: g.pci.includes(d.address) }), `${d.name} (${d.address})`)))
    : h("p", { class: "dim wide" }, "No device is ready. Reserve one under System, then restart the server."),
    h("p", { class: "dim wide" }, "Graphics cards work best in a VM with UEFI firmware. The VM must be shut down.")),
  async (f) => api("PATCH", `/vms/${g.id}`, { pci: [...f.querySelectorAll("input[name=pci]:checked")].map((i) => i.value) }));
}

// --- shell ---------------------------------------------------------------
const PAGES = [["dashboard", "Dashboard", "layout-dashboard"], ["terminal", "Terminal", "terminal-2"], ["servers", "Servers", "topology-star"], ["vms", "Virtual machines", "device-desktop"], ["containers", "Containers", "box"],
  ["apps", "App store", "apps"], ["storage", "Storage", "database"], ["backups", "Backups", "download"], ["network", "Network", "network"], ["firewall", "Firewall", "shield-check"], ["users", "Users", "user"], ["system", "System", "server-2"], ["settings", "Settings", "settings"]];
const waiting = () => {
  const u = S.data.updates;
  return u && [u.version && `RexerOS ${u.version}`, u.packages > 0 && `${u.packages} system packages`].filter(Boolean).join(", ");
};
let drawn = "";
function render(force) {
  if (!S.data) return;
  const [name, id] = page();
  const current = PAGES.some(([p]) => p === name) ? name : "dashboard";
  const content = { dashboard, terminal: terminalPage, servers: serversPage, vms: () => guestPage("vms", id), containers: () => guestPage("containers", id), apps: store, storage: storagePage, backups: backupsPage, network: networkPage, firewall: firewallPage, users: usersPage, system: systemPage, settings: settingsPage }[current]();
  const main = h("main", {}, content.flat(Infinity).filter(Boolean));
  const key = S.node + current + (id || "") + main.outerHTML;
  if (!force && key === drawn && root.querySelector("main")) return;
  drawn = key;
  const focus = document.activeElement?.id, caret = document.activeElement?.selectionStart;
  if (!root.querySelector("main")) {
    root.replaceChildren(h("header", { class: "top" }, h("span", { class: "brand grow" }, h("img", { src: "/static/logo.svg", alt: "" }), h("span", {}, "Rexer", h("b", {}, "OS"))),
      h("span", { id: "where" }), button(S.data.user, "user", account), button("Sign out", "logout", async () => { await api("POST", "/logout", {}).catch(() => {}); S.data = null; lookAt(""); login(); })),
    h("div", { class: "shell" }, h("nav", { "aria-label": "Main" }), main));
  } else root.querySelector("main").replaceWith(main);
  const members = S.data.cluster?.members || [], now = members.find((m) => m.me)?.id;
  const where = root.querySelector("#where"), sign = JSON.stringify(members.map((m) => [m.id, m.name, m.me, m.online]));
  if (where.dataset.sign !== sign) {
    where.dataset.sign = sign;
    where.replaceChildren(...(members.length > 1 ? [select("server", members.map((m) => [m.id, `${m.name}${m.online === false ? " (not answering)" : ""}`]), now, { "aria-label": "Server", onchange: (e) => lookAt(e.target.value) })] : []));
  }
  root.querySelector("nav").replaceChildren(...PAGES.filter(([p]) => !["users", "terminal"].includes(p) || can("admin")).map(([p, label, ico]) => h("a", { href: `#/${p}`, "aria-current": p === current ? "page" : null }, icon(ico), label, p === "settings" && waiting() && h("span", { class: "badge", title: waiting() }, "Update"))));
  showShell();
  if (focus) { const el = document.getElementById(focus); el?.focus(); if (caret !== null && caret !== undefined) el?.setSelectionRange?.(caret, caret); }
}
let busy = false;
async function refresh(again) {
  if (busy) { if (again) setTimeout(() => refresh(true), 100); return; }
  busy = true;
  const node = S.node;
  try {
    const [name] = page();
    const [, id, tab] = page();
    const guest = (name === "vms" || name === "containers") && id && tab;
    const slot = guest && tab !== "backups" ? null : guest ? "backups" : name;
    const extra = guest && slot === null ? ["snapshots", "firewall"].includes(tab) && `/${name}/${id}/${tab}`
      : { servers: "/cluster", apps: "/apps", storage: "/storage", network: "/network", backups: "/backups", firewall: "/firewall", users: can("admin") && "/users", system: "/system", settings: "/system" }[slot];
    const [data, more] = await Promise.all([api("GET", "/overview"), extra ? api("GET", extra) : null]);
    if (node !== S.node) return; // another server was chosen meanwhile
    if (!node && S.version && S.version !== data.node.version && sessionStorage.getItem("loaded") !== data.node.version) {
      sessionStorage.setItem("loaded", data.node.version); // never more than once for a version
      return location.reload();
    }
    if (!node) { S.version = data.node.version; S.home = data.cluster?.me || ""; sessionStorage.setItem("home", S.home); }
    S.data = data;
    if (more && slot) S[slot] = more;
    else if (more) S.tab[extra] = more;
    if (name === "settings" && more) S.system = more;
    for (const t of data.tasks) {
      if (S.seen.get(t.id) === "running" && t.state !== "running") toast(t.state === "ok" ? `${t.title}: done` : `${t.title} failed: ${t.log.at(-1) || ""}`, t.state === "error");
      S.seen.set(t.id, t.state);
    }
    render();
  } catch (err) {
    if (node && err.status === 502) { toast(err.message, true); setTimeout(() => lookAt(""), 0); }
    else if (S.data) toast(err.message, true);
  } finally { busy = false; }
}
function login() {
  closeConsole?.();
  closeShell();
  if (root.querySelector(".login")) return;
  drawn = "";
  const error = h("p", { class: "err", role: "alert" });
  const code = h("label", { hidden: true }, "Two-factor code", h("input", { name: "code", inputmode: "numeric", autocomplete: "one-time-code" }));
  const form = h("form", { class: "panel", onsubmit: async (event) => {
    event.preventDefault();
    const go = form.querySelector("button");
    go.disabled = true; error.textContent = "";
    try {
      await api("POST", "/login", { user: form.elements.user.value, password: form.elements.password.value, code: form.elements.code.value || undefined });
      root.replaceChildren(); await refresh();
    } catch (err) {
      error.textContent = err.message;
      if (err.needCode) { code.hidden = false; form.elements.code.focus(); }
    }
    go.disabled = false;
  } }, h("span", { class: "brand" }, h("img", { src: "/static/logo.svg", alt: "" }), h("span", {}, "Rexer", h("b", {}, "OS"))),
  h("label", {}, "User name", h("input", { name: "user", value: "root", autocomplete: "username", required: true })),
  h("label", {}, "Password", h("input", { name: "password", type: "password", autocomplete: "current-password", required: true })), code, error,
  h("button", { type: "submit", class: "main" }, "Sign in"));
  root.replaceChildren(h("div", { class: "login" }, form));
  form.elements.password.focus();
}
addEventListener("hashchange", () => { closeConsole?.(); render(); refresh(); });
setInterval(() => { if (S.data && !document.hidden) refresh(); }, 3000);
await refresh();
if (!S.data) login();
