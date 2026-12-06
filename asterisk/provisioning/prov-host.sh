#!/bin/bash
# prov-host.sh - Grandstream provisioning server on FreePBX (Apache vhost, HTTPS, one login per phone).
# Usage (root): provisioning/prov-host.sh [--env /etc/pbx/pbx.env] [--port 8443] [--help]   (idempotent)
#   https://$PBX_DOMAIN:8443/gsprov/cfg<mac>.xml
# - Own vhost on the port; serves ONLY /gsprov, nothing of FreePBX. Uses the Let's Encrypt certificate.
# - A phone logs in with its MAC as user and may fetch only its own file (files hold SIP passwords).
# - Firewall: the port is opened with a per-IP rate limit through the live iptables and the PBX-IN chain
#   is left alone: add the port to PBX_ALLOW rules only if the phones are outside (see security/).
# Files and logins are published by provisioning/gs_publish.py.
set -euo pipefail
ENV=/etc/pbx/pbx.env; PORT=8443
while [ $# -gt 0 ]; do case $1 in
  --env) ENV=$2; shift 2;; --port) PORT=$2; shift 2;;
  -h|--help) sed -n 2,11p "$0"; exit 0;; *) echo "bad arg $1" >&2; exit 2;; esac; done
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
while IFS= read -r l; do [[ $l =~ ^(PBX_[A-Z0-9_]+)=(.*)$ ]] && export "${BASH_REMATCH[1]}=${BASH_REMATCH[2]}"; done < "$ENV"  # not sourced: values hold spaces
DIR=/var/lib/pbx-gsprov; HT=/etc/apache2/pbx-gsprov.htpasswd; CONF=/etc/apache2/sites-available/pbx-gsprov.conf
CERT=/etc/letsencrypt/live/$PBX_DOMAIN
install -d -m 0750 -o root -g www-data "$DIR"
[ -f "$HT" ] || install -m 0640 -o root -g www-data /dev/null "$HT"
cat > "$CONF" <<CONF
Listen $PORT
<VirtualHost *:$PORT>
    ServerName $PBX_DOMAIN
    SSLEngine on
    SSLCertificateFile    $CERT/fullchain.pem
    SSLCertificateKeyFile $CERT/privkey.pem
    DocumentRoot $DIR
    ErrorLog \${APACHE_LOG_DIR}/pbx-gsprov-error.log
    CustomLog \${APACHE_LOG_DIR}/pbx-gsprov-access.log combined
    <Directory />
        Require all denied
    </Directory>
    Alias /gsprov $DIR
    <Directory $DIR>
        Options None
        AllowOverride None
        AuthType Basic
        AuthName "gsprov"
        AuthBasicProvider file
        AuthUserFile $HT
        <RequireAll>
            Require valid-user
            # a phone (user = its MAC) gets only its own file
            Require expr "%{REQUEST_URI} == '/gsprov/cfg' . %{REMOTE_USER} . '.xml'"
        </RequireAll>
    </Directory>
</VirtualHost>
CONF
a2enmod -q ssl auth_basic authn_file authz_core >/dev/null
a2ensite -q pbx-gsprov >/dev/null
apache2ctl configtest
systemctl reload apache2
IPT=/usr/sbin/iptables
RATE=(-p tcp -m tcp --dport "$PORT" -m conntrack --ctstate NEW -m hashlimit --hashlimit-above 30/min
      --hashlimit-burst 30 --hashlimit-mode srcip --hashlimit-name gsprov -j DROP)
OPEN=(-p tcp -m tcp --dport "$PORT" -m comment --comment "pbx gsprov" -j ACCEPT)
# PBX-IN is first in INPUT and drops internet traffic to unlisted ports: put our rules before it
$IPT -C INPUT "${OPEN[@]}" 2>/dev/null || $IPT -I INPUT 1 "${OPEN[@]}"
$IPT -C INPUT "${RATE[@]}" 2>/dev/null || $IPT -I INPUT 1 "${RATE[@]}"
echo "NOTE: rules added live only; pbx-firewall.sh recreates PBX-IN but not these two. Re-run this script at boot or add them to your persistent rules."
ss -ltn | grep -q ":$PORT " && echo "OK: listening on $PORT"
echo "Router: forward TCP $PORT to the PBX for phones outside the office."
