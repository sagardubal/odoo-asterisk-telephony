#!/bin/bash
# Install the Grandstream presence module (built with build.sh) on a FreePBX/Asterisk host.
# Usage (root):  modules/install.sh [--so PATH] [--help]
# Idempotent. Never overwrites an existing /etc/asterisk/gs_presence.conf.
# Undo: asterisk -rx "module unload res_pjsip_pidf_grandstream_body_supplement.so"; rm the .so.
set -euo pipefail
F=res_pjsip_pidf_grandstream_body_supplement.so
HERE=$(cd "$(dirname "$0")" && pwd); SO="$HERE/build-out/$F"
while [ $# -gt 0 ]; do case $1 in
  --so) SO=$2; shift 2;; -h|--help) sed -n 2,5p "$0"; exit 0;; *) echo "bad arg $1" >&2; exit 2;; esac; done
[ -f "$SO" ] || { echo "no $SO: run modules/build.sh first" >&2; exit 1; }
M=$(dirname "$(find /usr/lib /lib -name res_pjsip.so -path '*asterisk/modules*' 2>/dev/null | head -1)")
[ -d "$M" ] || { echo "Asterisk module dir not found" >&2; exit 1; }
mkdir -p /root/backups
[ -e "$M/$F" ] && cp -a "$M/$F" "/root/backups/$F.$(date +%Y%m%d%H%M%S)"
install -o root -g root -m 0644 "$SO" "$M/$F"
[ -e /etc/asterisk/gs_presence.conf ] || install -o asterisk -g asterisk -m 0644 "$HERE/gs_presence.conf" /etc/asterisk/gs_presence.conf
# a new .so needs unload + load (module reload only re-reads gs_presence.conf)
asterisk -rx "module show like grandstream" </dev/null | grep -q "$F" && asterisk -rx "module unload $F" </dev/null
asterisk -rx "module load $F" </dev/null
asterisk -rx "module show like grandstream" </dev/null
