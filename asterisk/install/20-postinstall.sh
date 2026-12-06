#!/bin/bash
# 20-postinstall.sh - run AFTER the FreePBX installer (see install/README.md). Idempotent.
# Usage (root): install/20-postinstall.sh --env /etc/pbx/pbx.env [--apply-firewall] [--help]
# Steps: pin Asterisk packages; Apache hook drop-in; render config templates into /etc/asterisk;
#        install fail2ban jail (ignoreip = PBX_ALLOW_NETS + PBX_ALLOW_NETS6); with --apply-firewall also
#        install and START the firewall (opt-in: a wrong allow-list on a remote host locks you out); reload FreePBX; load the Grandstream module if built.
# Not done here (lock-out risk): SSH hardening and TLS certificates. See security/CHECKLIST.md.
set -euo pipefail
ENV=/etc/pbx/pbx.env; FW=0
while [ $# -gt 0 ]; do case $1 in
  --env) ENV=$2; shift 2;; --apply-firewall) FW=1; shift;;
  -h|--help) sed -n 2,9p "$0"; exit 0;; *) echo "bad arg $1" >&2; exit 2;; esac; done
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")/.." && pwd)
[ -r "$ENV" ] || { echo "missing $ENV: cp config/example.env $ENV; chmod 600; edit" >&2; exit 1; }
chmod 0600 "$ENV"
. "$HERE/install/pins.env"
# 1. version pins
installed=$(dpkg-query -W -f='${Version}' "$ASTERISK_PKG" 2>/dev/null || true)
[ -z "$installed" ] && { echo "$ASTERISK_PKG not installed: run the FreePBX installer first" >&2; exit 1; }
[ "$installed" = "$ASTERISK_PKG_VERSION" ] || echo "WARNING: installed $installed, pin file says $ASTERISK_PKG_VERSION"
for p in $HOLD_PKGS; do dpkg -s "$p" >/dev/null 2>&1 && apt-mark hold "$p" >/dev/null; done
# 2. Apache hook drop-in (fwconsole chown can strip +x from the sysadmin hook)
if [ -d /var/www/html/admin/modules/sysadmin/hooks ]; then
  install -d /etc/systemd/system/apache2.service.d
  install -m 0644 "$HERE/install/apache2-pbx-hook.conf" /etc/systemd/system/apache2.service.d/zz-pbx-hook.conf
  systemctl daemon-reload
fi
# 3. config
python3 "$HERE/config/render.py" --env "$ENV" --out /etc/asterisk
chown asterisk:asterisk /etc/asterisk/pjsip.*_custom_post.conf /etc/asterisk/*_custom.conf 2>/dev/null || true
chmod 0640 /etc/asterisk/pjsip.auth_custom_post.conf /etc/asterisk/pjsip.registration_custom_post.conf 2>/dev/null || true
# 4. security
if [ "$FW" = 1 ]; then
  PBX_FW_DRYRUN=1 PBX_ENV="$ENV" bash "$HERE/security/pbx-firewall.sh" >/dev/null   # validate the allow-lists first
  install -m 0755 "$HERE/security/pbx-firewall.sh" /usr/local/sbin/pbx-firewall.sh
  install -m 0644 "$HERE/security/pbx-firewall.service" /etc/systemd/system/pbx-firewall.service
  systemctl daemon-reload; systemctl enable pbx-firewall >/dev/null; systemctl restart pbx-firewall
else
  echo "firewall NOT applied (opt-in). Review security/CHECKLIST.md, keep console access, then re-run with --apply-firewall"
fi
# fail2ban never bans the networks that are allow-listed in the firewall
ign=$(grep -E '^PBX_ALLOW_NETS6?=' "$ENV" | cut -d= -f2- | tr '\n' ' ')
sed "s|@PBX_F2B_IGNORE@|127.0.0.1/8 ::1 ${ign% }|" "$HERE/security/jail.pbx.local" > /etc/fail2ban/jail.d/pbx.local
chmod 0644 /etc/fail2ban/jail.d/pbx.local
systemctl restart fail2ban
# 5. reload. fwconsole reads stdin: always redirect it in scripts.
fwconsole chown </dev/null >/dev/null 2>&1 || true
fwconsole reload </dev/null | tail -1
# 6. Grandstream module, if built
SO="$HERE/modules/build-out/res_pjsip_pidf_grandstream_body_supplement.so"
[ -f "$SO" ] && bash "$HERE/modules/install.sh" --so "$SO" || echo "Grandstream module not built (modules/build.sh); skipped"
echo "postinstall OK. Next: security/CHECKLIST.md and VERIFY.md"
