#!/bin/bash
# Build the file that upgrades an installed server to this version.
# It is a shell script with an archive behind it. The .img ending lets version 0.1
# accept it under Storage > Upload image.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
VERSION=$(cat VERSION)
OUT=${REXEROS_OUT:-build}/rexeros-$VERSION-upgrade.img
mkdir -p "$(dirname "$OUT")"
sed "s/@VERSION@/$VERSION/" os/upgrade-head.sh >"$OUT"
tar -czf - --owner=0 --group=0 --exclude=__pycache__ --exclude=os/overlay/etc/issue --exclude=os/overlay/etc/issue.installed \
    --exclude=rexeros-installer.service --exclude=rexeros-install --exclude=os/overlay/etc/subuid \
    --exclude=os/overlay/etc/subgid rexeros web catalog VERSION os/overlay os/packages.txt >>"$OUT"
(cd "$(dirname "$OUT")" && sha256sum "$(basename "$OUT")" >"$(basename "$OUT").sha256")
ls -lh "$OUT"
