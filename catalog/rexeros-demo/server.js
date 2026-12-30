// A pretend RexerOS server for the demo site. It lives in the page: nothing is sent anywhere,
// nothing is stored, and loading the page again starts over.
const CATALOG = [/* catalog */];
const VERSION = "/* version */";
const GB = 2 ** 30, now = () => Date.now() / 1000, started = now();
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
class Refused extends Error { constructor(message, status = 400) { super(message); this.status = status; } }

// --- the servers and what is on them -------------------------------------
let macs = 16;
function guest(id, kind, name, extra = {}) {
  const on = (extra.status || "running") === "running";
  return { id, kind, name, status: "running", os: "linux", role: "user", cores: 2, memory: 4 * GB, autostart: true, iso: null, firmware: "bios", bridge: "vmbr0",
    mac: `52:54:00:00:00:${(macs++).toString(16)}`, cpu: on ? 6 : 0, memory_used: on ? 1.4 * GB : 0, disk_size: 40 * GB, pci: [], cpu_type: "host", disk_used: 9 * GB, storage: "local", ...extra,
    ip: on ? `192.168.1.${id % 250}` : null };
}
function machine(id, hostname, address, guests, extra = {}) {
  return { id, address, guests, tasks: [], backups: [], jobs: [], snapshots: {}, firewalls: {}, firewall: { enabled: false, source: "", rules: [] }, isos: [], pools: [], ...extra,
    node: { hostname, version: VERSION, kernel: "6.12-amd64", cpu_model: "Sample processor", cpu_id: "sample", cores: 16, cpu: 18, load: 1.2, memory: 32 * GB, memory_used: 14 * GB,
      disk: 2000 * GB, disk_used: 640 * GB, uptime: 273600, kvm: true, ...extra.node } };
}
const DAYS = [0, 1, 2, 3, 4, 5, 6];
const first = machine("aaaaaaaa", "rexer-01", "192.168.1.50", [
  guest(100, "vm", "windows-11", { os: "windows", firmware: "uefi", cores: 4, memory: 8 * GB, memory_used: 5 * GB, disk_size: 100 * GB, disk_used: 46 * GB, pci: ["0000:01:00.0", "0000:01:00.1"] }),
  guest(101, "vm", "ubuntu-server", { storage: "tank" }), guest(103, "vm", "debian-test", { status: "stopped" }),
  guest(200, "container", "web-proxy", { cores: 1, memory: GB / 2, memory_used: GB / 9 }), guest(201, "container", "test-db", { status: "stopped", memory: GB }),
  guest(202, "container", "home-assistant", { app: "home-assistant" }), guest(203, "container", "pihole", { app: "pihole", status: "stopped" })], {
  isos: [{ name: "debian-13-netinst.iso", size: 0.7 * GB }, { name: "ubuntu-24.04-server.iso", size: 2.6 * GB }],
  pools: [{ name: "tank", kind: "zfs", total: 8000 * GB, used: 2100 * GB, health: "ONLINE" }],
  backups: [[101, "vm", "ubuntu-server", 30000, 4 * GB], [200, "container", "web-proxy", 30100, GB / 5], [101, "vm", "ubuntu-server", 116400, 4 * GB]]
    .map(([g, kind, guest_name, age, size], i) => ({ guest: g, kind, guest_name, time: started - age, size, job: "a1", name: `${g}-backup-${i}`, storage: "tank" })),
  jobs: [{ id: "a1", guests: "all", time: "02:00", days: DAYS, storage: "tank", keep: 7, enabled: true, last: started, result: { text: "OK", ok: true, time: started - 30000 } }],
  snapshots: { 101: [{ name: "clean-install", time: started - 900000 }, { name: "before-update", time: started - 90000 }] },
  firewalls: { 101: { enabled: true, rules: [{ protocol: "tcp", ports: "443", source: "", note: "Website" }, { protocol: "tcp", ports: "22", source: "192.168.1.0/24", note: "SSH" }] } } });
const second = machine("bbbbbbbb", "rexer-02", "192.168.1.51", [guest(110, "vm", "mail-server"), guest(210, "container", "jellyfin", { app: "jellyfin" })],
  { node: { cores: 8, cpu: 9, memory: 16 * GB, memory_used: 5 * GB, disk: 1000 * GB, disk_used: 120 * GB, uptime: 90000 } });
let cluster = [first, second];
let spare = [["/dev/sdd", 4000 * GB], ["/dev/sde", 4000 * GB]].map(([path, size]) => ({ path, size, model: "Sample disk" }));
let signedIn = true;
const users = [{ name: "root", role: "admin", totp: false }, { name: "anna", role: "operator", totp: true }];
const updates = { version: VERSION, latest: null, checked: started - 4000, error: null, denied: false, token: false, auto: true, packages: ["libssl3", "openssl", "curl"], running: false, checking: false, restart: false, result: null, log: [] };
const appSettings = new Map();
const devices = [["0000:00:02.0", "Sample onboard graphics", "VGA compatible controller", null], ["0000:01:00.0", "Sample graphics card", "VGA compatible controller", null, "Sample graphics card audio"],
  ["0000:01:00.1", "Sample graphics card audio", "Audio device", null, "Sample graphics card"], ["0000:02:00.0", "Sample NVMe disk", "Non-Volatile memory controller", "A disk with data on it is connected to it."],
  ["0000:03:00.0", "Sample network card", "Ethernet controller", "The server's network uses it."]]
  .map(([address, name, type, problem, mate]) => ({ address, name, type, problem, with: mate ? [mate] : [], ready: address.startsWith("0000:01"), reserved: address.startsWith("0000:01") }));

// --- tools ---------------------------------------------------------------
let count = 0;
function task(m, title, steps, end, pace = 1100) {
  const t = { id: `t${++count}`, title, state: "running", progress: 0, log: [] };
  m.tasks.unshift(t);
  m.tasks.splice(12);
  (async () => {
    try {
      for (const [i, step] of steps.entries()) { t.log.push(step); t.progress = Math.round(100 * i / steps.length); await wait(pace); }
      const last = end?.();
      if (last) t.log.push(last);
      t.state = "ok";
    } catch (err) { t.log.push(err.message); t.state = "error"; }
  })();
  return { task: t.id };
}
const everywhere = () => cluster.flatMap((m) => m.guests);
function freeId(from) { let id = from; while (everywhere().some((g) => g.id === id) || taken.has(id)) id++; taken.add(id); return id; }
const taken = new Set();
function checkName(name) {
  if (!/^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/.test(name || "")) throw new Refused("Use letters, numbers and dashes in the name.");
  if (everywhere().some((g) => g.name === name)) throw new Refused(`There already is a guest named ${name}.`);
}
function turn(g, on) {
  g.status = on ? "running" : "stopped";
  g.ip = on ? `192.168.1.${g.id % 250}` : null;
  g.cpu = on ? 8 : 0;
  g.memory_used = on ? g.memory * 0.35 : 0;
}
const mustBeOff = (g) => { if (g.status !== "stopped") throw new Refused(`Shut ${g.name} down first.`); };
const appOf = (g) => CATALOG.find((c) => c.id === g.app) || { id: g.app, name: g.name, settings: [{ type: "port", default: 80 }] };
const secret = () => [...crypto.getRandomValues(new Uint8Array(9))].map((b) => (b % 36).toString(36)).join("");
function installed(m) {
  return m.guests.filter((g) => g.app).map((g) => {
    const app = appOf(g), mine = appSettings.get(g.id) || {}, port = Object.values(mine)[0] || app.settings?.find((s) => s.type === "port")?.default || 80;
    return { ...app, id: String(g.id), app: g.app, guest: g.name, state: g.status, port, env: app.settings?.some((s) => s.type === "secret") ? { ADMIN_PASSWORD: "sample-only" } : {}, url: `${app.scheme || "http"}://192.168.1.${g.id % 250}:${port}` };
  });
}
const members = () => cluster.map((m) => ({ id: m.id, name: m.node.hostname, address: m.address, me: m === first, online: true, error: null, version: VERSION, node: m.node, guests: m.guests, storages: storages(m) }));
const storages = (m) => ["local", ...m.pools.map((p) => p.name)];
const inCluster = () => (cluster.length > 1 ? { me: first.id, members: members() } : null);
let last = 0;
function live() { // numbers that move a little, like on a real server
  if (Date.now() - last < 2500) return;
  last = Date.now();
  for (const m of cluster) {
    m.node.uptime = Math.round(m.node.uptime + 3);
    m.node.cpu = Math.max(4, Math.min(70, m.node.cpu + Math.random() * 8 - 4));
    m.node.load = m.node.cpu / 100 * m.node.cores / 2;
    for (const g of m.guests) if (g.status === "running") g.cpu = Math.max(1, Math.min(60, g.cpu + Math.random() * 6 - 3));
  }
}
function backup(m, g, storage, job = null) {
  if (!storages(m).includes(storage)) throw new Refused("That storage was not found.");
  return task(m, `Back up ${g.name}`, ["Taking a snapshot", "Copying the data", "Checking the backup"], () => {
    m.backups.unshift({ guest: g.id, kind: g.kind, guest_name: g.name, time: now(), size: g.kind === "vm" ? g.disk_used * 0.45 : GB / 5, job, name: `${g.id}-backup-${Date.now()}`, storage });
    return "Backup is ready";
  });
}

// --- answers -------------------------------------------------------------
const routes = [];
const on = (method, path, work) => routes.push([method, new RegExp(`^${path.replace(/:(\w+)/g, "(?<$1>[^/]+)")}$`), work]);

on("POST", "/login", (_m, _p, body) => {
  if (body.password !== "demo") throw new Refused("The password in this demo is: demo", 403);
  signedIn = true;
  return { ok: true, user: "root" };
});
on("POST", "/logout", () => { signedIn = false; return {}; });
on("POST", "/account/totp", () => { throw new Refused("Two-factor sign-in works on a real server, but not in this demo."); });
on("GET", "/overview", (m) => {
  live();
  return { user: "root", role: "admin", totp: false, cluster: inCluster(), storages: storages(m), node: { ...m.node, time: now() },
    updates: { version: null, packages: m === first ? updates.packages.length : 0 }, guests: m.guests, tasks: m.tasks };
});

on("GET", "/cluster", () => ({ fingerprint: "3DFA 0C1B 9E42 77A0 5B18 C6D3 20FE 814C", cluster: inCluster() }));
on("POST", "/cluster/look", () => { throw new Refused("The demo has no other server to add. rexer-02 is already in the cluster."); });
on("PATCH", "/cluster/members/:id", (_m, p, body) => { cluster.find((m) => m.id === p.id).address = body.address; return {}; });
on("DELETE", "/cluster/members/:id", (_m, p) => { cluster = cluster.filter((m) => m.id !== p.id); return { told: true }; });
on("POST", "/cluster/leave", () => { cluster = [first]; return {}; });

on("GET", "/containers/images", () => ({ debian: ["trixie", "bookworm"], ubuntu: ["noble", "jammy"], alpine: ["edge", "3.22"], fedora: ["43"] }));
on("POST", "/vms", (m, _p, b) => {
  checkName(b.name);
  const g = guest(freeId(100), "vm", b.name, { status: "stopped", iso: b.iso || null, os: b.os, firmware: b.firmware, cores: b.cores, memory: b.memory * 2 ** 20, disk_size: b.disk * GB, disk_used: GB / 50, autostart: b.autostart, cpu_type: b.cpu_type, storage: b.storage });
  m.guests.push(g);
  if (b.start) turn(g, true);
  return { id: g.id };
});
on("POST", "/containers", (m, _p, b) => {
  checkName(b.name);
  const id = freeId(200);
  return task(m, `Create container ${b.name}`, [`Downloading ${b.distro} ${b.release}`, "Unpacking", "Starting"], () => {
    const g = guest(id, "container", b.name, { status: "stopped", cores: b.cores, memory: b.memory * 2 ** 20, autostart: b.autostart });
    m.guests.push(g);
    if (b.start) turn(g, true);
    return "Container is ready";
  });
});
for (const kind of ["vms", "containers"]) {
  const base = `/${kind}/:gid`;
  on("PATCH", base, (m, { g }, b) => {
    if (b.name && b.name !== g.name) { checkName(b.name); g.name = b.name; }
    if (b.pci) { mustBeOff(g); g.pci = b.pci; return {}; }
    if (g.kind === "vm" && (b.cores !== g.cores || b.memory !== Math.round(g.memory / 2 ** 20) || b.cpu_type !== g.cpu_type)) mustBeOff(g);
    Object.assign(g, { cores: b.cores, memory: b.memory * 2 ** 20, autostart: b.autostart }, g.kind === "vm" ? { iso: b.iso || null, cpu_type: b.cpu_type } : {});
    g.memory_used = Math.min(g.memory_used, g.memory * 0.9);
    return {};
  });
  on("DELETE", base, (m, { g }) => { mustBeOff(g); m.guests = m.guests.filter((x) => x !== g); return {}; });
  on("POST", `${base}/action`, async (_m, { g }, b) => { await wait(500); if (b.action === "reboot") g.cpu = 45; else turn(g, b.action === "start"); return {}; });
  on("POST", `${base}/move`, (m, { g }, b) => {
    const to = cluster.find((x) => x.id === b.node), alive = b.mode === "live", was = g.status === "running";
    if (!to || to === m) throw new Refused("Choose another server.");
    if (g.pci.length) throw new Refused("Take its PCI devices away first. They cannot move along.");
    if (was && !alive) turn(g, false);
    return task(m, `Move ${g.name} to ${to.node.hostname}`, ["Checking both servers", "Copying the disk", alive ? "Copying the memory while it runs" : "Copying the settings", "Starting on the other server"], () => {
      m.guests = m.guests.filter((x) => x !== g);
      to.guests.push(g);
      to.snapshots[g.id] = m.snapshots[g.id]; to.firewalls[g.id] = m.firewalls[g.id];
      g.storage = b.storage;
      if (was) turn(g, true);
      return `${g.name} is now on ${to.node.hostname}`;
    }, 1600);
  });
  on("GET", `${base}/snapshots`, (m, { g }) => m.snapshots[g.id] || []);
  on("POST", `${base}/snapshots`, (m, { g }, b) => {
    const all = (m.snapshots[g.id] ||= []);
    if (!/^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(b.name)) throw new Refused("Use letters, numbers, dashes and dots in the name.");
    if (all.some((s) => s.name === b.name)) throw new Refused("There already is a snapshot with that name.");
    return task(m, `Snapshot ${b.name} of ${g.name}`, ["Saving the disk"], () => { all.push({ name: b.name, time: now() }); return "Snapshot is ready"; });
  });
  on("POST", `${base}/snapshots/:snap/restore`, (m, { g, snap }) => { mustBeOff(g); return task(m, `Go back to ${snap} on ${g.name}`, ["Putting the disk back"], () => "Done"); });
  on("DELETE", `${base}/snapshots/:snap`, (m, { g, snap }) => { m.snapshots[g.id] = m.snapshots[g.id].filter((s) => s.name !== snap); return {}; });
  on("GET", `${base}/firewall`, (m, { g }) => m.firewalls[g.id] || { enabled: false, rules: [] });
  on("PUT", `${base}/firewall`, (m, { g }, b) => { m.firewalls[g.id] = { enabled: b.enabled, rules: b.rules }; return {}; });
  on("POST", `${base}/backup`, (m, { g }, b) => backup(m, g, b.storage));
}

on("GET", "/apps", (m) => ({ catalog: CATALOG, installed: installed(m), vm: null }));
function deploy(m, app, name, settings) {
  let free = name;
  for (let n = 2; everywhere().some((g) => g.name === free); n++) free = `${name}-${n}`;
  const id = freeId(200);
  return task(m, `Install ${app}`, ["Copying the Debian base", "Starting its container", "Downloading the app", "Starting the app"], () => {
    m.guests.push(guest(id, "container", free, { app: name, memory: 2 * GB, memory_used: GB / 2 }));
    appSettings.set(id, settings);
    return `${app} is ready at ${installed(m).find((i) => i.id === String(id)).url}`;
  }, 1500);
}
on("POST", "/apps/custom", (m, _p, b) => {
  if (!/^\s*services:/m.test(b.compose)) throw new Refused("The compose file needs a services section.");
  return deploy(m, b.name, b.name, b.port ? { WEB_PORT: b.port } : {});
});
on("POST", "/apps/:app/deploy", (m, p, b) => { const app = CATALOG.find((c) => c.id === p.app); return deploy(m, app.name, app.id, b.settings); });
const appGuest = (m, id) => m.guests.find((g) => String(g.id) === id);
on("POST", "/apps/:app/action", (m, p, b) => {
  const g = appGuest(m, p.app), words = { start: "Start", stop: "Stop", restart: "Restart", update: "Update" };
  return task(m, `${words[b.action]} ${appOf(g).name}`, b.action === "update" ? ["Downloading the newest version", "Starting it"] : ["Working"], () => { turn(g, b.action !== "stop"); return "Done"; });
});
on("GET", "/apps/:app/logs", (m, p) => { const g = appGuest(m, p.app); return { text: g.status === "running" ? `${g.name}-1  | Starting ${appOf(g).name}\n${g.name}-1  | Ready for connections\n` : "" }; });
on("DELETE", "/apps/:app", (m, p) => { const g = appGuest(m, p.app); return task(m, `Remove ${appOf(g).name}`, ["Deleting its container"], () => { m.guests = m.guests.filter((x) => x !== g); return "Removed"; }); });

on("GET", "/storage", (m) => ({ isos: m.isos, pools: [{ name: "local", kind: "folder", total: m.node.disk, used: m.node.disk_used },
  ...m.pools.map((p) => ({ ...p, detail: `  pool: ${p.name}\n state: ONLINE\n  scan: ${p.scan || "none requested"}\nerrors: No known data errors` }))],
  disks: m.guests.filter((g) => g.kind === "vm").map((g) => ({ name: `${g.id}.qcow2`, storage: g.storage, used: g.disk_used })) }));
on("POST", "/isos", (m, _p, b) => {
  const name = decodeURIComponent(b.url.split("/").pop() || "").replace(/[^A-Za-z0-9._+-]/g, "-");
  if (!/\.(iso|img)$/.test(name)) throw new Refused("The address must end in .iso or .img.");
  return task(m, `Download ${name}`, ["This is a demo, so nothing is really downloaded", "Checking the file"], () => { m.isos.push({ name, size: 0.9 * GB }); return "Image is ready"; });
});
on("DELETE", "/isos/:iso", (m, p) => { m.isos = m.isos.filter((i) => i.name !== decodeURIComponent(p.iso)); return {}; });
on("GET", "/disks", (m) => (m === first ? spare : []));
on("POST", "/pools", (m, _p, b) => {
  const need = { stripe: 1, mirror: 2, raidz1: 3, raidz2: 4 }[b.layout];
  if (b.disks.length < need) throw new Refused(`Choose at least ${need} ${need === 1 ? "disk" : "disks"} for this layout.`);
  if (storages(m).includes(b.name)) throw new Refused("There already is storage with that name.");
  m.pools.push({ name: b.name, kind: "zfs", total: 4000 * GB * (b.layout === "stripe" ? b.disks.length : 1), used: GB / 100, health: "ONLINE" });
  spare = spare.filter((d) => !b.disks.includes(d.path));
  return {};
});
on("POST", "/pools/:pool/scrub", (m, p) => { m.pools.find((x) => x.name === p.pool).scan = "scrub repaired 0B with 0 errors"; return {}; });
on("DELETE", "/pools/:pool", (m, p) => {
  if (m.guests.some((g) => g.storage === p.pool) || m.backups.some((b) => b.storage === p.pool)) throw new Refused("The pool still holds VM disks or backups.");
  m.pools = m.pools.filter((x) => x.name !== p.pool);
  return {};
});

on("GET", "/backups", (m) => ({ jobs: m.jobs, backups: m.backups }));
on("DELETE", "/backups/:storage/:name", (m, p) => { m.backups = m.backups.filter((b) => b.name !== p.name); return {}; });
on("POST", "/backups/restore", (m, _p, b) => {
  const from = m.backups.find((x) => x.name === b.name), old = m.guests.find((g) => g.id === from.guest);
  if (!b.copy && old) mustBeOff(old);
  const id = b.copy ? freeId(from.kind === "vm" ? 100 : 200) : from.guest;
  return task(m, `Restore ${from.guest_name}`, ["Checking the backup", "Copying the data back"], () => {
    if (b.copy || !old) m.guests.push(guest(id, from.kind, b.copy ? `${from.guest_name}-copy-${id}` : from.guest_name, { status: "stopped", storage: b.target || "local" }));
    return "Restored";
  });
});
on("POST", "/backup-jobs", (m, _p, b) => { m.jobs.push({ ...b, id: `j${++count}`, last: null, result: null }); return {}; });
on("PATCH", "/backup-jobs/:job", (m, p, b) => { Object.assign(m.jobs.find((j) => j.id === p.job), b); return {}; });
on("DELETE", "/backup-jobs/:job", (m, p) => { m.jobs = m.jobs.filter((j) => j.id !== p.job); return {}; });
on("POST", "/backup-jobs/:job/run", (m, p) => {
  const job = m.jobs.find((j) => j.id === p.job);
  for (const g of m.guests) if (job.guests === "all" || job.guests.includes(g.id)) backup(m, g, job.storage, job.id);
  job.result = { text: "OK", ok: true, time: now() };
  return {};
});

on("GET", "/network", (m) => ({ gateway: "192.168.1.1", interfaces: [
  { name: "enp3s0", mac: "52:54:00:aa:00:01", up: true, bridge: "vmbr0", is_bridge: false, guest: false, addresses: [] },
  { name: "vmbr0", mac: "52:54:00:aa:00:01", up: true, bridge: null, is_bridge: true, guest: false, addresses: [`${m.address}/24`] },
  ...m.guests.filter((g) => g.status === "running").map((g) => ({ name: `tap${g.id}`, mac: g.mac, up: true, bridge: "vmbr0", is_bridge: false, guest: true, addresses: [] }))] }));
on("GET", "/firewall", (m) => ({ ...m.firewall, you: "192.168.1.20" }));
on("PUT", "/firewall", (m, _p, b) => { m.firewall = { enabled: b.enabled, source: b.source || "", rules: b.rules }; return {}; });
on("GET", "/users", () => users);
on("POST", "/users", (_m, _p, b) => {
  if (users.some((u) => u.name === b.name)) throw new Refused("There already is a user with that name.");
  users.push({ name: b.name, role: b.role, totp: false });
  return {};
});
on("PATCH", "/users/:user", (_m, p, b) => { const u = users.find((x) => x.name === p.user); if (b.role) u.role = b.role; if (b.reset_totp) u.totp = false; return {}; });
on("DELETE", "/users/:user", (_m, p) => { users.splice(users.findIndex((u) => u.name === p.user), 1); return {}; });

on("GET", "/system", (m) => ({ updates: m === first ? updates : { ...updates, packages: [], running: false, log: [], result: null }, passthrough: { iommu: true, iommu_set: true, missing: [], restart: devices.some((d) => d.reserved !== d.ready),
  devices: devices.map((d) => ({ ...d, vm: m.guests.find((g) => g.pci.includes(d.address))?.name || null })) } }));
on("PUT", "/passthrough/:address", (m, p, b) => {
  const d = devices.find((x) => x.address === p.address);
  return task(m, `${b.reserve ? "Reserve" : "Give back"} ${d.name}`, ["Preparing the next start"], () => { for (const x of devices) if (x === d || d.with.includes(x.name)) x.reserved = b.reserve; return "Restart the server to finish"; });
});
on("POST", "/updates/check", async () => { await wait(700); updates.checked = now(); return {}; });
on("PUT", "/updates/settings", (_m, _p, b) => { updates.auto = b.auto; if ("token" in b) updates.token = Boolean(b.token); return {}; });
on("POST", "/updates/install", async () => {
  Object.assign(updates, { running: true, log: ["Reading package lists", `Upgrading ${updates.packages.join(", ")}`] });
  setTimeout(() => Object.assign(updates, { running: false, result: true, packages: [] }), 6000);
  return {};
});
on("POST", "/power", (m, _p, b) => {
  if (b.action === "poweroff") throw new Refused("The demo server cannot be turned off, but it can restart.");
  return task(m, `Restart ${m.node.hostname}`, ["Shutting down the guests", "Restarting", "Starting the guests"], () => { m.node.uptime = 5; for (const d of devices) d.ready = d.reserved; return "The server is back"; });
});

async function answer(method, address, body) {
  let path = address.replace(/^.*?\/api/, "").replace(/[?#].*$/, ""), m = first;
  await wait(60);
  const other = path.match(/^\/nodes\/([^/]+)(\/.*)$/);
  if (other) {
    path = other[2];
    m = cluster.find((x) => x.id === other[1]);
    if (!m) throw new Refused("That server is not in the cluster.", 502);
  }
  if (!signedIn && path !== "/login") throw new Refused("Sign in first.", 401);
  for (const [verb, pattern, work] of routes) {
    const hit = verb === method && path.match(pattern);
    if (!hit) continue;
    const params = { ...hit.groups };
    if (params.gid) {
      params.g = m.guests.find((g) => String(g.id) === params.gid);
      if (!params.g) throw new Refused("That guest was not found.", 404);
    }
    return structuredClone(await work(m, params, body || {}));
  }
  throw new Refused("This is not part of the demo.", 404);
}

// --- take the place of the network ---------------------------------------
window.fetch = async (address, options = {}) => {
  let status = 200, data;
  try { data = await answer(options.method || "GET", String(address), options.body && JSON.parse(options.body)); }
  catch (err) { status = err.status || 500; data = { error: err.message }; }
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
};
window.XMLHttpRequest = class { // uploads: only the name and size of the file are looked at
  upload = {};
  open(_method, address) { this.address = address; }
  setRequestHeader() {}
  async send(file) {
    for (let part = 1; part <= 5; part++) { await wait(180); this.upload.onprogress?.({ loaded: part, total: 5 }); }
    const m = cluster.find((x) => this.address.includes(`/nodes/${x.id}/`)) || first;
    if (this.address.includes("/updates/")) { this.status = 400; this.responseText = JSON.stringify({ error: "The demo cannot install update files." }); }
    else { m.isos.push({ name: decodeURIComponent(this.address.split("/").pop()), size: file.size }); this.status = 200; this.responseText = "{}"; }
    this.onload();
  }
};
window.WebSocket = class {
  constructor(address) {
    this.readyState = 0;
    const m = cluster.find((x) => address.includes(`/nodes/${x.id}/`)) || first;
    const g = m.guests.find((x) => address.endsWith(`/container/${x.id}`));
    setTimeout(() => {
      if (this.readyState === 3) return;
      this.readyState = 1;
      this.onopen?.();
      this.shell = shell(m, g, (text) => this.onmessage?.({ data: new TextEncoder().encode(text.replace(/\n/g, "\r\n")).buffer }), () => this.close());
    }, 200);
  }
  send(data) { if (typeof data !== "string") this.shell?.(new TextDecoder().decode(data)); }
  close() { if (this.readyState === 3) return; this.readyState = 3; setTimeout(() => this.onclose?.(), 0); }
};

// --- a small shell -------------------------------------------------------
function shell(m, g, say, end) {
  const host = g ? g.name : m.node.hostname, gb = (n) => `${(n / GB).toFixed(1)}G`, pad = (rows) => rows.map((r) => r.map((c, i) => (i === r.length - 1 ? String(c) : String(c).padEnd(Math.max(...rows.map((x) => String(x[i]).length)) + 2))).join("")).join("\n");
  const files = { "/root": ["notes.txt"], "/": ["bin", "etc", "home", "root", "usr", "var"], "/etc": ["hostname", "os-release"], "/var": ["lib", "log"], "/home": [], "/usr": ["bin", "lib"], "/var/log": [], "/var/lib": g ? [] : ["rexeros"], ...(g ? {} : { "/var/lib/rexeros": ["isos", "vms"], "/var/lib/rexeros/isos": m.isos.map((i) => i.name), "/var/lib/rexeros/vms": m.guests.filter((x) => x.kind === "vm").map((x) => `${x.id}.qcow2`) }) };
  const texts = { "/root/notes.txt": "Hello! This terminal is a pretend one, so try whatever you like.", "/etc/hostname": host, "/etc/os-release": `PRETTY_NAME="${g ? "Debian GNU/Linux 13 (trixie)" : `RexerOS ${VERSION} (Debian 13)`}"\nID=debian` };
  let cwd = "/root", line = "", past = [], back = 0;
  const full = (p = "~") => { const parts = []; for (const s of (p.startsWith("~") ? `/root${p.slice(1)}` : p.startsWith("/") ? p : `${cwd}/${p}`).split("/")) { if (s === "..") parts.pop(); else if (s && s !== ".") parts.push(s); } return `/${parts.join("/")}`; };
  const prompt = () => say(`\x1b[1;32mroot@${host}\x1b[0m:\x1b[1;34m${cwd.replace(/^\/root/, "~")}\x1b[0m# `);
  const HOST = {
    virsh: (a) => (a[0] === "list" ? pad([["Id", "Name", "State"], ...m.guests.filter((x) => x.kind === "vm" && (a.includes("--all") || x.status === "running")).map((x) => [x.id, x.name, x.status === "running" ? "running" : "shut off"])]) : "Try: virsh list --all"),
    "lxc-ls": () => pad([["NAME", "STATE", "IPV4"], ...m.guests.filter((x) => x.kind !== "vm").map((x) => [x.name, x.status.toUpperCase(), x.ip || "-"])]),
    zpool: () => (m.pools.length ? pad([["NAME", "SIZE", "ALLOC", "HEALTH"], ...m.pools.map((p) => [p.name, gb(p.total), gb(p.used), p.health])]) : "no pools available"),
  };
  const commands = {
    help: () => `This is a demo terminal. These work:\n${Object.keys(commands).filter((c) => !["sudo", "logout"].includes(c)).sort().map((c, i) => `${i % 4 ? "" : "\n  "}${c.padEnd(10)}`).join("").slice(1)}`,
    whoami: () => "root", id: () => "uid=0(root) gid=0(root) groups=0(root)", hostname: () => host, pwd: () => cwd, date: () => new Date().toString(), echo: (a) => a.join(" ").replace(/^(["'])(.*)\1$/, "$2"),
    uname: (a) => (a[0] === "-a" ? `Linux ${host} ${m.node.kernel} #1 SMP Debian x86_64 GNU/Linux` : "Linux"),
    uptime: () => ` up ${Math.floor(m.node.uptime / 86400)} days, load average: ${[1, 0.9, 0.8].map((x) => (m.node.load * x).toFixed(2)).join(", ")}`,
    free: () => pad([["", "total", "used", "free"], ["Mem:", ...[(g || m.node).memory, (g || m.node).memory_used, (g || m.node).memory - (g || m.node).memory_used].map(gb)]]),
    df: () => pad([["Filesystem", "Size", "Used", "Mounted on"], ["/dev/sda3", gb(m.node.disk), gb(m.node.disk_used), "/"], ...(g ? [] : m.pools.map((p) => [p.name, gb(p.total), gb(p.used), `/${p.name}`]))]),
    ip: () => pad([["lo", "UNKNOWN", "127.0.0.1/8"], [g ? "eth0" : "vmbr0", "UP", `${g ? g.ip : m.address}/24`]]),
    ls: (a) => { const p = full(a.find((x) => !x.startsWith("-")) || "."); if (!files[p]) return texts[p] ? p : `ls: cannot access '${p}': No such file or directory`; return files[p].join("  "); },
    cd: (a) => { const p = full(a[0]); if (!files[p]) return `bash: cd: ${a[0]}: No such file or directory`; cwd = p; return ""; },
    cat: (a) => a.map((f) => texts[full(f)] ?? `cat: ${f}: ${files[full(f)] ? "Is a directory" : "No such file or directory"}`).join("\n"),
    apt: () => "All packages are up to date.", ping: (a) => (a[0] ? `The demo has no network, so ${a[0]} cannot answer.` : "ping: usage error: Destination address required"),
    history: () => past.map((c, i) => `${String(i + 1).padStart(4)}  ${c}`).join("\n"), rm: () => "Nice try! Nothing is deleted in the demo.",
    neofetch: () => `\x1b[1;32m  ____  \x1b[0m   root@${host}\n\x1b[1;32m |  _ \\ \x1b[0m   OS: ${g ? "Debian 13" : `RexerOS ${VERSION}`}\n\x1b[1;32m | |_) |\x1b[0m   Kernel: ${m.node.kernel}\n\x1b[1;32m |  _ < \x1b[0m   CPU: ${m.node.cpu_model} (${(g || m.node).cores})\n\x1b[1;32m |_| \\_\\\x1b[0m   Memory: ${gb((g || m.node).memory_used)} / ${gb((g || m.node).memory)}`,
    clear: () => { say("\x1b[2J\x1b[3J\x1b[H"); return ""; }, exit: () => null, logout: () => null, sudo: (a) => run(a.join(" ")), ...(g ? {} : HOST),
  };
  function run(text) {
    const [name, ...rest] = text.split(/\s+/).filter(Boolean);
    if (!name) return "";
    return Object.hasOwn(commands, name) ? commands[name](rest) : `bash: ${name}: command not found. Type help to see what the demo knows.`;
  }
  const swap = (text) => { say("\b \b".repeat(line.length) + text); line = text; };
  say(`\x1b[2mDemo terminal. Nothing here is real. Type \x1b[0mhelp\x1b[2m to see the commands.\x1b[0m\n`);
  prompt();
  return (input) => {
    for (const key of input.replace(/\x1b\[20[01]~/g, "").match(/\x1b\[[A-Z]|\x1b?[^]/gu) || []) {
      if (key === "\r" || key === "\n") {
        say("\n");
        const text = line.trim();
        line = "";
        if (text) past.push(text);
        back = past.length;
        const out = run(text);
        if (out === null) return say("logout\n"), end();
        if (out) say(`${out}\n`);
        prompt();
      } else if (key === "\x7f") { if (line) { line = line.slice(0, -1); say("\b \b"); } }
      else if (key === "\x03") { say("^C\n"); line = ""; prompt(); }
      else if (key === "\x04") { if (!line) return say("logout\n"), end(); }
      else if (key === "\x0c") { say("\x1b[2J\x1b[H"); prompt(); say(line); }
      else if (key === "\x1b[A" || key === "\x1b[B") { back = Math.max(0, Math.min(past.length, back + (key === "\x1b[A" ? -1 : 1))); swap(past[back] || ""); }
      else if (key >= " " && key !== "\x7f" && !key.startsWith("\x1b")) { line += key; say(key); }
    }
  };
}

// An app's address leads nowhere here, so say what it would do.
addEventListener("click", (event) => {
  const link = event.target.closest?.('a[target="_blank"]');
  if (!link || !link.hostname.startsWith("192.168.")) return;
  event.preventDefault();
  const note = document.createElement("div");
  note.className = "toast";
  note.textContent = "On a real server, this opens the app. The demo has no real apps behind it.";
  document.getElementById("toasts").append(note);
  setTimeout(() => note.remove(), 4500);
}, true);
