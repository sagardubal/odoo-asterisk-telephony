# Security notes: Odoo addon and connector

Scope: `odoo/pbx_telephony` and `connector/`. The Asterisk side is covered in `asterisk/security/`.

## Model

| Link | Authentication | Network control |
|---|---|---|
| PBX -> Odoo (`/pbx_telephony/route`, `call_event`, ...) | shared token, header `X-PBX-Token` only (a `token=` query parameter is refused), constant-time compare | optional IP allow-list (system parameter, exact IPs or CIDR), HTTPS |
| Odoo -> connector (`/c2c`, `/pbx/*`, `/tts`) | connector token (`X-PBX-Connector-Token` = `[recordings] admin_token`), constant-time compare | IP allow-list required (IPs or CIDR; empty = nobody), bind `127.0.0.1` by default, failed-token limit per IP (HTTP 429) |
| Browser -> Odoo recording (`/pbx_telephony/recording/<id>`) | Odoo session + record rules + private-recording group | Odoo -> connector uses an HMAC-signed URL valid for at most `max_ttl` s, signed with `[recordings] secret`, which is not the admin token; the connector URL is never shown to the browser |
| Client app -> Call API | API key (hashed in the database, shown once), scoped to teams | optional per-key IP allow-list |
| External analysis API <-> Odoo | one-off token per call (hash stored), 48 h | token only |
| PA player -> Odoo | device key (Bearer) | none beyond the key |

## Fixed while packaging

1. Connector: an empty `allowed_ips` list allowed every client IP (fail open) for `/recording`,
   `/c2c`, `/tts` and `/pbx/*`. It now allows nobody. Test: `connector/tests/test_security.py`.
2. Connector: the token compare raised `TypeError` (HTTP 500) for a non-ASCII header value. Both
   the token and the signature compare now use bytes (`recordings.secure_eq`); the bot call API too.
3. Connector: no system user, config file mode not forced. `install.sh` now creates the system
   user `pbx-connector`, forces 0600 on the ini file, and the units run with `NoNewPrivileges`,
   `ProtectSystem=strict`, `PrivateTmp`, `ReadWritePaths`, `ProtectHome` and kernel protections.
4. Defaults: the connector config no longer ships real hosts, IPs or domains.
5. No secret is logged: request logging drops the query string (signatures, keys); the config
   check prints no token; the Odoo recording proxy logs no URL.

6. Odoo: the `token=` query parameter is gone from `/pbx_telephony/*` (header `X-PBX-Token` only).
   The connector and the AGI scripts already used the header. Test: `tests/test_controller.py`.
7. Two secrets. `[recordings] secret` (Odoo: `pbx_telephony.recording_secret`) only signs recording
   URLs. `[recordings] admin_token` (Odoo: `pbx_telephony.connector_token`) is the header for
   `/c2c`, `/tts` and `/pbx/*`. An empty admin token refuses every such request (fail closed).
8. Allow-lists take exact IPs or CIDR ranges (stdlib `ipaddress`): connector `[recordings]` and
   `[botcall]` `allowed_ips`, Odoo `pbx_telephony.allowed_ips` and the per-key API allow-list. A bad
   entry in the connector ini stops start-up; a bad entry in Odoo never matches.
9. Connector: failed token or signature checks are limited per source IP (default 10 in 300 s,
   then HTTP 429; `fail_limit`, `fail_window`, 0 = off). In memory only.
10. Connector default bind is `127.0.0.1`; the example ini says so. TLS is not built in: see
    `connector/HTTP-API.md` (reverse proxy snippets for Caddy and nginx).
11. Phone numbers no longer assume India: `pbx_telephony.default_country_code` (else the company
    country's phone code), `pbx_telephony.forward_number_regex` (default any E.164), connector
    `[routing] default_country_code` and `forward_number_regex`.
12. Odoo: the route-token compare no longer raises (HTTP 500) on non-ASCII input.

## Open items

1. **No rate limit or lockout in Odoo** on token failures (the connector has one). Failed requests
   are logged with the client IP. Recommendation: fail2ban filter on the Odoo log, or limit the
   `/pbx_telephony/*` routes in the reverse proxy. Set `pbx_telephony.allowed_ips`.
2. **Odoo allow-list needs the real client IP.** Odoo checks `remote_addr`: behind a reverse proxy
   enable `proxy_mode` or the check sees the proxy address. An empty Odoo allow-list means "token
   only". Recommendation: always set it.
3. **Behind a reverse proxy the connector limiter sees one client** (the proxy). Add limits at the
   proxy. A restart clears the connector counters.
4. **No TLS in the connector** (by design): bind to LAN/VPN or terminate TLS in front. Recommendation:
   proxy on the PBX host, connector on `127.0.0.1`.
5. **Root mode.** `[pbxadmin]` (fwconsole, PHP helper) and `[ldap]` need root. Use
   `install.sh --root` only when you need them; the helper runs through `systemd-run`.
   The PHP helper trusts the connector: keep `/pbx/*` reachable from the Odoo host only.
6. **Plaintext secrets at rest.** `pbx_telephony.route_token`, `recording_secret`,
   `connector_token` and the Plivo token are system parameters (readable by Settings
   administrators). The connector ini holds its secrets in a 0600 file. The directory reader
   password is a root-only file that `/pbx/ldap-reader` hands to Odoo. Recommendation: limit who is
   a Settings administrator; rotate the secrets when that group changes.
7. **Webhook SSRF.** Call API webhook URLs are set by administrators. Plain HTTP to private
   addresses is allowed on purpose (LAN apps). Restrict who can edit API keys.
8. **Boards.** `[board]` pages use an IP allow-list (CIDR) and an optional key in the URL; an empty
   list allows every address. Keep it set.
9. **Number plan.** No per-country length or mobile/landline check beyond `forward_number_regex`;
   stored normalised partner numbers do not update when the country code changes (re-save them).
10. **Raw SQL.** `models/pbx_telephony_router.py` builds some SQL with f-strings from module
    constants (no user input). Keep it that way; review before extending.
11. **Not audited.** The OWL front end, `static/lib/sip.js` (SIP.js, MIT) and the PHP helper had
    no separate security review.
