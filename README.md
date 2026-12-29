<img src="web/logo.svg" width="56" alt="">

# RexerOS

A server operating system for running virtual machines, Linux containers and Docker apps from a web
dashboard. It is built on Debian 13 with KVM/QEMU, LXC and Docker; the installer, API, dashboard and
app store are its own.

**Version 0.1 is an early test release.** Use a spare machine or a VM without important data.

## What works in 0.1

- Bootable installer for BIOS and UEFI (Secure Boot must be off)
- Virtual machines: create, start, stop, edit, delete, console in the browser, live usage
- Windows VMs get UEFI, a TPM 2.0 and devices that Windows supports without extra drivers
- Unprivileged LXC containers with a browser terminal
- App store: 12 ready-made Docker apps, plus your own Compose files, in a separate VM
- ISO uploads and downloads, storage overview, network overview, server shell

## Not there yet

| Version | Planned |
|---|---|
| 0.2 | Snapshots, scheduled backups and restore, ZFS, firewall, more users and roles, two-factor sign-in |
| 0.3 | Updates from the dashboard, PCI/GPU passthrough, more apps |
| 0.4+ | Clusters, live migration, high availability, Ceph |

In 0.1 the network is chosen in the installer and shown read-only in the dashboard. Containers have no
disk size limit.

## Try it

- [Test RexerOS inside Proxmox](docs/proxmox.md)
- [Build the ISO and run the tests](docs/building.md)

After installing, open `https://<address>:8006` and sign in as `root`. The browser warns about the
certificate because the server makes its own.

## Layout

| Folder | Contents |
|---|---|
| `rexeros/` | API and web server (Python, aiohttp) |
| `web/` | Dashboard (plain JavaScript, no build step) |
| `catalog/` | App store entries: one folder per app with `app.json` and `compose.yaml` |
| `os/` | ISO build, package list, installer |
| `tests/`, `tools/` | Unit tests, boot test, live smoke test, Proxmox helper |

Icons are from [Tabler Icons](https://tabler.io/icons) (MIT, see `web/icons-LICENSE`).
