"""Apps installed by versions before 0.4, which share one VM (docker-apps, ID 900).

They keep working. Each can be moved into a container of its own, data included. After the last
one has moved, the VM can be deleted.
"""
import json
import os
import shlex
import shutil

from .util import ApiError, CONF_DIR, DATA_DIR, clean_text, run

VMID = 900
ROOT = f"{DATA_DIR}/apps"
KEYS = f"{CONF_DIR}/apps-vm"
PULL = ("for try in 1 2 3; do docker-compose --progress quiet pull && break; "
        "[ $try = 3 ] && exit 1; sleep 10; done")


class OldApps:
    def __init__(self, vms):
        self.vms = vms

    async def vm(self):
        return next((v for v in await self.vms.list() if v["id"] == VMID), None)

    def installed(self):
        found = {}
        for name in sorted(os.listdir(ROOT)) if os.path.isdir(ROOT) else []:
            path = f"{ROOT}/{name}/meta.json"
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as handle:
                    found[name] = json.load(handle)
        return found

    def get(self, name):
        found = self.installed().get(name)
        if not found:
            raise ApiError("That app is not installed.", 404)
        with open(f"{ROOT}/{name}/compose.yaml", encoding="utf-8") as handle:
            return {**found, "compose": handle.read()}

    async def command(self, command):
        """The ssh command line that runs something in the VM."""
        vm = await self.vm()
        if not vm or vm["status"] != "running":
            raise ApiError("Start the docker-apps VM first.", 409)
        if not vm["ip"]:
            raise ApiError("The docker-apps VM has no network address yet.", 409)
        return ["ssh", "-i", f"{KEYS}/client", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", f"UserKnownHostsFile={KEYS}/known_hosts", "-o", "StrictHostKeyChecking=yes",
                "-o", "HostKeyAlias=docker-apps", "-o", "ControlMaster=auto", "-o", "ControlPersist=60",
                "-o", "ControlPath=/run/rexeros/ssh-%C", "-o", "LogLevel=ERROR", f"root@{vm['ip']}", command]

    async def ssh(self, command, timeout=60):
        _, out = await run(*await self.command(command), timeout=timeout)
        return out

    async def list(self, secrets_too):
        installed = self.installed()
        if not installed:
            return []
        vm, states = await self.vm(), {}
        known = bool(vm) and vm["status"] == "running"
        if known:
            try:
                for line in (await self.ssh("docker ps -a --format '{{json .}}'", timeout=20)).splitlines():
                    if line.startswith("{"):
                        item = json.loads(line)
                        labels = dict(p.split("=", 1) for p in item["Labels"].split(",") if "=" in p)
                        states.setdefault(labels.get("com.docker.compose.project"), []).append(item["State"])
            except ApiError:
                known = False
        result = []
        for name, meta in installed.items():
            found = states.get(name, [])
            state = ("unknown" if not known else "running" if found and all(s == "running" for s in found)
                     else "partial" if "running" in found else "stopped")
            url = (f"{meta.get('scheme', 'http')}://{vm['ip']}:{meta['port']}{meta.get('path', '')}"
                   if vm and vm["ip"] and meta.get("port") else None)
            result.append({**meta, "id": name, "app": name, "old": True, "state": state, "url": url,
                           "env": meta["env"] if secrets_too else {}})
        return result

    async def action(self, task, name, action):
        self.get(name)
        commands = {"start": "docker-compose up -d", "stop": "docker-compose stop", "restart": "docker-compose restart",
                    "update": f"{{ {PULL}; }} && docker-compose up -d --remove-orphans && docker image prune -f"}
        if action not in commands:
            raise ApiError("Unknown action.")
        out = await self.ssh(f"cd /opt/apps/{shlex.quote(name)} && {commands[action]}", timeout=3600)
        task.say(out.strip()[-800:])

    async def remove(self, name, wipe=True):
        self.get(name)
        folder = f"/opt/apps/{shlex.quote(name)}"
        await self.ssh(f"if [ -d {folder} ]; then cd {folder} && docker-compose down{' -v' if wipe else ''} "
                       "--remove-orphans; fi", timeout=600)
        if wipe:
            await self.ssh(f"rm -rf {folder}", timeout=600)
        shutil.rmtree(f"{ROOT}/{name}")

    async def logs(self, name):
        self.get(name)
        return clean_text(await self.ssh(
            f"cd /opt/apps/{shlex.quote(name)} && docker-compose logs --no-color --tail 200"))

    async def volumes(self, name):
        out = await self.ssh(f"docker volume ls -q -f label=com.docker.compose.project={shlex.quote(name)}")
        return [v for v in out.split() if v.startswith(f"{name}_")]
