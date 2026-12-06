#!/bin/sh
# Install pbx-connector on a FreePBX / Asterisk host. Run as root.
# Idempotent: safe to run again. It never overwrites an existing config file.
#
#   ./install.sh            service runs as the system user "pbx-connector"
#                           (group asterisk). Enough for CDR -> Odoo,
#                           recordings, click-to-call, status, TTS.
#   ./install.sh --root     service runs as root (systemd drop-in). Needed only
#                           for [pbxadmin] (Odoo pushes extensions to FreePBX via
#                           fwconsole) and [ldap] (ldapi:/// EXTERNAL auth).
#
# Needs: python3 (stdlib only, no venv, no pip), systemd, the mysql client.
# Optional: php (pbxadmin), flite + sox (click-to-call announcements).
set -eu

ROOT_MODE=0
case "${1:-}" in
    --root) ROOT_MODE=1 ;;
    "") ;;
    *) echo "usage: $0 [--root]" >&2; exit 2 ;;
esac
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }

SRC=$(cd "$(dirname "$0")" && pwd)
DEST=/usr/local/lib/pbx-connector
SVC_USER=pbx-connector
INI=/etc/pbx-connector.ini
AGI_INI=/etc/pbx-connector-agi.ini

# --- system user (no login, no home) -------------------------------------
if ! id "$SVC_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin "$SVC_USER"
fi
# group asterisk: read recordings, use the Asterisk control socket
if getent group asterisk >/dev/null; then
    usermod -a -G asterisk "$SVC_USER"
fi

# --- code (stdlib only: copy, no venv) ------------------------------------
install -d -m 0755 "$DEST" "$DEST/bin" "$DEST/pbx_connector"
install -m 0644 "$SRC"/pbx_connector/*.py "$DEST/pbx_connector/"
install -m 0755 "$SRC"/bin/* "$DEST/bin/"
python3 -m compileall -q "$DEST/pbx_connector" || true

# --- state and spool directories ------------------------------------------
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" /var/lib/pbx-connector
# spool: written by the AGI scripts (asterisk), read by the service.
# directory.json in here is world-readable on purpose (the AGI reads it).
install -d -m 0755 -o "$SVC_USER" -g asterisk /var/spool/pbx-connector
install -d -m 0770 -o "$SVC_USER" -g asterisk /var/spool/pbx-connector/messages
install -d -m 0770 -o "$SVC_USER" -g asterisk /var/spool/pbx-connector/board
# click-to-call announcement WAVs (flite): written by the service, read by Asterisk
install -d -m 0775 -o asterisk -g asterisk /var/lib/asterisk/sounds/tts 2>/dev/null || true
if [ -d /var/lib/asterisk/sounds/tts ]; then chgrp asterisk /var/lib/asterisk/sounds/tts; chmod 0775 /var/lib/asterisk/sounds/tts; fi

# --- config: 0600, never overwritten --------------------------------------
if [ ! -f "$INI" ]; then
    install -m 0600 -o "$SVC_USER" -g "$SVC_USER" "$SRC/connector.ini.example" "$INI"
    echo "EDIT $INI (every CHANGE_ME)"
fi
chmod 0600 "$INI"
if [ "$ROOT_MODE" -eq 1 ]; then chown root:root "$INI"; else chown "$SVC_USER:$SVC_USER" "$INI"; fi
if [ ! -f "$AGI_INI" ]; then
    # the AGI scripts run as asterisk: give them only what they need
    {
        sed -n '/^\[odoo\]/,/^\[cdr\]/p' "$SRC/connector.ini.example" | sed '$d'
        sed -n '/^\[notify\]/,/^\[board\]/p' "$SRC/connector.ini.example" | sed '$d'
    } > "$AGI_INI"
    chown "root:asterisk" "$AGI_INI" 2>/dev/null || chown root:root "$AGI_INI"
    chmod 0640 "$AGI_INI"
    echo "EDIT $AGI_INI (token + default_queue)"
fi

# --- systemd ---------------------------------------------------------------
install -m 0644 "$SRC"/systemd/*.service "$SRC"/systemd/*.timer /etc/systemd/system/
if [ "$ROOT_MODE" -eq 1 ]; then
    install -d -m 0755 /etc/systemd/system/pbx-connector.service.d
    printf '[Service]\nUser=root\nGroup=root\nSupplementaryGroups=\n' \
        > /etc/systemd/system/pbx-connector.service.d/root.conf
else
    rm -f /etc/systemd/system/pbx-connector.service.d/root.conf
fi
systemctl daemon-reload

echo "Installed. Next:"
echo "  1. edit $INI and $AGI_INI"
echo "  2. systemctl enable --now pbx-connector"
echo "  3. optional timers: pbx-watch, pbx-gateway-watch, pbx-fwd-sync, pbx-pickup-sync"
echo "     (systemctl enable --now pbx-watch.timer ...)"
