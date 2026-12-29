// RexerOS dashboard. All text reaches the page through text nodes, never as HTML.
const root = document.getElementById("app");
const S = { data: null, images: null, storage: null, apps: null, network: null, search: "", seen: new Map() };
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
  use.setAttribute("href", `/static/icons.svg#${name}`);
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
async function api(method, path, body) {
  const options = { method, headers: { "X-RexerOS": "1" } };
  if (body !== undefined) { options.body = JSON.stringify(body); options.headers["Content-Type"] = "application/json"; }
  let reply;
  try { reply = await fetch("/api" + path, options); } catch { throw new Error("The server is not answering."); }
  const data = await reply.json().catch(() => ({}));
  if (reply.status === 401 && path !== "/login") { S.data = null; login(); }
  if (!reply.ok) throw new Error(data.error || `Request failed (${reply.status}).`);
  return data;
}
async function attempt(work, message) {
  try { const result = await work(); if (message) toast(message); await refresh(); return result ?? true; }
  catch (err) { toast(err.message, true); return false; }
}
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
    field("Disk size (GB)", number("disk", 32, 1, 65536)),
    tick("autostart", "Start with server"), tick("start", "Start now", true)),
  async (f) => {
    const e = f.elements;
    const made = await api("POST", "/vms", {
      name: e.name.value, iso: e.iso.value, os: e.os.value, firmware: e.firmware.value,
      cores: +e.cores.value, memory: +e.memory.value, disk: +e.disk.value,
      autostart: e.autostart.checked, start: e.start.checked,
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
    tick("autostart", "Start with server", g.autostart),
    vm && g.status !== "stopped" && h("p", { class: "dim wide" }, "Shut the VM down to change CPU or memory.")),
  async (f) => {
    const e = f.elements;
    const body = { name: e.name.value, cores: +e.cores.value, memory: +e.memory.value, autostart: e.autostart.checked };
    if (vm) body.iso = e.iso.value;
    await api("PATCH", `/${vm ? "vms" : "containers"}/${g.id}`, body);
    toast("Saved");
  });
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
const wsURL = (path) => `${location.protocol === "http:" ? "ws" : "wss"}://${location.host}/api/ws/${path}`;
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
function textConsole(title, path) {
  openConsole(title, async (screen, note) => {
    const term = new Terminal({ cursorBlink: true, fontSize: 14, fontFamily: "ui-monospace, Consolas, monospace",
      theme: { background: "#000000", foreground: "#e6f2ea", cursor: "#3ddc84", green: "#3ddc84" } });
    term.open(screen);
    const ws = new WebSocket(wsURL(path));
    ws.binaryType = "arraybuffer";
    const fitter = new FitAddon.FitAddon();
    term.loadAddon(fitter);
    const fit = () => {
      fitter.fit();
      if (ws.readyState === 1) ws.send(JSON.stringify({ rows: term.rows, cols: term.cols }));
    };
    const encoder = new TextEncoder();
    ws.onopen = () => { note.textContent = "Connected"; fit(); term.focus(); };
    ws.onmessage = (event) => term.write(new Uint8Array(event.data));
    ws.onclose = () => { note.textContent = "Session ended"; };
    term.onData((data) => { if (ws.readyState === 1) ws.send(encoder.encode(data)); });
    addEventListener("resize", fit);
    return () => { removeEventListener("resize", fit); ws.close(); term.dispose(); };
  });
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
        h("td", {}, g.kind === "vm" ? "VM" : "Container"), h("td", {}, bytes(g.memory)), h("td", {}, g.ip || "–"), h("td", {}, status(g.status)));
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
      button("Create VM", "plus", createVM, "main"), button("Create container", "plus", createContainer)),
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
  const create = button(vm ? "Create VM" : "Create container", "plus", vm ? createVM : createContainer, "main");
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
      h("div", { class: "row" },
        on ? [button("Console", "terminal-2", () => (vm ? vmConsole(g) : textConsole(g.name, `container/${g.id}`)), "main"),
          button("Restart", "refresh", act("reboot", "Restarting")), button("Shut down", "power", act("shutdown", "Shutting down")),
          button("Force stop", "player-stop", () => confirmBox(`Force stop ${g.name}?`, "This is like pulling the power cord. Unsaved work is lost.", "Force stop",
            () => api("POST", `${base}/action`, { action: "stop" })), "bad")]
          : [button("Start", "player-play", act("start", "Starting"), "main"),
            button("Delete", "trash", () => confirmBox(`Delete ${g.name}?`, "This also deletes its disk. It cannot be undone.", "Delete",
              async () => { await api("DELETE", base); location.hash = `#/${kind}`; }), "bad")],
        button("Edit", "settings", () => editGuest(g))),
      h("div", { class: "cards" }, meter("CPU", g.cpu, `${Math.round(g.cpu)}%`, `${g.cores} ${g.cores === 1 ? "core" : "cores"}`),
        meter("Memory", used, bytes(g.memory_used), `of ${bytes(g.memory)}`),
        vm && meter("Disk", g.disk_size ? 100 * g.disk_used / g.disk_size : 0, bytes(g.disk_used), `of ${bytes(g.disk_size)}`)),
      h("dl", { class: "panel facts" }, facts.map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, String(v)))))))];
}
function installApp(app) {
  const env = (app.settings || []).filter((s) => s.type !== "secret");
  dialog(`Install ${app.name}`, [app.note && h("p", { class: "dim", style: "margin-top:10px" }, app.note),
    h("div", { class: "form" }, env.map((s) => field(s.label, s.type === "port" ? number(s.key, s.default, 1, 65535) : text(s.key, s.default, { required: false }))))],
  async (f) => {
    const settings = Object.fromEntries(env.map((s) => [s.key, s.type === "port" ? +f.elements[s.key].value : f.elements[s.key].value]));
    await api("POST", `/apps/${app.id}/deploy`, { settings });
    toast(`Installing ${app.name}`);
  }, "Deploy");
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
function setupStore() {
  dialog("Set up the app store", [h("p", { class: "dim", style: "margin-top:10px" }, "Apps run in their own virtual machine, so a faulty app cannot reach the server itself. RexerOS downloads Debian and installs Docker for you."),
    h("div", { class: "form" }, field("CPU cores", number("cores", 2, 1, 128)), field("Memory (MB)", number("memory", 2048, 1024, 1048576)), field("Disk size (GB)", number("disk", 40, 10, 65536)))],
  async (f) => { await api("POST", "/apps/setup", { cores: +f.elements.cores.value, memory: +f.elements.memory.value, disk: +f.elements.disk.value }); }, "Set up");
}
function manageApp(a) {
  const secrets = Object.entries(a.env || {}).filter(([k]) => /PASSWORD/.test(k));
  const go = (action) => async () => { if (await attempt(() => api("POST", `/apps/${a.id}/action`, { action }), "Started. Follow it under Dashboard.")) box.close(); };
  const box = dialog(a.name, h("div", { style: "display:flex;flex-direction:column;gap:14px;margin:14px 0" },
    a.note && h("p", { class: "dim" }, a.note),
    secrets.length && h("dl", { class: "facts" }, secrets.map(([k, v]) => h("div", {}, h("dt", {}, k === "ADMIN_PASSWORD" ? "Admin password" : "Database password"), h("dd", {}, h("code", {}, v))))),
    h("div", { class: "row" }, a.state === "running" ? button("Stop", "player-stop", go("stop")) : button("Start", "player-play", go("start")),
      button("Restart", "refresh", go("restart")), button("Update", "download", go("update")),
      button("Logs", "list-details", async () => {
        try { const log = await api("GET", `/apps/${a.id}/logs`); dialog(`${a.name} logs`, h("pre", { style: "margin:14px 0" }, log.text || "No output")); } catch (err) { toast(err.message, true); }
      }),
      button("Remove", "trash", () => {
        box.close();
        dialog(`Remove ${a.name}?`, h("div", { class: "form" }, tick("wipe", "Also delete the app's data. This cannot be undone.")), async (f) => {
          await api("DELETE", `/apps/${a.id}${f.elements.wipe.checked ? "?data=delete" : ""}`); toast(`Removing ${a.name}`);
        }, "Remove", "bad");
      }, "bad"))));
}
function store() {
  const a = S.apps;
  if (!a) return [h("h1", {}, "App store"), h("p", { class: "dim" }, "Loading")];
  const ready = a.vm && a.vm.status === "running" && !a.busy && !a.error;
  const find = S.search.toLowerCase();
  const have = new Map(a.installed.map((i) => [i.id, i]));
  const shown = a.catalog.filter((c) => `${c.name} ${c.description} ${c.category}`.toLowerCase().includes(find));
  const running = S.data.tasks.find((t) => t.title === "Set up app store" && t.state === "running");
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "App store"),
    h("input", { id: "search", type: "search", placeholder: "Search apps", "aria-label": "Search apps", style: "width:220px", value: S.search, oninput: (e) => { S.search = e.target.value; render(); } }),
    ready && button("Custom compose", "file-code", customApp)),
  a.busy ? h("div", { class: "panel warn" }, `Setting up the app store. ${running?.log.at(-1) || ""} ${running?.progress ? running.progress + "%" : ""}`)
    : !a.vm ? h("div", { class: "panel row" }, h("p", { class: "grow" }, "Set up the app store once, then install apps with one click."), button("Set up", "apps", setupStore, "main"))
      : a.vm.status !== "running" ? h("div", { class: "panel row" }, h("p", { class: "grow" }, "The apps VM is off."), button("Start", "player-play", () => attempt(() => api("POST", `/vms/${a.vm.id}/action`, { action: "start" }), "Starting"), "main"))
        : a.error ? h("div", { class: "panel warn" }, a.error) : null,
  a.installed.length > 0 && h("div", { class: "panel" }, h("h2", { style: "margin-bottom:8px" }, "Installed"),
    h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, a.installed.map((i) => h("tr", {}, h("td", {}, i.name), h("td", {}, status(i.state)),
      h("td", {}, i.url && i.state !== "stopped" ? h("a", { href: i.url, target: "_blank", rel: "noopener noreferrer" }, i.url) : "–"),
      h("td", {}, button("Manage", "settings", () => manageApp(i))))))))),
  h("div", { class: "store" }, shown.map((c) => h("div", { class: "panel app" }, icon(c.icon), h("h3", {}, c.name), h("p", {}, c.description),
    have.has(c.id) ? button("Installed", "check", () => manageApp(have.get(c.id))) : button("Install", null, () => (ready ? installApp(c) : toast("Set up and start the app store first.", true)), "main")))),
  !shown.length && h("p", { class: "empty" }, "No apps match your search.")];
}
function uploadISO() {
  const pick = h("input", { type: "file", accept: ".iso,.img", required: true, name: "file" });
  const progress = h("p", { class: "dim" });
  dialog("Upload image", h("div", { class: "form" }, h("label", { class: "wide" }, "ISO file", pick), progress), () => new Promise((done, fail) => {
    const file = pick.files[0], xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api/isos/${encodeURIComponent(file.name.replace(/[^A-Za-z0-9._+-]/g, "-"))}`);
    xhr.setRequestHeader("X-RexerOS", "1");
    xhr.upload.onprogress = (e) => { progress.textContent = `${Math.round(100 * e.loaded / e.total)}% sent`; };
    xhr.onload = () => { if (xhr.status < 300) return done(); let m; try { m = JSON.parse(xhr.responseText).error; } catch { m = null; } fail(new Error(m || "The upload failed.")); };
    xhr.onerror = () => fail(new Error("The connection was lost during the upload."));
    xhr.send(file);
  }), "Upload");
}
function storagePage() {
  const s = S.storage;
  if (!s) return [h("h1", {}, "Storage"), h("p", { class: "dim" }, "Loading")];
  const names = new Map(S.data.guests.map((g) => [`${g.id}.qcow2`, g.name]));
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "Storage"), button("Upload image", "upload", uploadISO, "main"),
    button("Download from address", "download", () => dialog("Download image", h("div", { class: "form" },
      field("Address of the ISO file", text("url", "", { type: "url", placeholder: "https://" }), true)),
    async (f) => { await api("POST", "/isos", { url: f.elements.url.value }); toast("Downloading. Follow it under Dashboard."); }, "Download"))),
  h("div", { class: "cards" }, meter("Local storage", 100 * s.used / s.total, bytes(s.used), `of ${bytes(s.total)} at ${s.path}`)),
  h("div", { class: "panel" }, h("h2", {}, "Installation images"), s.isos.length ? h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, s.isos.map((i) => h("tr", {},
    h("td", {}, i.name), h("td", {}, bytes(i.size)), h("td", {}, button("Delete", "trash", () => confirmBox(`Delete ${i.name}?`, "The file is removed from this server.", "Delete", () => api("DELETE", `/isos/${encodeURIComponent(i.name)}`)), "bad"))))))) : h("p", { class: "empty" }, "No images yet. Upload an ISO file to install a VM from it.")),
  s.disks.length > 0 && h("div", { class: "panel" }, h("h2", {}, "VM disks"), h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, s.disks.map((d) => h("tr", {}, h("td", {}, d.name), h("td", {}, names.get(d.name) || "–"), h("td", {}, bytes(d.used))))))))];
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
  return [h("div", { class: "row" }, h("h1", { class: "grow" }, "System"), button("Shell", "terminal-2", () => textConsole(`${n.hostname} shell`, "shell"), "main"),
    power("reboot", "Restart server", "All VMs and containers are shut down first."), power("poweroff", "Turn off server", "All VMs and containers are shut down. You need physical access to turn it on again.")),
  h("dl", { class: "panel facts" }, [["RexerOS version", n.version], ["Host name", n.hostname], ["Processor", n.cpu_model], ["Cores", n.cores], ["Kernel", n.kernel], ["Uptime", ago(n.uptime)],
    ["Load", n.load.toFixed(2)], ["Hardware virtualization", n.kvm ? "On" : "Off"]].map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, String(v)))))];
}

// --- shell ---------------------------------------------------------------
const PAGES = [["dashboard", "Dashboard", "layout-dashboard"], ["vms", "Virtual machines", "device-desktop"], ["containers", "Containers", "box"],
  ["apps", "App store", "apps"], ["storage", "Storage", "database"], ["network", "Network", "network"], ["system", "System", "server-2"]];
let drawn = "";
function render(force) {
  if (!S.data) return;
  const [name, id] = page();
  const current = PAGES.some(([p]) => p === name) ? name : "dashboard";
  const content = { dashboard, vms: () => guestPage("vms", id), containers: () => guestPage("containers", id), apps: store, storage: storagePage, network: networkPage, system: systemPage }[current]();
  const main = h("main", {}, content.flat(Infinity).filter(Boolean));
  const key = current + (id || "") + main.outerHTML;
  if (!force && key === drawn && root.querySelector("main")) return;
  drawn = key;
  const focus = document.activeElement?.id, caret = document.activeElement?.selectionStart;
  if (!root.querySelector("main")) {
    root.replaceChildren(h("header", { class: "top" }, h("span", { class: "brand grow" }, h("img", { src: "/static/logo.svg", alt: "" }), h("span", {}, "Rexer", h("b", {}, "OS"))),
      h("span", { class: "row dim hide" }, icon("user"), S.data.user), button("Sign out", "logout", async () => { await api("POST", "/logout", {}).catch(() => {}); S.data = null; login(); })),
    h("div", { class: "shell" }, h("nav", { "aria-label": "Main" }), main));
  } else root.querySelector("main").replaceWith(main);
  root.querySelector("nav").replaceChildren(...PAGES.map(([p, label, ico]) => h("a", { href: `#/${p}`, "aria-current": p === current ? "page" : null }, icon(ico), label)));
  if (focus) { const el = document.getElementById(focus); el?.focus(); if (caret !== null && caret !== undefined) el?.setSelectionRange?.(caret, caret); }
}
let busy = false;
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const [name] = page();
    const extra = { apps: "/apps", storage: "/storage", network: "/network" }[name];
    const [data, more] = await Promise.all([api("GET", "/overview"), extra ? api("GET", extra) : null]);
    S.data = data;
    if (more) S[name] = more;
    for (const t of data.tasks) {
      if (S.seen.get(t.id) === "running" && t.state !== "running") toast(t.state === "ok" ? `${t.title}: done` : `${t.title} failed: ${t.log.at(-1) || ""}`, t.state === "error");
      S.seen.set(t.id, t.state);
    }
    render();
  } catch (err) { if (S.data) toast(err.message, true); } finally { busy = false; }
}
function login() {
  closeConsole?.();
  if (root.querySelector(".login")) return;
  drawn = "";
  const error = h("p", { class: "err", role: "alert" });
  const form = h("form", { class: "panel", onsubmit: async (event) => {
    event.preventDefault();
    const go = form.querySelector("button");
    go.disabled = true; error.textContent = "";
    try {
      await api("POST", "/login", { user: form.elements.user.value, password: form.elements.password.value });
      root.replaceChildren(); await refresh();
    } catch (err) { error.textContent = err.message; }
    go.disabled = false;
  } }, h("span", { class: "brand" }, h("img", { src: "/static/logo.svg", alt: "" }), h("span", {}, "Rexer", h("b", {}, "OS"))),
  h("label", {}, "User name", h("input", { name: "user", value: "root", autocomplete: "username", required: true })),
  h("label", {}, "Password", h("input", { name: "password", type: "password", autocomplete: "current-password", required: true })), error,
  h("button", { type: "submit", class: "main" }, "Sign in"));
  root.replaceChildren(h("div", { class: "login" }, form));
  form.elements.password.focus();
}
addEventListener("hashchange", () => { closeConsole?.(); render(); refresh(); });
setInterval(() => { if (S.data && !document.hidden) refresh(); }, 3000);
await refresh();
if (!S.data) login();
