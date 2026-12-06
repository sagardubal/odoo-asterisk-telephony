#!/bin/bash
# certbot-deploy-hook.sh - copy a renewed Let's Encrypt certificate to /etc/asterisk/keys and reload
# Asterisk TLS (no restart, calls stay up). Certbot runs it after each successful renewal.
# Install:  install -m 0755 security/certbot-deploy-hook.sh /etc/letsencrypt/renewal-hooks/deploy/pbx-asterisk.sh
# Test:     RENEWED_LINEAGE=/etc/letsencrypt/live/<PBX_DOMAIN> security/certbot-deploy-hook.sh
# Reads PBX_DOMAIN, PBX_TLS_CERT, PBX_TLS_KEY, PBX_TLS_CA from /etc/pbx/pbx.env (override: PBX_ENV=/path).
# Other lineages (other domains on the same host) are ignored.
# The HTTP server (WSS port) re-reads the certificate on reload. A PJSIP TLS transport with allow_reload=no
# (the default, see config/templates/pjsip.transports_custom.conf.tmpl) keeps the OLD certificate until Asterisk
# restarts. Set PBX_CERT_RESTART=1 in the hook's environment (certbot: --deploy-hook "env PBX_CERT_RESTART=1 ...")
# to also run the graceful "core restart when convenient" (waits for active calls to end).
set -euo pipefail
ENV=${PBX_ENV:-/etc/pbx/pbx.env}
[ -r "$ENV" ] || { echo "cannot read $ENV" >&2; exit 1; }
envget() { sed -n "s/^$1=//p" "$ENV" | tail -1; }
DOMAIN=$(envget PBX_DOMAIN); CERT=$(envget PBX_TLS_CERT); KEY=$(envget PBX_TLS_KEY); CA=$(envget PBX_TLS_CA)
[ -n "$DOMAIN" ] && [ -n "$CERT" ] && [ -n "$KEY" ] || { echo "PBX_DOMAIN, PBX_TLS_CERT, PBX_TLS_KEY must be set in $ENV" >&2; exit 1; }
LIVE=${RENEWED_LINEAGE:-/etc/letsencrypt/live/$DOMAIN}
[ "$(basename "$LIVE")" = "$DOMAIN" ] || { echo "lineage $(basename "$LIVE") is not $DOMAIN: nothing to do"; exit 0; }
[ -r "$LIVE/fullchain.pem" ] && [ -r "$LIVE/privkey.pem" ] || { echo "no certificate files in $LIVE" >&2; exit 1; }
# the new key must match the new certificate before anything is replaced
[ "$(openssl x509 -in "$LIVE/fullchain.pem" -noout -pubkey | openssl sha256)" = \
  "$(openssl pkey -in "$LIVE/privkey.pem" -pubout | openssl sha256)" ] || { echo "certificate and key do not match" >&2; exit 1; }

put() {  # put <source> <dest> <mode>: atomic copy, owner asterisk
  local tmp; tmp=$(mktemp "$2.XXXXXX")
  install -m "$3" -o asterisk -g asterisk "$1" "$tmp"
  mv "$tmp" "$2"
}
install -d -m 0750 -o asterisk -g asterisk "$(dirname "$CERT")"
put "$LIVE/fullchain.pem" "$CERT" 0644
put "$LIVE/privkey.pem" "$KEY" 0600
[ -z "$CA" ] || [ ! -r "$LIVE/chain.pem" ] || put "$LIVE/chain.pem" "$CA" 0644

# reload: PJSIP re-reads its TLS transports, the HTTP server (WSS) re-reads its certificate
asterisk -rx 'module reload res_pjsip.so' </dev/null >/dev/null
asterisk -rx 'module reload http' </dev/null >/dev/null || asterisk -rx 'core reload' </dev/null >/dev/null
[ "${PBX_CERT_RESTART:-0}" != 1 ] || asterisk -rx 'core restart when convenient' </dev/null >/dev/null
echo "certificate for $DOMAIN installed: $CERT, $KEY"
