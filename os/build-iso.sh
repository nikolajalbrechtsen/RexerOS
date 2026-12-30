#!/bin/bash
# Build the RexerOS installer ISO. Run as root on Debian 13; see docs/building.md.
#   os/build-iso.sh [--fast]     --fast compresses less, for test builds
set -Eeuo pipefail
export LC_ALL=C
cd "$(dirname "$0")/.."
SRC=$PWD VERSION=$(cat VERSION)
WORK=${REXEROS_WORK:-/var/cache/rexeros-build}  # holds only files made by this script
OUT=${REXEROS_OUT:-$SRC/build}
MIRROR=${MIRROR:-http://deb.debian.org/debian}
LEVEL=15
[ "${1:-}" = --fast ] && LEVEL=3
[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }

PACKAGES=$(grep -v '^#' os/packages.txt | xargs | tr ' ' ',')
STAMP=$(printf '%s contrib %s %s' "$PACKAGES" "$MIRROR" "$(date +%G-%V)" | sha256sum | cut -c1-16)
BASE=$WORK/base-$STAMP.tar
ROOT=$WORK/root ISO=$WORK/iso
mkdir -p "$WORK" "$OUT"

if [ ! -s "$BASE" ]; then  # rebuilt weekly, or when the package list changes
    echo "== Base system"
    rm -f "${WORK:?}"/base-*.tar
    mmdebstrap --format=tar --mode=root --variant=minbase --include="$PACKAGES" \
        --components=main,contrib,non-free-firmware --aptopt='APT::Install-Recommends "false"' \
        trixie "$BASE.part" "deb $MIRROR trixie main contrib non-free-firmware" \
        "deb $MIRROR trixie-updates main contrib non-free-firmware" \
        "deb http://security.debian.org/debian-security trixie-security main contrib non-free-firmware"
    mv "$BASE.part" "$BASE"
fi

echo "== RexerOS files"
rm -rf "${WORK:?}/root" "${WORK:?}/iso"
mkdir -p "$ROOT" "$ISO/live" "$ISO/boot/grub"
tar -xpf "$BASE" --xattrs --xattrs-include='*' --numeric-owner -C "$ROOT"
cp -r --no-preserve=mode,ownership os/overlay/. "$ROOT/"
chmod 755 "$ROOT"/usr/local/sbin/rexeros-* "$ROOT"/etc/initramfs-tools/{hooks,scripts/init-top}/rexeros-vfio
install -d "$ROOT/usr/lib/rexeros" "$ROOT/var/lib/rexeros"
cp -r --no-preserve=mode,ownership rexeros web catalog VERSION "$ROOT/usr/lib/rexeros/"
find "$ROOT/usr/lib/rexeros" -name __pycache__ -prune -exec rm -rf {} +
chmod 711 "$ROOT/var/lib/lxc" "$ROOT/var/lib/rexeros"
echo rexeros-live >"$ROOT/etc/hostname"
printf '127.0.0.1 localhost\n127.0.1.1 rexeros-live\n' >"$ROOT/etc/hosts"
: >"$ROOT/etc/machine-id"
rm -f "${WORK:?}"/root/etc/ssh/ssh_host_*
sed -i "s/^PRETTY_NAME=.*/PRETTY_NAME=\"RexerOS $VERSION (Debian 13)\"/" "$ROOT/usr/lib/os-release"
cat >"$ROOT/etc/default/grub" <<GRUB
GRUB_DEFAULT=0
GRUB_TIMEOUT=3
GRUB_DISTRIBUTOR="RexerOS"
GRUB_CMDLINE_LINUX_DEFAULT="quiet"
GRUB_CMDLINE_LINUX="console=ttyS0,115200 console=tty0"
GRUB_COLOR_NORMAL="light-green/black"
GRUB_COLOR_HIGHLIGHT="black/light-green"
GRUB
systemctl --root="$ROOT" enable systemd-networkd systemd-resolved systemd-timesyncd rexeros rexeros-firewall rexeros-installer \
    ssh libvirtd.socket libvirt-guests lxcfs qemu-guest-agent 2>&1 | grep -v ^Created || true
systemctl --root="$ROOT" disable lxc-net lxc 2>/dev/null || true
printf 'ON_BOOT=ignore\nON_SHUTDOWN=shutdown\nSHUTDOWN_TIMEOUT=90\nPARALLEL_SHUTDOWN=8\n' >"$ROOT/etc/default/libvirt-guests"
ln -sf /run/systemd/resolve/stub-resolv.conf "$ROOT/etc/resolv.conf"

compgen -G "$ROOT/lib/modules/*/updates/dkms/zfs.ko*" >/dev/null || { echo "The ZFS module was not built." >&2; exit 1; }

echo "== Image"
cp "$ROOT"/boot/vmlinuz-* "$ISO/live/vmlinuz"
cp "$ROOT"/boot/initrd.img-* "$ISO/live/initrd"
mksquashfs "$ROOT" "$ISO/live/filesystem.squashfs" -noappend -quiet -no-progress -comp zstd -Xcompression-level "$LEVEL" -b 1M
cat >"$ISO/boot/grub/grub.cfg" <<GRUB
set default=0
set timeout=5
insmod all_video
set color_normal=light-green/black
set color_highlight=black/light-green
set args="boot=live components quiet console=ttyS0,115200 console=tty0"
menuentry "Install RexerOS $VERSION" { linux /live/vmlinuz \$args ; initrd /live/initrd ; }
menuentry "Install RexerOS $VERSION (basic graphics)" { linux /live/vmlinuz \$args nomodeset ; initrd /live/initrd ; }
GRUB
NAME=rexeros-$VERSION-amd64.iso
grub-mkrescue -o "$OUT/$NAME" "$ISO" -- -volid REXEROS >/dev/null 2>"$WORK/mkrescue.log" || { cat "$WORK/mkrescue.log" >&2; exit 1; }
(cd "$OUT" && sha256sum "$NAME" >"$NAME.sha256")
rm -rf "${WORK:?}/root" "${WORK:?}/iso"
ls -lh "$OUT/$NAME"
