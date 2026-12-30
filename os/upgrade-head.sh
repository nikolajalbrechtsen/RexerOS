#!/bin/bash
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

    echo -e "Installing packages. Building ZFS takes a while, on a slow server up to 20 minutes.\nProgress: tail -f /var/log/rexeros-upgrade.log"
    sed -i -E '/^deb /{/ contrib/! s/ main/ main contrib/}' /etc/apt/sources.list
    export DEBIAN_FRONTEND=noninteractive LC_ALL=C
    apt-get update -q >/var/log/rexeros-upgrade.log 2>&1
    grep -v '^#' "$work/os/packages.txt" | tr ' ' '\n' | grep -vx 'live-boot' | grep . \
        | xargs apt-get install -y -q --no-install-recommends -o Dpkg::Options::=--force-confold >>/var/log/rexeros-upgrade.log 2>&1 \
        || { tail -n 15 /var/log/rexeros-upgrade.log >&2; false; }

    echo "Installing RexerOS @VERSION@"
    chmod -R u=rwX,go=rX "$work/os/overlay"
    chmod 755 "$work"/os/overlay/usr/local/sbin/*
    cp -r --no-preserve=ownership "$work/os/overlay/." /
    local part
    for part in rexeros web catalog; do
        find "/usr/lib/rexeros/$part" -mindepth 1 -delete
        cp -r --no-preserve=ownership,mode "$work/$part/." "/usr/lib/rexeros/$part/"
    done
    sed -i 's/^PRETTY_NAME=.*/PRETTY_NAME="RexerOS @VERSION@ (Debian 13)"/' /usr/lib/os-release
    systemctl daemon-reload
    systemctl enable -q rexeros-firewall.service
    # ZFS was installed before its module was built, so its first start failed.
    if modprobe zfs 2>/dev/null; then systemctl restart zfs-load-module.service && systemctl start zfs.target; fi
    cp "$work/VERSION" /usr/lib/rexeros/VERSION
    find "$work" -mindepth 1 -delete
    rmdir "$work"
    echo "Done. The dashboard restarts now; sign in again."
    [ -d "/lib/modules/$(uname -r)/updates/dkms" ] || echo "Restart the server when it suits you, to use the new kernel and ZFS."
    echo "Restart VMs and containers once, so that their firewall can be used."
    systemctl --no-block restart rexeros
}
main "$0"
exit
__ARCHIVE__
