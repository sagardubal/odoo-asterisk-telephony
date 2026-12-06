# Integration notes: PBX <-> Odoo

Read with `AGENTS.md` (steps) and `connector/ASTERISK-CONTRACT.md` (everything the connector reads
or writes on the Asterisk side). Status: production-derived; the dialplan loads in an Asterisk 22 container, but no automated test runs on a
live PBX. Test on a spare DID first.

## What is wired by what

| Link | Wire | Secret | Where it is set |
|---|---|---|---|
| PBX -> Odoo (routing AGI, CDR events, outbound caller ID, directory) | HTTPS, header `X-PBX-Token` | Odoo routing token (`pbx_telephony.route_token`, made by Odoo) | connector `[odoo] token` in both ini files |
| Odoo -> connector (click-to-call, extension push, status, TTS) | HTTP on a private address, header `X-PBX-Connector-Token` | connector admin secret | connector `[recordings]`; Odoo Settings > Telephony |
| Browser -> Odoo -> connector (recording stream) | Odoo session, then HMAC-signed URL | recording-signing secret | connector `[recordings]`; Odoo Settings > Telephony |
| Browser -> Asterisk (softphone) | WSS `wss://<PBX_DOMAIN>:<PBX_WSS_PORT>/ws`, SIP over WebSocket | per-extension SIP password | Odoo user VOIP tab; FreePBX extension |
| Connector -> Asterisk | AMI on 127.0.0.1:5038 | AMI user secret | `/etc/asterisk/manager_custom.conf`; connector `[ami]` |
| Connector -> MariaDB | read-only user on `asteriskcdrdb.cdr` | `pbxcdr` password | connector `[cdr]` |

Use a different secret for each row. Generate each with `openssl rand -hex 32`. Key names in the
connector ini may change between releases: `connector/connector.ini.example` is the truth.

Allow-lists: the connector `[recordings]` allow-list names the Odoo host (an empty list allows
nobody). The Odoo setting "PBX IP Allow-list" names the PBX host (empty means token only). Behind a
reverse proxy, set Odoo `proxy_mode = True` or Odoo sees the proxy address.

## Dialplan shipped for the integration

`asterisk/config/render.py` renders two files from `asterisk/config/templates/`: `extensions_custom.conf`
(base contexts, FreePBX includes it) and `extensions_pbx_custom.conf` (included by the first). Variables are in
`asterisk/config/example.env`. After a change: render, then `asterisk -rx 'dialplan reload' </dev/null`.

| Context | File | Needed for | Status |
|---|---|---|---|
| `from-trunk` | extensions_custom | inbound calls: Odoo AGI, then AstDB `PBX/did/<DID>`, then default | required |
| `ring-device`, `call-record`, `vm-fallback`, `vm-fallback-done`, `outcid`, `call-spy` | extensions_custom | routing, recording, voicemail, outbound caller ID, listen-in | required |
| `c2c` | extensions_pbx_custom | click-to-call (AMI Originate target) | required for click-to-call |
| `mobile-leg` | extensions_pbx_custom | helper that dials a mobile through the trunk | needed by `ring-person`, `away` |
| `ring-person` | extensions_pbx_custom | per-person forwarding (`pbx-fwd-sync`) | optional |
| `away` | extensions_pbx_custom | ring modes from `pbxadmin` (call forward `88<n>`) | optional |
| `messages` | extensions_pbx_custom | SIP MESSAGE bridge | optional |
| `pickup`, `pickup-groups` | extensions_pbx_custom; `extensions_pbx_pickup.conf` is written by `pbx-pickup-sync` | call pickup | optional |
| `botcall-voice` | extensions_pbx_custom | bot calls; does nothing until AstDB `PBX/botcall_audio` is set | optional |

### Inbound routing

`[from-trunk]` runs in this order:

1. `pbx-route.agi <caller> <DID>` asks Odoo. It sets the `DP_*` variables of `connector/ASTERISK-CONTRACT.md`.
   A sticky agent (`DP_ROUTE_REASON=affinity`) rings first. Odoo forwarding stages in AstDB
   (`PBX/fwd1..5/<DID>`, written by `pbx-fwd-sync`) follow. Then the owner devices (`DP_TARGETS`, then `DP_TARGETS2`),
   the owner mobile (`DP_FORWARD`), the queue, and `vm-fallback` with box `DP_VM_BOX`.
2. If the AGI is missing, or Odoo or the connector failed (`DP_ROUTE_REASON` empty, `error`, `connector_error`):
   the AstDB table. Set one: `asterisk -rx 'database put PBX/did 15551230100 100'` (DID digits only).
3. No table entry: the default queue the AGI returned, then `PBX_DEFAULT_DEST`, then voicemail.

Point the carrier route at `from-trunk`. Test on a spare DID first. Keep a default queue (`[routing] default_queue`)
whose no-answer goes to voicemail. If the DID reaches the dialplan in another form than Odoo stores it
(leading `00`, `+`, national `0`), add a `Set(DP_K=...)` line at the top of `from-trunk`.

### Click-to-call

The connector (`c2c.py`) originates the agent device into `[c2c]` with `DP_C2C_ID`, `DP_C2C_EXT`, `DP_C2C_ANN`,
`DP_C2C_CONFIRM`, `DP_C2C_PROMPT`, `DP_C2C_DID`. `[c2c]` plays the announcement (mobile legs: "press 1" first),
sends `UserEvent PbxC2C` (`CONNECTING`, `NOCONFIRM`, then the `Dial` result), and dials the customer through
`from-internal` as the agent. `DP_C2C_DID` becomes the customer-leg caller ID through `outcid`. Set
`PBX_C2C_DIAL_TIMEOUT` equal to `[c2c] customer_timeout` in the connector ini.

### Users the connector needs

`asterisk/install/30-integration-users.sh --env /etc/pbx/pbx.env` creates, idempotently, the AMI user (local only,
`manager_custom.conf`, `0600 asterisk:asterisk`) and the read-only MariaDB user on `asteriskcdrdb.cdr`. It stores the
secrets in `/etc/pbx/integration-secrets.env` (`0600 root`) and never prints them. Copy them into the connector ini
(`[ami] secret`, `[cdr] db_password`).

## Softphone settings in Odoo

1. Settings > Technical > Discuss > PBX Servers (developer mode): Domain = `PBX_DOMAIN`,
   WebSocket link = `wss://<PBX_DOMAIN>:<PBX_WSS_PORT>/ws`, Environment = Production.
2. User > VOIP tab: PBX Server, VoIP username (browser extension, for example `99101`), VoIP password.
3. The certificate on port `PBX_WSS_PORT` must be valid for `PBX_DOMAIN`.

## Order of work

1. PBX up and verified (`asterisk/VERIFY.md`).
2. Odoo addon installed; routing token read.
3. Connector installed, `pbx-connector check` prints `Odoo OK`.
4. Odoo Settings filled; Odoo -> connector `curl` test passes.
5. Softphone registers; test call; CDR appears in Odoo; recording plays.
6. Inbound route pointed at `from-trunk` on a spare DID; then the real DIDs.
7. Optional: click-to-call test, extension push, ring-person, away, messages, pickup, LDAP, paging.
8. Security pass (`AGENTS.md` section 4).
