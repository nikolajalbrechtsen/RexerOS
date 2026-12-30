"""Facts about the server itself."""
import hashlib
import json
import os
import platform
import shutil
import socket
import time

from .util import BRIDGE, DATA_DIR, run


class System:
    def __init__(self, version):
        self.version = version
        self._cpu = None
        self._percent = 0.0

    def sample_cpu(self):
        with open("/proc/stat", encoding="ascii") as handle:
            ticks = [int(v) for v in handle.readline().split()[1:9]]
        total, idle = sum(ticks), ticks[3] + ticks[4]
        if self._cpu and total > self._cpu[0]:
            self._percent = round(100 * (1 - (idle - self._cpu[1]) / (total - self._cpu[0])), 1)
        self._cpu = (total, idle)

    def info(self):
        mem = {}
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                key, value = line.split(":")
                mem[key] = int(value.split()[0]) * 1024
        with open("/proc/uptime", encoding="ascii") as handle:
            uptime = float(handle.read().split()[0])
        model = flags = ""
        with open("/proc/cpuinfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("model name"):
                    model = line.split(":", 1)[1].strip()
                elif line.startswith("flags"):
                    flags = " ".join(sorted(line.split(":", 1)[1].split()))
                    break
        disk = shutil.disk_usage(DATA_DIR)
        return {
            "hostname": socket.gethostname(), "version": self.version, "kernel": platform.release(),
            "cpu_model": model, "cpu_id": hashlib.sha256(f"{model} {flags}".encode()).hexdigest()[:16], "cores": os.cpu_count(), "cpu": self._percent, "load": os.getloadavg()[0],
            "memory": mem["MemTotal"], "memory_used": mem["MemTotal"] - mem["MemAvailable"],
            "disk": disk.used + disk.free, "disk_used": disk.used,
            "uptime": uptime, "kvm": os.path.exists("/dev/kvm"), "time": time.time(),
        }

    async def network(self):
        _, text = await run("ip", "-j", "addr")
        _, routes = await run("ip", "-j", "route", "show", "default")
        links = []
        for link in json.loads(text):
            name = link["ifname"]
            if name == "lo":
                continue
            links.append({
                "name": name, "mac": link.get("address"), "up": link.get("operstate") == "UP",
                "bridge": link.get("master"), "is_bridge": name == BRIDGE,
                "guest": name.startswith(("vnet", "veth")),
                "addresses": [f"{a['local']}/{a['prefixlen']}" for a in link.get("addr_info", [])
                              if a.get("scope") == "global"],
            })
        gateway = next((r.get("gateway") for r in json.loads(routes)), None)
        return {"interfaces": links, "gateway": gateway}
