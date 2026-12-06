#!/bin/sh
# Copyright 2026 Sagar Dubal - AGPL-3.0-or-later
#
# Read-only company phone directory on FreePBX (Debian 12): OpenLDAP slapd.
#   - suffix  dc=example,dc=com ; ou=people / ou=groups / ou=rooms
#   - ldaps:// on 636 with the Let's Encrypt cert (copied, hook renews it)
#   - DEFAULT: LDAPS only (636, safe to publish to the internet); simple
#     binds are refused on unencrypted connections (olcSecurity
#     simple_bind=128)
#   - LDAP_PLAIN_LAN=1 LAN_IP=<ip>: also ldap://<LAN IP>:389 for desk phones
#     without TLS (never on a public interface); re-run the installer to
#     switch either way
#   - anonymous bind disabled; one read-only bind DN, password generated
#     here and stored root-only in /root/pbx-ldap-reader.txt
#   - the connector writes as root over ldapi:/// (SASL EXTERNAL): no LDAP
#     admin password is kept anywhere
# Idempotent: safe to re-run (keeps the reader password unless ROTATE=1).
set -eu

BASE_DN=${BASE_DN:-dc=example,dc=com}
DOMAIN=${DOMAIN:-example.com}
ORG=${ORG:-Sagar Dubal}
CERT_DIR=${CERT_DIR:-/etc/letsencrypt/live/pbx.example.com}
TLS_DIR=${TLS_DIR:-/etc/ldap/tls}
LAN_IP=${LAN_IP:-}
LDAP_PLAIN_LAN=${LDAP_PLAIN_LAN:-0}
SIZE_LIMIT=${SIZE_LIMIT:-200}
TIME_LIMIT=${TIME_LIMIT:-10}
READER_DN="cn=directory-reader,ou=system,$BASE_DN"
SECRET_FILE=/root/pbx-ldap-reader.txt
LDAPI="-Q -Y EXTERNAL -H ldapi:///"

restart_slapd() {
    if [ -d /run/systemd/system ]; then
        systemctl restart slapd
    else  # containers / no systemd: stop, wait for the process to exit, start
        /etc/init.d/slapd stop >/dev/null 2>&1 || true
        pkill -x slapd 2>/dev/null || true
        i=0; while pgrep -x slapd >/dev/null && [ $i -lt 20 ]; do sleep 0.5; i=$((i+1)); done
        /etc/init.d/slapd start >/dev/null
    fi
    i=0; until ldapsearch $LDAPI -LLL -b cn=config -s base dn >/dev/null 2>&1; do
        i=$((i+1)); [ $i -gt 20 ] && { echo "slapd did not come up" >&2; return 1; }; sleep 0.5
    done
}

# 1. packages (admin password is random and thrown away: we use EXTERNAL)
if ! dpkg -s slapd >/dev/null 2>&1; then
    ADMIN_PW=$(head -c 32 /dev/urandom | base64)
    cat <<DEB | debconf-set-selections
slapd slapd/domain string $DOMAIN
slapd shared/organization string $ORG
slapd slapd/password1 password $ADMIN_PW
slapd slapd/password2 password $ADMIN_PW
slapd slapd/purge_database boolean false
slapd slapd/move_old_database boolean true
slapd slapd/no_configuration boolean false
DEB
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq slapd ldap-utils >/dev/null
    unset ADMIN_PW
fi

# 2. TLS: copy the LE cert where the openldap user can read it
install -d -m 0750 -o root -g openldap "$TLS_DIR"
install -m 0644 -o root -g openldap "$CERT_DIR/fullchain.pem" "$TLS_DIR/fullchain.pem"
install -m 0640 -o root -g openldap "$CERT_DIR/privkey.pem" "$TLS_DIR/privkey.pem"

# slapd must be up on ldapi:/// to be configured. ldaps:// cannot start
# before the TLS settings exist, so (re)start on ldapi only if needed.
if ! ldapsearch $LDAPI -LLL -b cn=config -s base dn >/dev/null 2>&1; then
    sed -i 's#^SLAPD_SERVICES=.*#SLAPD_SERVICES="ldapi:///"#' /etc/default/slapd
    restart_slapd
fi

DB=$(ldapsearch $LDAPI -LLL -b cn=config "(olcSuffix=$BASE_DN)" dn | sed -n 's/^dn: //p')
[ -n "$DB" ] || { echo "database for $BASE_DN not found" >&2; exit 1; }

# 4. cn=config: TLS, no anonymous bind, limits, ACLs.
# LDAPS-only mode also refuses passwords over unencrypted connections.
if [ "$LDAP_PLAIN_LAN" = 1 ] && [ -n "$LAN_IP" ]; then
    SECURITY_LINE=""            # empty replace = no olcSecurity
else
    SECURITY_LINE="olcSecurity: simple_bind=128"
fi
ldapmodify $LDAPI >/dev/null <<LDIF
dn: cn=config
changetype: modify
replace: olcTLSCertificateKeyFile
olcTLSCertificateKeyFile: $TLS_DIR/privkey.pem
-
replace: olcTLSCertificateFile
olcTLSCertificateFile: $TLS_DIR/fullchain.pem
-
replace: olcDisallows
olcDisallows: bind_anon
-
replace: olcRequires
olcRequires: authc
-
replace: olcSizeLimit
olcSizeLimit: $SIZE_LIMIT
-
replace: olcTimeLimit
olcTimeLimit: $TIME_LIMIT
-
replace: olcSecurity
$SECURITY_LINE

dn: $DB
changetype: modify
replace: olcAccess
olcAccess: {0}to attrs=userPassword by dn.exact=gidNumber=0+uidNumber=0,cn=peercred,cn=external,cn=auth manage by anonymous auth by * none
olcAccess: {1}to * by dn.exact=gidNumber=0+uidNumber=0,cn=peercred,cn=external,cn=auth manage by dn.exact="$READER_DN" read by * none
-
replace: olcSizeLimit
olcSizeLimit: $SIZE_LIMIT
-
replace: olcTimeLimit
olcTimeLimit: $TIME_LIMIT
LDIF

# 5. tree + read-only bind DN
for OU in people groups rooms system; do
    ldapadd $LDAPI -c >/dev/null 2>&1 <<LDIF || true
dn: ou=$OU,$BASE_DN
objectClass: organizationalUnit
ou: $OU
LDIF
done
if [ ! -s "$SECRET_FILE" ] || [ "${ROTATE:-0}" = 1 ]; then
    umask 077
    head -c 24 /dev/urandom | base64 | tr -d '/+=' > "$SECRET_FILE"
fi
READER_HASH=$(slappasswd -s "$(cat "$SECRET_FILE")")
if ldapsearch $LDAPI -LLL -b "$READER_DN" -s base dn >/dev/null 2>&1; then
    ldapmodify $LDAPI >/dev/null <<LDIF
dn: $READER_DN
changetype: modify
replace: userPassword
userPassword: $READER_HASH
LDIF
else
    ldapadd $LDAPI >/dev/null <<LDIF
dn: $READER_DN
objectClass: organizationalRole
objectClass: simpleSecurityObject
cn: directory-reader
description: read-only phone directory bind (phones, Linphone)
userPassword: $READER_HASH
LDIF
fi

# 6. certbot renewal hook (only where certbot exists)
if [ -d /etc/letsencrypt/renewal-hooks/deploy ]; then
    cat > /etc/letsencrypt/renewal-hooks/deploy/pbx-slapd <<HOOK
#!/bin/sh
# re-copy the renewed voip cert for slapd and restart it
install -m 0644 -o root -g openldap "$CERT_DIR/fullchain.pem" "$TLS_DIR/fullchain.pem"
install -m 0640 -o root -g openldap "$CERT_DIR/privkey.pem" "$TLS_DIR/privkey.pem"
systemctl restart slapd
HOOK
    chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/pbx-slapd
fi

# 7. listeners (after TLS is configured)
if [ "$LDAP_PLAIN_LAN" = 1 ] && [ -n "$LAN_IP" ]; then
    SERVICES="ldap://$LAN_IP:389/ ldaps:/// ldapi:///"
else
    SERVICES="ldaps:/// ldapi:///"
fi
sed -i "s#^SLAPD_SERVICES=.*#SLAPD_SERVICES=\"$SERVICES\"#" /etc/default/slapd
restart_slapd
echo "slapd ready: base $BASE_DN, listeners: $SERVICES"
echo "read-only bind DN: $READER_DN   password: in $SECRET_FILE (root only)"
