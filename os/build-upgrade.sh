#!/bin/bash
# Build the file that upgrades an installed server to this version.
# It is a shell script with an archive behind it. The .img ending lets version 0.1
# accept it under Storage > Upload image.
# Line 2 becomes a signature over the rest, made with the key in $REXEROS_KEY. Without one, the file
# can still be run by hand, but the dashboard refuses it.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
VERSION=$(cat VERSION)
OUT=${REXEROS_OUT:-build}/rexeros-$VERSION-upgrade.img
mkdir -p "$(dirname "$OUT")"
sed "s/@VERSION@/$VERSION/" os/upgrade-head.sh >"$OUT"
tar -czf - --owner=0 --group=0 --exclude=__pycache__ --exclude=os/overlay/etc/issue --exclude=os/overlay/etc/issue.installed \
    --exclude=rexeros-installer.service --exclude=rexeros-install --exclude=os/overlay/etc/subuid \
    --exclude=os/overlay/etc/subgid rexeros web catalog VERSION os/overlay os/packages.txt >>"$OUT"
KEY=${REXEROS_KEY:-}
if [ -s "$KEY" ]; then
    work=$(mktemp -d); chmod 700 "$work"
    install -m 600 "$KEY" "$work/key"  # ssh-keygen refuses keys that others can read
    ssh-keygen -q -Y sign -f "$work/key" -n rexeros-update "$OUT"
    { head -n 1 "$OUT"; printf '# signature: %s\n' "$(base64 -w0 "$OUT.sig")"; tail -n +2 "$OUT"; } >"$work/signed"
    mv "$work/signed" "$OUT"; chmod 644 "$OUT"
    rm -f "$OUT.sig" "$work/key"; rmdir "$work"
else
    echo "REXEROS_KEY is not set: this file is not signed." >&2
fi
(cd "$(dirname "$OUT")" && sha256sum "$(basename "$OUT")" >"$(basename "$OUT").sha256")
ls -lh "$OUT"
