"""Virtual machines, run by libvirt/QEMU. The libvirt domain name is the VM ID."""
import asyncio
import json
import os
import shutil
import time
import xml.etree.ElementTree as ET

from .util import (ApiError, BRIDGE, DATA_DIR, check_choice, check_int, check_iso,
                   check_name, run)

try:
    import libvirt
except ImportError:  # unit tests run without it
    libvirt = None

IMAGES = f"{DATA_DIR}/images"
ISOS = f"{DATA_DIR}/isos"
OS_TYPES = ("linux", "windows", "other")
FIRMWARE = ("bios", "uefi")
NVRAM = "/var/lib/libvirt/qemu/nvram"
TPM = "/var/lib/libvirt/swtpm"
NS = "https://rexeros.local/vm/1"
# What every 64-bit processor since about 2011 can do, so that VMs can move between different ones.
PORTABLE = ("aes", "pclmuldq", "pni", "popcnt", "ssse3", "sse4.1", "sse4.2")


def build_xml(vmid, spec, kvm=True):
    """Domain XML for a validated spec."""
    windows = spec["os"] == "windows"
    disk_bus, nic = ("sata", "e1000e") if windows else ("virtio", "virtio")
    dom = ET.Element("domain", type="kvm" if kvm else "qemu")

    def add(parent, tag, text=None, **attrs):
        node = ET.SubElement(parent, tag, attrs)
        if text is not None:
            node.text = str(text)
        return node

    add(dom, "name", vmid)
    add(dom, "title", spec["name"])
    meta = add(dom, "metadata")
    ET.SubElement(meta, f"{{{NS}}}vm", os=spec["os"], role=spec.get("role", "user"))
    add(dom, "memory", spec["memory"], unit="MiB")
    add(dom, "vcpu", spec["cores"])
    os_node = add(dom, "os", **({"firmware": "efi"} if spec["firmware"] == "uefi" else {}))
    add(os_node, "type", "hvm", arch="x86_64", machine="q35")
    if spec["firmware"] == "uefi" and not windows:  # Secure Boot would refuse systems without Microsoft's signature
        add(add(os_node, "firmware"), "feature", enabled="no", name="enrolled-keys")
    features = add(dom, "features")
    add(features, "acpi")
    add(features, "apic")
    if windows and kvm:
        hyperv = add(features, "hyperv")
        add(hyperv, "relaxed", state="on")
        add(hyperv, "vapic", state="on")
        add(hyperv, "spinlocks", state="on", retries="8191")
    set_cpu_type(dom, "portable" if spec.get("cpu_type") == "portable" else "host" if kvm else "maximum")
    clock = add(dom, "clock", offset="localtime" if windows else "utc")
    if windows and kvm:
        add(clock, "timer", name="hypervclock", present="yes")
    add(dom, "on_poweroff", "destroy")
    add(dom, "on_reboot", "restart")
    add(dom, "on_crash", "destroy")

    dev = add(dom, "devices")
    disk = add(dev, "disk", type="file", device="disk")
    add(disk, "driver", name="qemu", type="qcow2", discard="unmap")
    add(disk, "source", file=spec["disk_path"])
    add(disk, "target", dev="vda" if disk_bus == "virtio" else "sda", bus=disk_bus)
    add(disk, "boot", order="1")
    cd = add(dev, "disk", type="file", device="cdrom")
    add(cd, "driver", name="qemu", type="raw")
    if spec.get("iso"):
        add(cd, "source", file=f"{ISOS}/{spec['iso']}")
    add(cd, "target", dev="sdb", bus="sata")
    add(cd, "readonly")
    add(cd, "boot", order="2")
    if spec.get("seed_path"):
        seed = add(dev, "disk", type="file", device="disk")
        add(seed, "driver", name="qemu", type="raw")
        add(seed, "source", file=spec["seed_path"])
        add(seed, "target", dev="vdb", bus="virtio")
        add(seed, "readonly")
    net = add(dev, "interface", type="bridge")
    add(net, "source", bridge=BRIDGE)
    add(net, "target", dev=f"vm{vmid}")  # a fixed name, which the firewall relies on
    add(net, "model", type=nic)
    channel = add(dev, "channel", type="unix")
    add(channel, "target", type="virtio", name="org.qemu.guest_agent.0")
    # Debian's cloud images hang at boot without a serial port.
    add(add(dev, "serial", type="pty"), "target", port="0")
    add(dev, "input", type="tablet", bus="usb")
    graphics = add(dev, "graphics", type="vnc")
    add(graphics, "listen", type="socket")
    video = add(dev, "video")
    add(video, "model", type="vga" if windows else "virtio")
    if windows:
        tpm = add(dev, "tpm", model="tpm-crb")
        add(tpm, "backend", type="emulator", version="2.0")
    balloon = add(dev, "memballoon", model="virtio")
    add(balloon, "stats", period="5")
    rng = add(dev, "rng", model="virtio")
    add(rng, "backend", "/dev/urandom", model="random")
    return ET.tostring(dom, encoding="unicode")


def set_cpu_type(root, kind):
    cpu = root.find("cpu")
    if cpu is None:
        cpu = ET.SubElement(root, "cpu")
    topology = cpu.find("topology")
    cpu.clear()
    if kind == "portable":
        cpu.attrib.update(mode="custom", match="exact", check="none")
        ET.SubElement(cpu, "model", fallback="forbid").text = "qemu64"
        for name in PORTABLE:
            ET.SubElement(cpu, "feature", policy="require", name=name)
    else:
        cpu.set("mode", "maximum" if kind == "maximum" else "host-passthrough")
    if topology is not None:
        cpu.append(topology)


def moved_xml(text, number, disk):
    """The definition of a VM for the server it moves to."""
    root = ET.fromstring(text)
    for node in root.findall("devices/disk[@device='disk']"):
        node.find("source").set("file", disk)
    target = root.find("devices/interface/target")
    if target is not None:
        target.set("dev", f"vm{number}")
    nvram = root.find("os/nvram")
    if nvram is not None and nvram.text:
        nvram.text = f"{NVRAM}/{number}_VARS.fd"
    return ET.tostring(root, encoding="unicode")


def pci_devices(root):
    """Addresses of the PCI devices given to a VM."""
    parts = [n.attrib for n in root.findall("devices/hostdev[@type='pci']/source/address")]
    return ["{:04x}:{:02x}:{:02x}.{:x}".format(*(int(p[k], 16) for k in ("domain", "bus", "slot", "function")))
            for p in parts]


def set_pci_devices(root, addresses):
    dev = root.find("devices")
    for node in dev.findall("hostdev[@type='pci']"):
        dev.remove(node)
    for address in addresses:
        domain, bus, rest = address.split(":")
        slot, function = rest.split(".")
        # vfio-pci already holds the device, so libvirt does not manage its driver.
        node = ET.SubElement(dev, "hostdev", mode="subsystem", type="pci", managed="no")
        ET.SubElement(ET.SubElement(node, "source"), "address", domain=f"0x{domain}", bus=f"0x{bus}", slot=f"0x{slot}",
                      function=f"0x{function}")


def parse_create(body):
    """Check a request for a new VM."""
    iso = body.get("iso") or None
    os_type = check_choice(body.get("os", "linux"), OS_TYPES, "System type")
    return {
        "name": check_name(body.get("name")),
        "os": os_type,
        "firmware": check_choice(body.get("firmware", "uefi" if os_type == "windows" else "bios"),
                                 FIRMWARE, "Firmware"),
        "cores": check_int(body, "cores", 1, 128, 2),
        "memory": check_int(body, "memory", 128, 4 * 1024 * 1024, 2048),
        "disk": check_int(body, "disk", 1, 65536, 32),
        "iso": check_iso(iso) if iso else None,
        "cpu_type": check_choice(body.get("cpu_type", "host"), ("host", "portable"), "Processor type"),
        "storage": str(body.get("storage") or "local"),
        "autostart": bool(body.get("autostart", False)),
        "start": bool(body.get("start", True)),
    }


class VMs:
    def __init__(self, storages=None):
        self.storages = storages
        self._last = {}
        self._conn = None
        self._cpu = {}

    # Everything named _sync_* blocks, so it only runs in a worker thread.
    def _connect(self):
        if libvirt is None:
            raise ApiError("Virtualization is not available on this server.", 503)
        if self._conn is None or not self._conn.isAlive():
            libvirt.registerErrorHandler(lambda *_: None, None)
            self._conn = libvirt.open("qemu:///system")
        return self._conn

    def _domain(self, vmid):
        try:
            return self._connect().lookupByName(str(vmid))
        except libvirt.libvirtError:
            raise ApiError(f"There is no VM with ID {vmid}.", 404) from None

    async def _call(self, func, *args):
        try:
            return await asyncio.to_thread(func, *args)
        except ApiError:
            raise
        except Exception as err:
            if libvirt is not None and isinstance(err, libvirt.libvirtError):
                raise ApiError(err.get_error_message() or str(err), 500) from None
            raise

    def _describe(self, dom):
        root = ET.fromstring(dom.XMLDesc())
        meta = root.find(f"metadata/{{{NS}}}vm")
        state = dom.state()[0]
        running = state in (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_BLOCKED,
                            libvirt.VIR_DOMAIN_SHUTDOWN)
        status = "running" if running else "paused" if state == libvirt.VIR_DOMAIN_PAUSED else "stopped"
        cores = int(root.findtext("vcpu"))
        memory = int(root.findtext("memory")) // 1024
        disk = root.find("devices/disk[@device='disk']/source")
        iso = root.find("devices/disk[@device='cdrom']/source")
        info = {
            "id": int(dom.name()), "kind": "vm", "name": root.findtext("title") or dom.name(),
            "status": status, "os": meta.get("os") if meta is not None else "other",
            "role": meta.get("role") if meta is not None else "user",
            "cores": cores, "memory": memory * 1048576, "autostart": bool(dom.autostart()),
            "iso": os.path.basename(iso.get("file", "")) or None if iso is not None else None,
            "firmware": "uefi" if root.find("os/loader") is not None
                        or root.find("os").get("firmware") == "efi" else "bios",
            "bridge": root.find("devices/interface/source").get("bridge"),
            "mac": root.find("devices/interface/mac").get("address"),
            "iface": root.find("devices/interface/target").get("dev")
                     if status != "stopped" and root.find("devices/interface/target") is not None else None,
            "pci": pci_devices(root),
            "cpu_type": "portable" if root.find("cpu[@mode='custom']") is not None else "host",
            "disk_path": disk.get("file") if disk is not None else None,
            "cpu": 0.0, "memory_used": 0, "disk_size": 0, "disk_used": 0, "ip": None, "uptime": 0,
        }
        if disk is not None:
            try:
                size, used, _ = dom.blockInfo(disk.get("file"))
                info["disk_size"], info["disk_used"] = size, used
            except libvirt.libvirtError:
                pass
        if status == "running":
            now, ns = time.monotonic(), dom.info()[4]
            last = self._cpu.get(dom.name())
            if last and now > last[0] and ns >= last[1]:
                info["cpu"] = round(min(100.0, (ns - last[1]) / 1e7 / (now - last[0]) / cores), 1)
            self._cpu[dom.name()] = (now, ns)
            stats = dom.memoryStats()
            if "available" in stats and "unused" in stats:
                info["memory_used"] = (stats["available"] - stats.get("usable", stats["unused"])) * 1024
            else:
                info["memory_used"] = min(stats.get("rss", 0) * 1024, info["memory"])
            info["ip"] = self._address(dom)
        else:
            self._cpu.pop(dom.name(), None)
        return info

    @staticmethod
    def _address(dom):
        for source in (libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT,
                       libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_ARP):
            try:
                found = dom.interfaceAddresses(source)
            except libvirt.libvirtError:
                continue
            for name, nic in found.items():
                if name.startswith(("lo", "docker", "br-", "veth")):
                    continue
                for addr in nic.get("addrs") or []:
                    if addr["type"] == libvirt.VIR_IP_ADDR_TYPE_IPV4:
                        return addr["addr"]
        return None

    def _sync_list(self):
        result = []
        for dom in self._connect().listAllDomains():
            if not dom.name().isdigit():
                continue
            try:
                found = self._last[dom.name()] = self._describe(dom)
            except libvirt.libvirtError as err:
                found = self._last.get(dom.name())
                if err.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN or not found:
                    self._last.pop(dom.name(), None)  # deleted while listing
                    continue
                # otherwise it is too busy to answer: show what was last known
            result.append(found)
        return sorted(result, key=lambda v: v["id"])

    async def list(self):
        return await self._call(self._sync_list)

    async def create(self, vmid, spec, disk_ready=False):
        path = f"{self.storages.folder(spec.get('storage', 'local'), 'images')}/{vmid}.qcow2"
        spec = {**spec, "disk_path": path}
        if spec.get("iso") and not os.path.isfile(f"{ISOS}/{spec['iso']}"):
            raise ApiError("That installation image is no longer on the server.")
        if not disk_ready:
            if os.path.exists(path):
                raise ApiError(f"A disk for VM {vmid} already exists; remove {path} first.")
            await run("qemu-img", "create", "-q", "-f", "qcow2", path, f"{spec['disk']}G")
        xml = build_xml(vmid, spec, kvm=os.path.exists("/dev/kvm"))
        try:
            await self._call(self._sync_define, xml, spec["autostart"])
        except ApiError:
            os.unlink(path)
            raise
        if spec["start"]:
            await self.action(vmid, "start")

    def _sync_define(self, xml, autostart):
        dom = self._connect().defineXML(xml)
        dom.setAutostart(1 if autostart else 0)

    async def action(self, vmid, action):
        await self._call(self._sync_action, vmid, action)

    def _sync_action(self, vmid, action):
        dom = self._domain(vmid)
        active = dom.isActive()
        if action == "start":
            if active:
                raise ApiError("The VM is already running.")
            dom.create()
        elif not active:
            raise ApiError("The VM is not running.")
        elif action == "shutdown":
            dom.shutdown()
        elif action == "reboot":
            dom.reboot()
        elif action == "stop":
            dom.destroy()
        else:
            raise ApiError("Unknown action.")

    async def update(self, vmid, body):
        """Change hardware. CPU and memory need the VM to be off."""
        change = {}
        if "cores" in body:
            change["cores"] = check_int(body, "cores", 1, 128)
        if "memory" in body:
            change["memory"] = check_int(body, "memory", 128, 4 * 1024 * 1024)
        if "name" in body:
            change["name"] = check_name(body["name"])
        if "autostart" in body:
            change["autostart"] = bool(body["autostart"])
        if "iso" in body:
            iso = body["iso"] or None
            if iso and not os.path.isfile(f"{ISOS}/{check_iso(iso)}"):
                raise ApiError("That installation image is not on the server.")
            change["iso"] = iso
        if "cpu_type" in body:
            change["cpu_type"] = check_choice(body["cpu_type"], ("host", "portable"), "Processor type")
        if "pci" in body:
            change["pci"] = body["pci"]  # checked by Passthrough.for_vm
        await self._call(self._sync_update, vmid, change)

    def _sync_update(self, vmid, change):
        dom = self._domain(vmid)
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
        active = dom.isActive()
        cores_now, mem_now = int(root.findtext("vcpu")), int(root.findtext("memory")) // 1024
        if active and (change.get("cores", cores_now) != cores_now
                       or change.get("memory", mem_now) != mem_now):
            raise ApiError("Shut the VM down before changing CPU or memory.")
        if "cpu_type" in change and (root.find("cpu[@mode='custom']") is not None) != (change["cpu_type"] == "portable"):
            if active:
                raise ApiError("Shut the VM down before changing its processor type.")
            set_cpu_type(root, change["cpu_type"])
        if "pci" in change:
            if active:
                raise ApiError("Shut the VM down before changing its devices.")
            set_pci_devices(root, change["pci"])
        if "cores" in change:
            root.find("vcpu").text = str(change["cores"])
        if "memory" in change:
            for tag in ("memory", "currentMemory"):
                node = root.find(tag)
                if node is not None:
                    node.text, node.attrib["unit"] = str(change["memory"]), "MiB"
        if "name" in change:
            title = root.find("title")
            if title is None:
                title = ET.SubElement(root, "title")
            title.text = change["name"]
        cd = root.find("devices/disk[@device='cdrom']")
        if "iso" in change and cd is not None:
            source = cd.find("source")
            if source is not None:
                cd.remove(source)
            if change["iso"]:
                ET.SubElement(cd, "source", file=f"{ISOS}/{change['iso']}")
        self._connect().defineXML(ET.tostring(root, encoding="unicode"))
        if active and "iso" in change and cd is not None:
            for extra in ("backingStore", "alias"):
                node = cd.find(extra)
                if node is not None:
                    cd.remove(node)
            dom.updateDeviceFlags(ET.tostring(cd, encoding="unicode"),
                                  libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_DEVICE_MODIFY_FORCE)
        if "autostart" in change:
            dom.setAutostart(1 if change["autostart"] else 0)

    async def delete(self, vmid):
        await self._call(self._sync_delete, vmid)

    def _sync_delete(self, vmid):
        dom = self._domain(vmid)
        if dom.isActive():
            raise ApiError("Stop the VM before deleting it.")
        root = ET.fromstring(dom.XMLDesc())
        files = [s.get("file", "") for s in root.findall("devices/disk[@device='disk']/source")]
        dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM | libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE)
        for path in files:
            if os.path.basename(path) in (f"{int(vmid)}.qcow2", f"{int(vmid)}-seed.iso") and os.path.exists(path):
                os.unlink(path)

    async def fix_names(self):
        """Give VMs made by version 0.1 the interface names the firewall uses, from their next start."""
        def work():
            for dom in self._connect().listAllDomains():
                root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
                net = root.find("devices/interface")
                if not dom.name().isdigit() or net is None:
                    continue
                target = net.find("target")
                if target is None:
                    target = ET.SubElement(net, "target")
                if target.get("dev") != f"vm{dom.name()}":
                    target.set("dev", f"vm{dom.name()}")
                    self._conn.defineXML(ET.tostring(root, encoding="unicode"))
        await self._call(work)

    # --- snapshots: kept inside the disk file, without the VM's memory ---
    async def _disk(self, vmid):
        """(disk path, is it on) for a VM."""
        def look():
            dom = self._domain(vmid)
            source = ET.fromstring(dom.XMLDesc()).find("devices/disk[@device='disk']/source")
            return source.get("file"), bool(dom.isActive())
        return await self._call(look)

    async def snapshots(self, vmid):
        path, _ = await self._disk(vmid)
        _, out = await run("qemu-img", "info", "-U", "--output=json", path)
        return [{"name": s["name"], "time": s["date-sec"]} for s in json.loads(out).get("snapshots", [])]

    def _sync_qmp(self, vmid, command, **arguments):
        import libvirt_qemu
        text = json.dumps({"execute": command, "arguments": arguments})
        reply = json.loads(libvirt_qemu.qemuMonitorCommand(self._domain(vmid), text, 0))
        if "error" in reply:
            raise ApiError(reply["error"]["desc"], 500)
        return reply["return"]

    def _sync_live_snapshot(self, vmid, path, command, name):
        nodes = self._sync_qmp(vmid, "query-named-block-nodes", flat=True)
        node = next((n["node-name"] for n in nodes if n["drv"] == "qcow2" and n["file"] == path), None)
        if not node:
            raise ApiError("The VM's disk was not found.", 500)
        dom = self._domain(vmid)
        frozen = command == "blockdev-snapshot-internal-sync" and self.sync_freeze(dom)
        try:
            self._sync_qmp(vmid, command, device=node, name=name)
        finally:
            if frozen:
                self.sync_thaw(dom)

    @staticmethod
    def sync_freeze(dom):
        """Ask the guest agent, if there is one, to put files on disk in order."""
        try:
            return dom.fsFreeze() > 0
        except libvirt.libvirtError:
            return False

    @staticmethod
    def sync_thaw(dom):
        try:
            dom.fsThaw()
        except libvirt.libvirtError:
            pass

    async def snapshot_create(self, vmid, name):
        check_name(name)
        if name.isdigit():
            raise ApiError("The name needs at least one letter.")  # digits could mean a snapshot's number
        if name in [s["name"] for s in await self.snapshots(vmid)]:
            raise ApiError("A snapshot with that name already exists.")
        path, active = await self._disk(vmid)
        if active:
            await self._call(self._sync_live_snapshot, vmid, path, "blockdev-snapshot-internal-sync", name)
        else:
            await run("qemu-img", "snapshot", "-c", name, path, timeout=600)

    async def _known_snapshot(self, vmid, name):
        if name not in [s["name"] for s in await self.snapshots(vmid)]:
            raise ApiError("There is no such snapshot.", 404)

    async def snapshot_restore(self, vmid, name):
        await self._known_snapshot(vmid, name)
        path, active = await self._disk(vmid)
        if active:
            raise ApiError("Shut the VM down before going back to a snapshot.")
        await run("qemu-img", "snapshot", "-a", name, path, timeout=600)

    async def snapshot_delete(self, vmid, name):
        await self._known_snapshot(vmid, name)
        path, active = await self._disk(vmid)
        if active:
            await self._call(self._sync_live_snapshot, vmid, path, "blockdev-snapshot-delete-internal-sync", name)
        else:
            await run("qemu-img", "snapshot", "-d", name, path, timeout=600)

    # --- backup and restore ----------------------------------------------
    async def export(self, vmid, folder, task):
        """Write everything needed to bring this VM back into an empty folder."""
        def details():
            dom = self._domain(vmid)
            text = dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE)
            return text, dom.UUIDString(), bool(dom.isActive())
        text, uuid, active = await self._call(details)
        root = ET.fromstring(text)
        with open(f"{folder}/domain.xml", "w", encoding="utf-8") as handle:
            handle.write(text)
        path, _ = await self._disk(vmid)
        source = path
        if active:
            task.say("Copying the disk while the VM runs")
            await self._call(self._sync_live_copy, vmid, f"{folder}/live.qcow2", task)
            source = f"{folder}/live.qcow2"
        task.say("Compressing")
        await run("qemu-img", "convert", "-c", "-O", "qcow2", "-o", "compression_type=zstd", source,
                  f"{folder}/disk.qcow2", timeout=24 * 3600)
        if active:
            os.unlink(source)
        nvram = root.findtext("os/nvram")
        if nvram and os.path.exists(nvram):
            shutil.copy(nvram, f"{folder}/nvram.fd")
        seed = f"{os.path.dirname(path)}/{vmid}-seed.iso"
        if os.path.exists(seed):
            shutil.copy(seed, f"{folder}/seed.iso")
        if os.path.isdir(f"{TPM}/{uuid}"):  # holds disk encryption keys of Windows guests
            await run("tar", "-C", f"{TPM}/{uuid}", "--numeric-owner", "-cf", f"{folder}/tpm.tar", ".")

    async def bundle(self, vmid, folder):
        """Everything of a VM that is off, with its snapshots, as files and links in an empty folder."""
        path, active = await self._disk(vmid)
        if active:
            raise ApiError("Shut the VM down first.")
        text = await self.definition(vmid)
        with open(f"{folder}/domain.xml", "w", encoding="utf-8") as handle:
            handle.write(text)
        root = ET.fromstring(text)
        seed = f"{os.path.dirname(path)}/{int(vmid)}-seed.iso"
        for source, name in ((path, "disk.qcow2"), (root.findtext("os/nvram"), "nvram.fd"), (seed, "seed.iso")):
            if source and os.path.exists(source):
                os.symlink(source, f"{folder}/{name}")
        tpm = f"{TPM}/{root.findtext('uuid')}"
        if os.path.isdir(tpm):
            await run("tar", "-C", tpm, "--numeric-owner", "-cf", f"{folder}/tpm.tar", ".")

    async def migrate(self, task, vmid, number, disk, sockets):
        """Move a running VM. The three sockets lead to the other server: its libvirt, and QEMU for memory and disk."""
        def details():
            dom = self._domain(vmid)
            return (dom.UUIDString(), ET.fromstring(dom.XMLDesc()).findtext("os/nvram"),
                    dom.XMLDesc(libvirt.VIR_DOMAIN_XML_MIGRATABLE | libvirt.VIR_DOMAIN_XML_SECURE),
                    dom.XMLDesc(libvirt.VIR_DOMAIN_XML_MIGRATABLE | libvirt.VIR_DOMAIN_XML_SECURE | libvirt.VIR_DOMAIN_XML_INACTIVE))
        path, _ = await self._disk(vmid)
        uuid, nvram, live, saved = await self._call(details)
        profile = f"/etc/apparmor.d/libvirt/libvirt-{uuid}"
        if os.path.exists(profile):  # a VM started before an update does not know the rule for the sockets yet
            await run("apparmor_parser", "-r", profile, check=False)

        def work():
            here = libvirt.open("qemu:///system")
            try:
                there = libvirt.open(f"qemu+unix:///system?socket={sockets}/libvirt")
                try:
                    here.lookupByName(str(vmid)).migrate3(there, {
                        libvirt.VIR_MIGRATE_PARAM_URI: f"unix://{sockets}/ram",
                        libvirt.VIR_MIGRATE_PARAM_DISKS_URI: f"unix://{sockets}/disk",
                        libvirt.VIR_MIGRATE_PARAM_DEST_NAME: str(number),
                        libvirt.VIR_MIGRATE_PARAM_DEST_XML: moved_xml(live, number, disk),
                        libvirt.VIR_MIGRATE_PARAM_PERSIST_XML: moved_xml(saved, number, disk),
                    }, libvirt.VIR_MIGRATE_LIVE | libvirt.VIR_MIGRATE_PERSIST_DEST | libvirt.VIR_MIGRATE_UNDEFINE_SOURCE
                       | libvirt.VIR_MIGRATE_NON_SHARED_DISK | libvirt.VIR_MIGRATE_AUTO_CONVERGE)
                finally:
                    there.close()
            finally:
                here.close()

        def progress():
            stats = self._domain(vmid).jobStats()
            if stats.get("data_total"):
                task.progress = min(99, round(100 * stats.get("data_processed", 0) / stats["data_total"]))

        job = asyncio.ensure_future(self._call(work))
        try:
            while not (await asyncio.wait([job], timeout=1))[0]:
                try:
                    await self._call(progress)
                except ApiError:
                    pass  # it has just left
            await job
        finally:
            task.progress = None
        for item in (path, nvram):  # it now runs on the other server, from its own copies
            if item and os.path.basename(item) in (f"{int(vmid)}.qcow2", f"{int(vmid)}_VARS.fd") and os.path.exists(item):
                os.unlink(item)
        shutil.rmtree(f"{TPM}/{uuid}", ignore_errors=True)

    def _sync_live_copy(self, vmid, target, task):
        dom = self._domain(vmid)
        disks = ET.fromstring(dom.XMLDesc()).findall("devices/disk")
        main = next(d for d in disks if d.get("device") == "disk").find("target").get("dev")
        job = ET.Element("domainbackup", mode="push")
        node = ET.SubElement(job, "disks")
        for disk in disks:
            dev = disk.find("target").get("dev")
            item = ET.SubElement(node, "disk", name=dev, backup="yes" if dev == main else "no")
            if dev == main:
                item.set("type", "file")
                ET.SubElement(item, "target", file=target)
                ET.SubElement(item, "driver", type="qcow2")
        frozen = self.sync_freeze(dom)
        try:
            dom.backupBegin(ET.tostring(job, encoding="unicode"), None)
        finally:
            if frozen:
                self.sync_thaw(dom)
        while True:
            stats = dom.jobStats()
            if stats.get("type", 0) == libvirt.VIR_DOMAIN_JOB_NONE:
                break
            if stats.get("disk_total"):
                task.progress = round(100 * stats.get("disk_processed", 0) / stats["disk_total"])
            time.sleep(1)
        task.progress = None
        result = dom.jobStats(libvirt.VIR_DOMAIN_JOB_STATS_COMPLETED)
        if not result.get("success", result.get("type") == libvirt.VIR_DOMAIN_JOB_COMPLETED):
            raise ApiError(f"Copying the disk failed. {result.get('errmsg', '')}", 500)

    async def definition(self, vmid):
        flags = libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE
        return await self._call(lambda: self._domain(vmid).XMLDesc(flags))

    async def define(self, xml, autostart):
        await self._call(self._sync_define, xml, autostart)

    async def undefine(self, vmid):
        """Forget a VM but leave its firmware settings and TPM, in case it must come back."""
        flags = libvirt.VIR_DOMAIN_UNDEFINE_KEEP_NVRAM | libvirt.VIR_DOMAIN_UNDEFINE_KEEP_TPM
        await self._call(lambda: self._domain(vmid).undefineFlags(flags))

    async def import_(self, folder, vmid, storage, same, moved=False):
        """Create a VM from an export. With same, it keeps its identity; otherwise it becomes a copy.
        With moved, the folder came from another server, and its disk is taken as it is, with its snapshots."""
        with open(f"{folder}/domain.xml", encoding="utf-8") as handle:
            root = ET.fromstring(handle.read())
        images = self.storages.folder(storage, "images")
        path = f"{images}/{vmid}.qcow2"
        if os.path.exists(path):
            raise ApiError(f"A disk for VM {vmid} already exists on {storage}.")
        root.find("name").text = str(vmid)
        for disk in root.findall("devices/disk[@device='disk']"):
            seed = disk.find("source").get("file", "").endswith("-seed.iso")
            disk.find("source").set("file", f"{images}/{vmid}-seed.iso" if seed else path)
        iso = root.find("devices/disk[@device='cdrom']/source")
        if iso is not None and not os.path.exists(iso.get("file") or ""):
            root.find("devices/disk[@device='cdrom']").remove(iso)
        net = root.find("devices/interface")
        if net.find("target") is None:
            ET.SubElement(net, "target")
        net.find("target").set("dev", f"vm{vmid}")
        if not same:
            set_pci_devices(root, [])  # a device belongs to one VM
            uuid = root.find("uuid")
            if uuid is not None:
                root.remove(uuid)
            net.remove(net.find("mac"))
            root.find("title").text = f"{root.findtext('title')[:55]}-copy"
        nvram = root.find("os/nvram")
        if nvram is not None and nvram.text:
            nvram.text = f"{NVRAM}/{vmid}_VARS.fd"
            if os.path.exists(f"{folder}/nvram.fd"):
                shutil.copy(f"{folder}/nvram.fd", nvram.text)
        made = [path]
        try:
            if moved:
                os.rename(f"{folder}/disk.qcow2", path)
            else:
                await run("qemu-img", "convert", "-O", "qcow2", f"{folder}/disk.qcow2", path, timeout=24 * 3600)
            if os.path.exists(f"{folder}/seed.iso"):
                made.append(f"{images}/{vmid}-seed.iso")
                shutil.copy(f"{folder}/seed.iso", made[-1])
                os.chmod(made[-1], 0o600)

            def define():
                return self._connect().defineXML(ET.tostring(root, encoding="unicode")).UUIDString()
            uuid = await self._call(define)
        except BaseException:
            for item in made:
                if os.path.exists(item):
                    os.unlink(item)
            raise
        if os.path.exists(f"{folder}/tpm.tar"):
            os.makedirs(f"{TPM}/{uuid}", mode=0o711, exist_ok=True)
            await run("tar", "-C", f"{TPM}/{uuid}", "--numeric-owner", "-xpf", f"{folder}/tpm.tar")

    async def vnc_socket(self, vmid):
        return await self._call(self._sync_vnc, vmid)

    def _sync_vnc(self, vmid):
        dom = self._domain(vmid)
        if not dom.isActive():
            raise ApiError("Start the VM to open its console.")
        listen = ET.fromstring(dom.XMLDesc()).find("devices/graphics[@type='vnc']/listen[@type='socket']")
        if listen is None or not listen.get("socket"):
            raise ApiError("This VM has no screen to show.")
        return listen.get("socket")
