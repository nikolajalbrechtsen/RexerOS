"""PCI devices, such as graphics cards, given to one VM.

A device is first reserved: from the next restart, vfio-pci holds it before any host driver can.
The initramfs script rexeros-vfio does this, and only if the same model is still at that address.
Devices in one IOMMU group can reach each other, so a group is always handled as a whole.
"""
import glob
import json
import os
import re
import shlex

from .storage import free_disks
from .util import ApiError, CONF_DIR, run

CONF = f"{CONF_DIR}/passthrough.conf"
GRUB = "/etc/default/grub.d/rexeros-iommu.cfg"
SYS = "/sys/bus/pci/devices"
ADDRESS_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]")


def parse_lspci(text):
    """Names by address, from lspci -Dmm."""
    result = {}
    for line in text.splitlines():
        parts = [p for p in shlex.split(line) if not re.fullmatch(r"-[rp]\w+", p)]
        if len(parts) >= 4:
            result[parts[0]] = {"type": parts[1], "name": f"{parts[2]} {parts[3]}"}
    return result


def is_bridge(device):
    return device["class"].startswith("0604")  # PCI bridges stay with the host and do not count


def members(devices, address):
    """All devices that must move together with this one."""
    group = devices[address]["group"]
    return [a for a, d in devices.items() if a == address or (group is not None and d["group"] == group and not is_bridge(d))]


def problem(devices, address):
    """Why this device cannot be given away, or None."""
    if devices[address]["group"] is None:
        return "The IOMMU is off."
    for other in members(devices, address):
        device = devices[other]
        if device["class"].startswith("06"):
            return "It shares an IOMMU group with a part of the mainboard."
        if device["used"]:
            return device["used"] if other == address else f"It shares an IOMMU group with a device in use: {device['name']}."
    return None


class Passthrough:
    def __init__(self, conf=CONF):
        self._conf = conf

    def reserved(self):
        """Reserved devices: address -> vendor:device."""
        try:
            with open(self._conf, encoding="ascii") as handle:
                rows = [line.split() for line in handle]
        except FileNotFoundError:
            return {}
        return {r[0]: f"{r[1]}:{r[2]}" for r in rows if len(r) == 3 and ADDRESS_RE.fullmatch(r[0])}

    async def scan(self):
        def read(path):
            with open(path, encoding="ascii") as handle:
                return handle.read().strip()

        names = parse_lspci((await run("lspci", "-Dmm"))[1])
        used = await self._used()
        reserved, devices = self.reserved(), {}
        for address in sorted(os.listdir(SYS)):
            base = f"{SYS}/{address}"
            group = os.path.realpath(f"{base}/iommu_group") if os.path.exists(f"{base}/iommu_group") else None
            ident = f"{read(f'{base}/vendor')[2:]}:{read(f'{base}/device')[2:]}"
            driver = os.path.basename(os.path.realpath(f"{base}/driver")) if os.path.exists(f"{base}/driver") else None
            devices[address] = {
                "address": address, "class": read(f"{base}/class")[2:], "id": ident, "driver": driver,
                "group": group and int(os.path.basename(group)), "used": used.get(address),
                "reserved": reserved.get(address) == ident,
                **names.get(address, {"type": "Device", "name": ident}),
            }
        return devices

    async def _used(self):
        """Devices the server itself needs: address -> reason."""
        result = {}

        def mark(path, reason):
            found = ADDRESS_RE.findall(os.path.realpath(path))
            if found:
                result[found[-1]] = reason

        _, text = await run("ip", "-j", "addr")
        for link in json.loads(text):
            path = f"/sys/class/net/{link['ifname']}/device"
            if os.path.exists(path) and (link.get("master") or link.get("addr_info")):
                mark(path, "The server's network uses it.")
        _, text = await run("lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,MODEL,FSTYPE,MOUNTPOINTS,RO")
        disks = json.loads(text)
        free = {d["path"] for d in free_disks(disks)}
        for disk in disks["blockdevices"]:
            if disk["type"] == "disk" and disk["path"] not in free:
                mark(f"/sys/block/{disk['name']}", "A disk with data on it is connected to it.")
        return result

    async def overview(self, vms):
        devices = await self.scan()
        owner = {a: v["name"] for v in vms for a in v.get("pci", [])}
        rows = []
        for address, device in devices.items():
            if device["class"].startswith(("05", "06", "08", "0c05")) and not device["reserved"]:
                continue
            rows.append({**device, "problem": problem(devices, address), "vm": owner.get(address),
                         "ready": device["reserved"] and device["driver"] == "vfio-pci",
                         "with": [devices[a]["name"] for a in members(devices, address) if a != address]})
        missing = [a for a in self.reserved() if a not in devices or not devices[a]["reserved"]]
        return {"iommu": bool(glob.glob("/sys/kernel/iommu_groups/*")), "iommu_set": os.path.exists(GRUB),
                "devices": rows, "missing": missing,
                "restart": any(d["reserved"] != (d["driver"] == "vfio-pci") for d in rows)}

    async def enable_iommu(self, task):
        os.makedirs(os.path.dirname(GRUB), exist_ok=True)
        with open(GRUB, "w", encoding="ascii") as handle:
            handle.write('GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT intel_iommu=on iommu=pt"\n')
        await run("update-grub", timeout=300)
        task.say("Restart the server to finish.")

    async def change(self, task, address, reserve, vms):
        if not isinstance(address, str) or not ADDRESS_RE.fullmatch(address):
            raise ApiError("There is no such device.", 404)
        devices, now = await self.scan(), self.reserved()
        if reserve:
            if address not in devices or is_bridge(devices[address]):
                raise ApiError("There is no such device.", 404)
            reason = problem(devices, address)
            if reason:
                raise ApiError(f"This device cannot be reserved. {reason}")
            now.update({a: devices[a]["id"] for a in members(devices, address)})
        else:
            group = members(devices, address) if address in devices else [address]
            owner = next((v["name"] for v in vms if set(group) & set(v.get("pci", []))), None)
            if owner:
                raise ApiError(f"Remove the device from {owner} first.")
            now = {a: i for a, i in now.items() if a not in group}
        with open(self._conf + ".new", "w", encoding="ascii") as handle:
            handle.writelines(f"{a} {i.replace(':', ' ')}\n" for a, i in sorted(now.items()))
        os.replace(self._conf + ".new", self._conf)
        task.say("Preparing the next start")
        await run("update-initramfs", "-u", "-k", "all", timeout=900)
        task.say("Restart the server to finish.")

    async def for_vm(self, vmid, wanted, vms):
        """Check the devices chosen for a VM, and add those that must come along."""
        if not isinstance(wanted, list) or not all(isinstance(a, str) for a in wanted):
            raise ApiError("Choose devices from the list.")
        if not wanted:
            return []
        devices, result = await self.scan(), set()
        taken = {a: v["name"] for v in vms if v["id"] != vmid for a in v.get("pci", [])}
        for address in wanted:
            if address not in devices or not devices[address]["reserved"]:
                raise ApiError("Reserve the device under System first.")
            for member in members(devices, address):
                if member in taken:
                    raise ApiError(f"{devices[member]['name']} already belongs to {taken[member]}.")
                if devices[member]["driver"] != "vfio-pci":
                    raise ApiError("Restart the server first, so that the device is released.")
                result.add(member)
        return sorted(result)
