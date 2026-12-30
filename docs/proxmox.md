# Test RexerOS inside Proxmox

RexerOS runs in a Proxmox VM. Its own VMs then run one level deeper, so Proxmox must pass
virtualization through ("nested virtualization").

You need about 8 GB of free memory and 80 GB of storage. 4 GB is enough for a first look.

## 1. Upload the ISO

In Proxmox, open your node, then **local > ISO Images > Upload**, and choose
`rexeros-0.4.4-amd64.iso`. You can paste the checksum from the `.sha256` file (SHA-256).

## 2. Create the VM

**With the script.** Copy `tools/proxmox-test-vm.sh` to the Proxmox host and run it as root:

```sh
bash proxmox-test-vm.sh
```

It creates one new VM and starts it. It does not change any host settings, and warns if nested
virtualization is off. Use `--storage local-zfs` if you have no `local-lvm`; the other options are listed at the
top of the file.

**Or by hand.** Create a VM with these settings and leave the rest alone:

| Setting | Value |
|---|---|
| OS | Linux 6.x, the RexerOS ISO |
| Machine / BIOS | q35 / SeaBIOS. For OVMF, untick *Pre-Enroll keys* |
| Disk | SCSI, 80 GB |
| CPU type | **host** (required for VMs inside RexerOS), 4 cores |
| Memory | 8192 MB, ballooning off |
| Network | VirtIO, vmbr0, **Firewall unticked** |

With the firewall ticked, Proxmox drops traffic from RexerOS's own VMs and containers.

## 3. Install

Open the VM's **Console** and answer the installer's questions. After the restart, the screen shows
the dashboard's address, such as `https://192.168.1.60:8006`. Sign in as `root`.

## 4. Things to try

1. **Containers > Create container**, choose alpine, then open its console.
2. **Storage > Download from address**, paste the address of a small Linux ISO, then create a VM from it.
3. **App store**: choose **Install** at Uptime Kuma, then open its address under *Installed*.
4. **ZFS**: in Proxmox, add two extra 20 GB disks to the RexerOS VM. In RexerOS, choose
   **Storage > Create ZFS pool**.
5. **Backups > New schedule**, then **Run now**. Open a guest to take a snapshot or set its firewall.

## If something is wrong

| Problem | Fix |
|---|---|
| Dashboard says hardware virtualization is off | Set the VM's CPU type to *host*, then stop and start it. `cat /sys/module/kvm_*/parameters/nested` on the Proxmox host must print `1` or `Y` |
| VMs and containers get no address | Untick Firewall on the RexerOS VM's network card. Your network must give out addresses by DHCP |
| Two systems use port 8006 | That is fine: Proxmox and RexerOS have different addresses |

Service log: `journalctl -u rexeros`. Installer log: `/var/log/rexeros-install.log`.
