<img src="web/logo.svg" width="56" alt="">

# RexerOS

A server operating system for running virtual machines, Linux containers and Docker apps from a web
dashboard. It is built on Debian 13 with KVM/QEMU, LXC and Docker; the installer, API, dashboard and
app store are its own.

**Version 0.4 is an early test release.** Use a spare machine or a VM without important data.

<a href="https://github.com/nikolajalbrechtsen/RexerOS/releases/download/v0.4.4/rexeros-0.4.4-amd64.iso"><img src="docs/download.svg" width="300" alt="Download Latest ISO"></a>

RexerOS 0.4.4, about 800 MB. [What is new](https://github.com/nikolajalbrechtsen/RexerOS/releases/tag/v0.4.4) · [Checksum](https://github.com/nikolajalbrechtsen/RexerOS/releases/download/v0.4.4/rexeros-0.4.4-amd64.iso.sha256) · [All versions](https://github.com/nikolajalbrechtsen/RexerOS/releases)

## What works in 0.4

- Bootable installer for BIOS and UEFI (Secure Boot must be off)
- Virtual machines: create, start, stop, edit, delete, console in the browser, live usage
- Windows VMs get UEFI, a TPM 2.0 and devices that Windows supports without extra drivers
- Unprivileged LXC containers with a browser terminal
- App store: 26 ready-made Docker apps, plus your own Compose files. It needs no setup, and each app gets a
  Debian container and an address of its own
- Clusters: manage several servers from one dashboard, and move guests between them, also while a VM runs
- Snapshots of VMs and containers, and backups of running guests, by hand or on a schedule
- ZFS pools on extra disks: single, mirror, RAID-Z1 and RAID-Z2
- Firewall for the server and for each guest
- Users with a viewer, operator or admin role, and two-factor sign-in
- Updates of RexerOS and the system packages from the dashboard, signed and with a way back
- PCI and GPU passthrough to VMs
- ISO uploads and downloads, storage overview, network overview, a root terminal

## Not there yet

| Version | Planned |
|---|---|
| 0.5+ | High availability (needs three servers), Ceph |

Good to know in 0.4:

- ZFS is for extra disks. The installer still puts the system on one ext4 disk.
- Containers stay on the system disk and have no disk size limit. Their backups can go to a ZFS pool.
- VM snapshots hold the disk, not the memory. Going back to one needs the VM to be off.
- Backups go to the server's own disks. Copy important ones to another machine as well.
- The network is chosen in the installer and shown read-only in the dashboard.

## Try it

- [Install RexerOS on a computer](docs/hardware.md)
- [Test RexerOS inside Proxmox](docs/proxmox.md)
- [Update an installed server](docs/updates.md)
- [Manage several servers and move guests](docs/cluster.md)
- [Give a graphics card to a VM](docs/passthrough.md)
- [Show friends a demo](docs/demo.md)
- [Build the ISO and run the tests](docs/building.md)

After installing, open `https://<address>:8006` and sign in as `root`. The browser warns about the
certificate because the server makes its own.

Lost your phone? Run `rexeros-reset-2fa root` on the server's own console, or over SSH.

## Layout

| Folder | Contents |
|---|---|
| `rexeros/` | API and web server (Python, aiohttp) |
| `web/` | Dashboard (plain JavaScript, no build step) |
| `catalog/` | App store entries: one folder per app with `app.json` and `compose.yaml` |
| `os/` | ISO build, package list, installer |
| `tests/`, `tools/` | Unit tests, boot test, live smoke test, Proxmox helper |

Icons are from [Tabler Icons](https://tabler.io/icons) (MIT, see `web/icons-LICENSE`).
