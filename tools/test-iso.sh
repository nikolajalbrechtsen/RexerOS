#!/bin/bash
# Install the ISO in a QEMU machine set up like a Proxmox VM, then boot it.
#   tools/test-iso.sh install|start|stop|log  [bios|uefi]
# USB=1 starts the installer from a USB stick instead of a CD. Needs /dev/kvm. State is kept in $REXEROS_TEST (default /var/cache/rexeros-test).
set -Eeuo pipefail
cd "$(dirname "$0")/.."
FW=${2:-bios}
DIR=${REXEROS_TEST:-/var/cache/rexeros-test}/$FW
ISO=${ISO:-${REXEROS_OUT:-build}/rexeros-$(cat VERSION)-amd64.iso}
WEB=8006 SSH=2222
[ "$FW" = uefi ] && WEB=8007 SSH=2223
mkdir -p "$DIR"

# shellcheck disable=SC2054  # QEMU options contain commas
args=(-machine q35,accel=kvm,kernel-irqchip=split -device intel-iommu,intremap=on,caching-mode=on -cpu host -smp 4 -device virtio-scsi-pci -device scsi-hd,drive=d0
      -drive "if=none,id=d0,file=$DIR/disk.qcow2,discard=unmap,cache=unsafe"
      -device virtio-net-pci,netdev=n0 -display none -vga std -monitor "unix:$DIR/monitor,server,nowait"
      -pidfile "$DIR/pid" -daemonize)
if [ "$FW" = uefi ]; then
    args+=(-drive "if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd"
           -drive "if=pflash,format=raw,file=$DIR/vars.fd")
fi
# shellcheck disable=SC2054
extra=(-drive "if=none,id=d1,file=$DIR/extra1.qcow2,cache=unsafe" -device scsi-hd,drive=d1,serial=extra1
       -drive "if=none,id=d2,file=$DIR/extra2.qcow2,cache=unsafe" -device scsi-hd,drive=d2,serial=extra2
       -netdev user,id=n1 -device e1000e,netdev=n1)  # a spare card, to give to a VM
running() { [ -s "$DIR/pid" ] && kill -0 "$(cat "$DIR/pid")" 2>/dev/null; }

case ${1:-} in
install)
    running && { echo "Already running; stop it first." >&2; exit 1; }
    : >"$DIR/install.log"
    : >"$DIR/run.log"
    qemu-img create -q -f qcow2 "$DIR/disk.qcow2" 60G  # replaces an earlier test disk
    qemu-img create -q -f qcow2 "$DIR/extra1.qcow2" 12G  # two empty disks for ZFS, attached after the installation
    qemu-img create -q -f qcow2 "$DIR/extra2.qcow2" 12G
    [ "$FW" = uefi ] && cp /usr/share/OVMF/OVMF_VARS_4M.fd "$DIR/vars.fd"
    [ -s "$DIR/key" ] || ssh-keygen -q -t ed25519 -N '' -C rexeros-test -f "$DIR/key"
    [ -s "$DIR/password" ] || (umask 077; openssl rand -hex 12 >"$DIR/password")
    mkdir -p "$DIR/cfg"
    printf 'disk=/dev/sda\nhostname=rexer-test\nnetwork=dhcp\ntimezone=Europe/Copenhagen\nkeyboard=dk\npassword=%s\nssh_key=%s\nfinish=poweroff\n' \
        "$(cat "$DIR/password")" "$(cat "$DIR/key.pub")" >"$DIR/cfg/answers.txt"
    genisoimage -quiet -V REXERCFG -J -r -o "$DIR/cfg.iso" "$DIR/cfg/answers.txt"
    medium=(-cdrom "$ISO" -boot d)
    if [ -n "${USB:-}" ]; then
        cp "$ISO" "$DIR/usb.img"; truncate -s 32G "$DIR/usb.img"
        # shellcheck disable=SC2054
        medium=(-drive "if=none,id=stick,format=raw,file=$DIR/usb.img" -device qemu-xhci -device usb-storage,drive=stick,bootindex=0)
    fi
    qemu-system-x86_64 "${args[@]}" "${medium[@]}" -m 3072 -netdev user,id=n0 -drive "file=$DIR/cfg.iso,media=cdrom" \
        -serial "file:$DIR/install.log"
    for _ in $(seq 1 "${WAIT:-300}"); do
        running || break
        if grep -q "INSTALL FAILED" "$DIR/install.log"; then break; fi
        sleep 1
    done
    if running; then kill "$(cat "$DIR/pid")"; echo "The installation did not finish." >&2; tail -n 25 "$DIR/install.log"; exit 1; fi
    echo "Installed ($FW) in ${SECONDS}s" ;;
start)
    running && { echo "Already running." >&2; exit 1; }
    qemu-system-x86_64 "${args[@]}" "${extra[@]}" -m "${MEM:-3584}" -serial "file:$DIR/run.log" \
        -netdev "user,id=n0,hostfwd=tcp:127.0.0.1:$WEB-:8006,hostfwd=tcp:127.0.0.1:$SSH-:22"
    for _ in $(seq 1 90); do
        curl -sko /dev/null "https://127.0.0.1:$WEB/" && { echo "Dashboard answered ($FW) after ${SECONDS}s"; exit 0; }
        sleep 1
    done
    echo "The dashboard did not answer." >&2; tail -n 25 "$DIR/run.log"; exit 1 ;;
stop)
    running && kill "$(cat "$DIR/pid")"; echo "Stopped" ;;
log) cat "$DIR"/*.log ;;
*) echo "Usage: $0 install|start|stop|log [bios|uefi]" >&2; exit 2 ;;
esac
