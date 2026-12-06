# Architecture

## Components

| Component | Runs on | Role |
|---|---|---|
| Asterisk 22 + FreePBX 17 | PBX host (Debian 12) | SIP, media, voicemail, CDR in MariaDB `asteriskcdrdb`, recordings in `/var/spool/asterisk/monitor` |
| `asterisk/` kit | PBX host | install, config templates, firewall, fail2ban, TLS, LDAPS, Grandstream module and provisioning |
| `pbx-connector` | PBX host | bridge between Asterisk and Odoo: CDR poller, AGI scripts, HTTP API (port 8765), AMI client, timers |
| `pbx_telephony` addon | Odoo 18 Community | routing logic, call log, softphone UI, settings, extension and DID management |
| SIP.js softphone | user browser | registers an Odoo user's extension to Asterisk over WSS |
| OpenLDAP (optional) | PBX host | read-only phone book on LDAPS 636 for desk phones |
| PA player (optional) | Raspberry Pi | plays schedules and pages from Odoo (`/pbx_pa/api/v1/*`) |

## Flows

### Inbound call

1. The carrier or a gateway sends the call to the inbound context.
2. The dialplan runs `pbx-route.agi` (when you wire it, see `INTEGRATION.md`). The AGI asks Odoo
   `/pbx_telephony/route` with the header `X-PBX-Token`, with a timeout of `route_timeout_ms`.
3. Odoo picks the target: the agent who spoke to the caller recently (sticky agent), the lead owner, the
   DID owner or the team queue. It returns the targets, ring times and an optional forward to a mobile.
4. The AGI sets `DP_*` variables; the dialplan dials them. If Odoo is slow or down, the AGI falls back
   to `[routing] default_queue`, whose no-answer goes to voicemail.
5. The call is recorded with `call-record`; the file name goes into `CDR(recordingfile)`.

### Call log

1. The connector polls `asteriskcdrdb.cdr` (read-only user) every `poll_seconds`.
2. A call that has been quiet for `settle_seconds` becomes one event.
3. The connector posts it to Odoo `/pbx_telephony/call_event`. A spool keeps events while Odoo is down.
4. Odoo stores the call, links the contact or lead, and updates affinity (who owns the customer).

### Recording playback

1. The user opens a call in Odoo. Odoo checks the user session, record rules and the private-recording rule.
2. Odoo builds an HMAC-signed, short-lived URL and streams the file from the connector. The browser never
   sees the connector address.

### Click-to-call

1. The user clicks a phone number. Odoo posts a job to the connector `/c2c` (secret + IP allow-list).
2. The connector sends an AMI `Originate` into the `c2c` context: the user's phone rings first, then the customer.
3. The connector reports the result back to Odoo (`/pbx_telephony/c2c_status`).

### Extension push (optional)

Odoo is the master for extensions. A change in Odoo goes to `POST /pbx/extensions` on the connector,
which runs a PHP helper and `fwconsole` (needs root mode), then one debounced `fwconsole reload`.

### Softphone

The browser loads SIP.js (`static/lib/sip.js`) and registers over `wss://<domain>:8089/ws` with the user's
extension. A PBX Server record in Odoo (`voip.pbx`) holds the domain and WebSocket URL; the user record
holds the extension and SIP password.

### Phone book and presence

Odoo publishes the directory into OpenLDAP (`[ldap]`). Grandstream phones read it over LDAPS.
BLF keys use standard dialog subscriptions. Presence Watcher keys use the PIDF supplement module in
`asterisk/modules/`.

## Trust boundaries

| Boundary | Control |
|---|---|
| Internet to PBX | only TLS SIP (5061), WSS (8089) and RTP; rate limits; fail2ban; nothing else (`asterisk/security/pbx-firewall.sh`) |
| PBX to Odoo | HTTPS, shared token header, optional Odoo IP allow-list |
| Odoo to connector | shared secret header, connector IP allow-list (empty = nobody), private bind address |
| Recordings | Odoo session and record rules, then signed URL |
| Connector to Asterisk | AMI on loopback only |
| Secrets files | mode 0600; the AGI ini holds only what the AGI needs |

Details and open items: `SECURITY-NOTES.md`.

## State and data

| Data | Where |
|---|---|
| Calls, people, DIDs, extensions, settings | Odoo database |
| Inbound DID table, forwarding stages, outbound caller ID | Asterisk AstDB (`PBX/*`), written by `pbx-fwd-sync` or by hand |
| CDR | MariaDB `asteriskcdrdb` |
| Recordings, voicemail | `/var/spool/asterisk/` on the PBX |
| Connector state and spools | `/var/lib/pbx-connector`, `/var/spool/pbx-connector` |
| Config and secrets | `/etc/pbx/pbx.env`, `/etc/pbx-connector.ini`, `/etc/pbx-connector-agi.ini` |

AstDB can corrupt on power loss: see `AGENTS.md` section 6 for the check and restore.
