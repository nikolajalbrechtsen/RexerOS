#!/bin/bash
# Create a VM for trying RexerOS on a Proxmox VE host. Run it in the host's shell.
#   bash proxmox-test-vm.sh [options]
#     --iso VOLUME       default local:iso/rexeros-0.4.0-amd64.iso
#     --storage NAME     where the VM's disk goes, default local-lvm
#     --bridge NAME      default vmbr0
#     --memory MB        default 8192     --cores N   default 4
#     --disk GB          default 80       --vmid N    default next free
set -Eeuo pipefail
ISO=local:iso/rexeros-0.4.0-amd64.iso STORAGE=local-lvm BRIDGE=vmbr0 MEMORY=8192 CORES=4 DISK=80 VMID=
while [ $# -gt 0 ]; do
    [ $# -ge 2 ] || { echo "Missing a value for $1" >&2; exit 2; }
    case $1 in
        --iso) ISO=$2 ;; --storage) STORAGE=$2 ;; --bridge) BRIDGE=$2 ;; --memory) MEMORY=$2 ;;
        --cores) CORES=$2 ;; --disk) DISK=$2 ;; --vmid) VMID=$2 ;;
        *) echo "Unknown option $1" >&2; exit 2 ;;
    esac
    shift 2
done
command -v qm >/dev/null || { echo "Run this on a Proxmox VE host." >&2; exit 1; }
[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }
path=$(pvesm path "$ISO" 2>/dev/null) && [ -f "$path" ] || {
    echo "The image $ISO is not on this host. Upload it under local > ISO Images, or pass --iso." >&2; exit 1; }
pvesm status --storage "$STORAGE" >/dev/null 2>&1 || { echo "There is no storage named $STORAGE. Pass --storage." >&2; exit 1; }
[ -d "/sys/class/net/$BRIDGE" ] || { echo "There is no bridge named $BRIDGE. Pass --bridge." >&2; exit 1; }

nested=$(cat /sys/module/kvm_intel/parameters/nested /sys/module/kvm_amd/parameters/nested 2>/dev/null | head -n1 || true)
if [ "$nested" != 1 ] && [ "$nested" != Y ]; then
    cat >&2 <<'NOTE'
Warning: nested virtualization is off on this host, so VMs inside RexerOS will be very slow.
To turn it on, shut down all VMs on this host and run the pair for your processor:
  Intel:  echo "options kvm_intel nested=1" > /etc/modprobe.d/kvm-nested.conf; modprobe -r kvm_intel; modprobe kvm_intel
  AMD:    echo "options kvm_amd nested=1" > /etc/modprobe.d/kvm-nested.conf; modprobe -r kvm_amd; modprobe kvm_amd
NOTE
fi
[ -n "$VMID" ] || VMID=$(pvesh get /cluster/nextid)

# "host" passes virtualization through. The firewall must stay off on this network card:
# it would drop traffic from the guests inside RexerOS, which have their own MAC addresses.
qm create "$VMID" --name rexeros-test --ostype l26 --machine q35 --bios seabios \
    --cpu host --cores "$CORES" --memory "$MEMORY" --balloon 0 \
    --scsihw virtio-scsi-single --scsi0 "$STORAGE:$DISK,discard=on,iothread=1" \
    --net0 "virtio,bridge=$BRIDGE,firewall=0" --ide2 "$ISO,media=cdrom" \
    --boot "order=scsi0;ide2" --agent enabled=1 --vga std --tablet 1
qm start "$VMID"
echo "VM $VMID is starting. Open its Console in Proxmox and follow the RexerOS installer."
echo "To remove it later, stop VM $VMID in Proxmox and choose More > Remove."
