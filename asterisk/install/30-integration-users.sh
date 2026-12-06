#!/bin/bash
# 30-integration-users.sh - create the two service users the connector needs. Idempotent. Run as root,
# after install/20-postinstall.sh and before you fill /etc/pbx-connector.ini.
# Usage: install/30-integration-users.sh [--env /etc/pbx/pbx.env] [--help]
#   1. AMI user (default pbxconnector) in /etc/asterisk/manager_custom.conf, 0600 asterisk:asterisk.
#      Local only: deny all, permit 127.0.0.1 (+ PBX_AMI_PERMIT, space-separated CIDR).
#      read = system,reporting,call,user (OriginateResponse, UserEvent PbxC2C, contact list)
#      write = system,message,originate (PJSIPShowContacts needs system: Asterisk 22 lists it as
#              system,all; MessageSend needs message; Originate needs originate)
#      Override with PBX_AMI_READ / PBX_AMI_WRITE in the environment.
#   2. MariaDB user (default pbxcdr)@localhost with SELECT on asteriskcdrdb.cdr only.
# Secrets: from the environment (PBX_AMI_SECRET, PBX_CDR_DB_PASSWORD), else the existing secrets file,
# else generated with openssl. The script stores them in PBX_SECRETS_FILE (0600 root) and prints only
# the file names, never the secrets. Copy them into the connector ini: [ami] secret, [cdr] db_password.
set -euo pipefail
ENV=/etc/pbx/pbx.env
while [ $# -gt 0 ]; do case $1 in
  --env) ENV=$2; shift 2;; -h|--help) sed -n 2,14p "$0"; exit 0;; *) echo "bad arg $1" >&2; exit 2;; esac; done
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[ -r "$ENV" ] || { echo "cannot read $ENV" >&2; exit 1; }

# Read one KEY=VALUE from the env file (the file is not shell syntax: values may hold spaces).
envget() { sed -n "s/^$1=//p" "$ENV" | tail -1; }
AMI_USER=$(envget PBX_AMI_USER); AMI_USER=${AMI_USER:-pbxconnector}
AMI_PERMIT=$(envget PBX_AMI_PERMIT)
DB_USER=$(envget PBX_CDR_DB_USER); DB_USER=${DB_USER:-pbxcdr}
SECRETS=$(envget PBX_SECRETS_FILE); SECRETS=${SECRETS:-/etc/pbx/integration-secrets.env}
AMI_READ=${PBX_AMI_READ:-system,reporting,call,user}
AMI_WRITE=${PBX_AMI_WRITE:-system,message,originate}
MGR=/etc/asterisk/manager_custom.conf
NAME_RE='^[A-Za-z][A-Za-z0-9_]{0,31}$'; SECRET_RE='^[A-Za-z0-9._+=-]{24,128}$'
[[ $AMI_USER =~ $NAME_RE ]] || { echo "bad PBX_AMI_USER" >&2; exit 1; }
[[ $DB_USER =~ $NAME_RE ]] || { echo "bad PBX_CDR_DB_USER" >&2; exit 1; }
[[ $AMI_READ =~ ^[a-z,]+$ && $AMI_WRITE =~ ^[a-z,]+$ ]] || { echo "bad AMI class list" >&2; exit 1; }
for n in $AMI_PERMIT; do [[ $n =~ ^[0-9.]+(/[0-9.]+)?$ ]] || { echo "bad PBX_AMI_PERMIT entry: $n" >&2; exit 1; }; done

# --- secrets: environment > secrets file > generated ---
sget() { [ -r "$SECRETS" ] && sed -n "s/^$1=//p" "$SECRETS" | tail -1 || true; }
AMI_SECRET=${PBX_AMI_SECRET:-$(sget PBX_AMI_SECRET)}
CDR_PW=${PBX_CDR_DB_PASSWORD:-$(sget PBX_CDR_DB_PASSWORD)}
[ -n "$AMI_SECRET" ] || AMI_SECRET=$(openssl rand -hex 24)
[ -n "$CDR_PW" ] || CDR_PW=$(openssl rand -hex 24)
[[ $AMI_SECRET =~ $SECRET_RE ]] || { echo "AMI secret needs 24-128 chars of A-Za-z0-9._+=-" >&2; exit 1; }
[[ $CDR_PW =~ $SECRET_RE ]] || { echo "CDR password needs 24-128 chars of A-Za-z0-9._+=-" >&2; exit 1; }
install -d -m 0700 -o root -g root "$(dirname "$SECRETS")"
tmp=$(mktemp "$SECRETS.XXXXXX"); chmod 0600 "$tmp"
printf 'PBX_AMI_SECRET=%s\nPBX_CDR_DB_PASSWORD=%s\n' "$AMI_SECRET" "$CDR_PW" > "$tmp"
mv "$tmp" "$SECRETS"

# --- 1. AMI user: replace our marked block, keep the rest of the file ---
begin="; BEGIN pbx-integration ($AMI_USER)"; end="; END pbx-integration ($AMI_USER)"
touch "$MGR"
tmp=$(mktemp "$MGR.XXXXXX"); chmod 0600 "$tmp"
awk -v b="$begin" -v e="$end" '$0==b{skip=1} !skip{print} $0==e{skip=0}' "$MGR" > "$tmp"
if grep -q "^\[$AMI_USER\]" "$tmp"; then
  rm -f "$tmp"; echo "[$AMI_USER] already exists in $MGR outside this script's block: remove it or set PBX_AMI_USER" >&2; exit 1
fi
{
  echo "$begin"
  echo "[$AMI_USER]"
  echo "secret = $AMI_SECRET"
  echo "deny = 0.0.0.0/0.0.0.0"
  echo "permit = 127.0.0.1/255.255.255.255"
  for n in $AMI_PERMIT; do echo "permit = $n"; done
  echo "read = $AMI_READ"
  echo "write = $AMI_WRITE"
  echo "$end"
} >> "$tmp"
chown asterisk:asterisk "$tmp"; chmod 0600 "$tmp"
mv "$tmp" "$MGR"
asterisk -rx 'manager reload' </dev/null >/dev/null 2>&1 || echo "WARNING: asterisk not running: run 'asterisk -rx \"manager reload\"' later" >&2
asterisk -rx "manager show user $AMI_USER" </dev/null 2>/dev/null | grep -q "username: $AMI_USER" \
  || echo "WARNING: AMI user $AMI_USER not visible; check manager.conf [general] enabled=yes, bindaddr=127.0.0.1" >&2

# --- 2. MariaDB read-only CDR user (secret goes to mysql on stdin, never in argv) ---
mysql -u root <<SQL
CREATE USER IF NOT EXISTS '$DB_USER'@'localhost' IDENTIFIED BY '$CDR_PW';
ALTER USER '$DB_USER'@'localhost' IDENTIFIED BY '$CDR_PW';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$DB_USER'@'localhost';
GRANT SELECT ON asteriskcdrdb.cdr TO '$DB_USER'@'localhost';
FLUSH PRIVILEGES;
SQL

echo "AMI user '$AMI_USER': $MGR (0600 asterisk:asterisk), loaded."
echo "MariaDB user '$DB_USER'@localhost: SELECT on asteriskcdrdb.cdr only."
echo "Secrets: $SECRETS (0600 root). Copy them into /etc/pbx-connector.ini: [ami] secret, [cdr] db_password."
