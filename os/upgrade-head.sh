#!/bin/bash
# version: @VERSION@
# RexerOS upgrade to @VERSION@. Run as root on the server: bash <this file>
# VMs and containers keep running.
set -Eeuo pipefail
trap 'echo "The upgrade stopped at line $LINENO. It is safe to run it again." >&2' ERR
[ "$(id -u)" = 0 ] && [ -f /usr/lib/rexeros/VERSION ] || { echo "Run this as root on a RexerOS server." >&2; exit 1; }
main() {
    local file=$1 work
    echo "Upgrading RexerOS $(cat /usr/lib/rexeros/VERSION) to @VERSION@"
    work=$(mktemp -d /var/tmp/rexeros-upgrade.XXXXXX)
    sed '1,/^__ARCHIVE__$/d' "$file" | tar -xzf - -C "$work" --no-same-owner
    [ -f "$work/VERSION" ] || { echo "The file is damaged." >&2; exit 1; }

    echo "Installing packages. Progress: tail -f /var/log/rexeros-upgrade.log"
    [ -d "/lib/modules/$(uname -r)/updates/dkms" ] || echo "ZFS must be built, which takes up to 20 minutes on a slow server."
    local old
    old=$(cat /usr/lib/rexeros/VERSION)
    sed -i -E '/^deb /{/ contrib/! s/ main/ main contrib/}' /etc/apt/sources.list
    export DEBIAN_FRONTEND=noninteractive LC_ALL=C
    apt-get update -q >/var/log/rexeros-upgrade.log 2>&1
    local skip=live-boot
    if systemd-detect-virt -q --vm; then skip='live-boot|firmware-.*'; fi  # a VM has no use for firmware
    grep -v '^#' "$work/os/packages.txt" | tr ' ' '\n' | grep -vxE "$skip" | grep . \
        | xargs apt-get install -y -q --no-install-recommends -o Dpkg::Options::=--force-confold >>/var/log/rexeros-upgrade.log 2>&1 \
        || { tail -n 15 /var/log/rexeros-upgrade.log >&2; false; }

    echo "Installing RexerOS @VERSION@"
    chmod -R u=rwX,go=rX "$work/os/overlay"
    chmod 755 "$work"/os/overlay/usr/local/sbin/* "$work"/os/overlay/etc/initramfs-tools/{hooks,scripts/init-top}/*
    cp -r --no-preserve=ownership "$work/os/overlay/." /
    # The new version is made beside the old one, so that a power cut leaves one of them complete.
    local part new=/usr/lib/rexeros.new
    find "$new" -delete 2>/dev/null || true
    cp -a /usr/lib/rexeros "$new"
    for part in rexeros web catalog; do
        mkdir -p "$new/$part"
        find "$new/$part" -mindepth 1 -delete
        cp -r --no-preserve=ownership,mode "$work/$part/." "$new/$part/"
    done
    cp "$work/VERSION" "$new/VERSION"
    sed -i 's/^PRETTY_NAME=.*/PRETTY_NAME="RexerOS @VERSION@ (Debian 13)"/' /usr/lib/os-release
    systemctl daemon-reload
    sysctl -q -p /etc/sysctl.d/90-rexeros.conf
    systemctl enable -q rexeros-firewall.service
    # ZFS was installed before its module was built, so its first start failed.
    if modprobe zfs 2>/dev/null; then systemctl restart zfs-load-module.service && systemctl start zfs.target; fi
    sync  # everything is on the disk before the new version takes over
    mv --exchange -T "$new" /usr/lib/rexeros
    find /usr/lib/rexeros.previous -delete 2>/dev/null || true
    mv -T "$new" /usr/lib/rexeros.previous
    sync
    find "$work" -mindepth 1 -delete
    rmdir "$work"
    echo "Done. The dashboard restarts now; sign in again."
    [ -d "/lib/modules/$(uname -r)/updates/dkms" ] || echo "Restart the server when it suits you, to use the new kernel and ZFS."
    case $old in 0.1.*) echo "Restart VMs and containers once, so that their firewall can be used." ;; esac
    # In a unit of its own, because the restart also ends the dashboard's shell.
    systemd-run -q --collect --unit=rexeros-after-upgrade bash -c '
        systemctl restart rexeros
        for _ in $(seq 60); do
            [ "$(curl -sko /dev/null -m 5 -w "%{http_code}" https://127.0.0.1:8006/api/overview)" = 401 ] && exit 0  # asks to sign in
            sleep 1
        done
        mv --exchange -T /usr/lib/rexeros.previous /usr/lib/rexeros; sync
        systemctl restart rexeros
        echo "The new dashboard did not start, so the previous version was put back." \
            | tee -a /var/log/rexeros-upgrade.log >>/var/lib/rexeros/update/log
        echo 1 >/var/lib/rexeros/update/result'
}
main "$0"
exit
__ARCHIVE__
