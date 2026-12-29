"""Virtual machines, run by libvirt/QEMU. The libvirt domain name is the VM ID."""
import asyncio
import os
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
NS = "https://rexeros.local/vm/1"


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
    features = add(dom, "features")
    add(features, "acpi")
    add(features, "apic")
    if windows and kvm:
        hyperv = add(features, "hyperv")
        add(hyperv, "relaxed", state="on")
        add(hyperv, "vapic", state="on")
        add(hyperv, "spinlocks", state="on", retries="8191")
    if kvm:
        add(dom, "cpu", mode="host-passthrough")
    else:
        add(dom, "cpu", mode="maximum")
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
        "autostart": bool(body.get("autostart", False)),
        "start": bool(body.get("start", True)),
    }


class VMs:
    def __init__(self):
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
                result.append(self._describe(dom))
            except libvirt.libvirtError:
                continue  # deleted while listing
        return sorted(result, key=lambda v: v["id"])

    async def list(self):
        return await self._call(self._sync_list)

    async def create(self, vmid, spec, disk_ready=False):
        path = f"{IMAGES}/{vmid}.qcow2"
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
        await self._call(self._sync_update, vmid, change)

    def _sync_update(self, vmid, change):
        dom = self._domain(vmid)
        root = ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))
        active = dom.isActive()
        cores_now, mem_now = int(root.findtext("vcpu")), int(root.findtext("memory")) // 1024
        if active and (change.get("cores", cores_now) != cores_now
                       or change.get("memory", mem_now) != mem_now):
            raise ApiError("Shut the VM down before changing CPU or memory.")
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
        dom.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM | libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE)
        for path in (f"{IMAGES}/{int(vmid)}.qcow2", f"{IMAGES}/{int(vmid)}-seed.iso"):
            if os.path.exists(path):
                os.unlink(path)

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
