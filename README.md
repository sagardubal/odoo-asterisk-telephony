# odoo-asterisk-telephony

FreePBX / Asterisk and Odoo 18 CRM telephony in one repository. A WebRTC softphone inside Odoo,
click-to-call, sticky-agent call routing, call logs and recordings on the CRM record, extension push
from Odoo to the PBX, an LDAP phone book, and Grandstream BLF and presence keys.

Author: Sagar Dubal. Repository: https://github.com/sagardubal/odoo-asterisk-telephony.
Status: v0.1.0, derived from a production system. See "Status" for what is tested.

## What you get

- **Odoo addon `pbx_telephony`** (Odoo 18 Community): SIP.js softphone in the browser, click-to-call from
  any phone field, routing endpoint (sticky agent by recent contact, lead owner, DID owner or team
  queue, staged ringing, forward to mobile), call log with reports and dashboard, recordings with access
  rules, voicemail, DID, trunk, gateway and extension management, phone board, Call API v1 with webhooks,
  PA (public address) schedules.
- **`pbx-connector`**: a Python service (standard library only) on the PBX host. It posts calls from the
  FreePBX CDR to Odoo, answers routing and caller-ID lookups, streams signed recordings, starts
  click-to-call, and can push extensions to FreePBX.
- **Asterisk / FreePBX kit**: install scripts for Debian 12 + FreePBX 17 + Asterisk 22, config templates
  rendered from one env file, firewall, fail2ban, SSH and TLS hardening, LDAPS phone book, Grandstream
  provisioning, a presence module for Grandstream phones, and an optional Raspberry Pi PA player.

## Architecture

```mermaid
flowchart LR
  subgraph Browser
    SP[Odoo softphone<br/>SIP.js]
  end
  subgraph Odoo["Odoo 18 server"]
    ADD[pbx_telephony addon]
  end
  subgraph PBX["PBX host: Debian 12, FreePBX 17, Asterisk 22"]
    AST[Asterisk PJSIP<br/>TLS 5061, WSS 8089, RTP]
    CON[pbx-connector<br/>HTTP 8765, AGI, CDR poller]
    DB[(MariaDB<br/>asteriskcdrdb)]
    LDAP[OpenLDAPS 636]
  end
  PH[Desk phones<br/>Grandstream]
  CAR[SIP carrier / gateways]
  SP -- "WSS, SIP" --> AST
  PH -- "TLS or LAN SIP, BLF" --> AST
  CAR -- "SIP trunk" --> AST
  AST -- "AGI: route, caller ID" --> CON
  AST -- "CDR rows" --> DB
  CON -- "read CDR" --> DB
  CON -- "HTTPS, X-PBX-Token:<br/>route, call_event" --> ADD
  ADD -- "HTTP, secret + IP allow-list:<br/>c2c, extensions, recordings" --> CON
  CON -- "AMI 127.0.0.1" --> AST
  PH -- "LDAPS phone book" --> LDAP
  CON -- "directory sync" --> LDAP
```

More detail: `docs/ARCHITECTURE.md`.

## Quick start: point your AI agent at AGENTS.md

Give your coding agent (Claude Code, Codex, Cursor, or similar) this repository and say:

> Read AGENTS.md and integrate this. Ask me for every secret and real value.

`AGENTS.md` holds the discovery questions, the numbered steps for the PBX (Track A) and for Odoo
(Track B), a mandatory security pass, a report template and troubleshooting. The agent stops and asks
before it reboots a host, applies a firewall on a remote box, or changes a production Odoo database.

## Manual path

1. PBX: `asterisk/install/README.md` (base, FreePBX, config render), then `asterisk/security/CHECKLIST.md`,
   then `asterisk/VERIFY.md`.
2. Odoo: `docs/odoo/INSTALL.md`.
3. Connector: `connector/README.md`; keys in `connector/connector.ini.example`.
4. Wire them: `docs/INTEGRATION.md`.
5. Check security: `docs/SECURITY-NOTES.md`, then `bash scripts/check-secrets.sh` before you publish a fork.

## Repository layout

| Path | Content |
|---|---|
| `AGENTS.md` | instructions for an AI coding agent |
| `asterisk/` | install scripts, config templates and `example.env`, security, Grandstream module (C), provisioning, paging, `VERIFY.md` |
| `connector/` | `pbx-connector` service, AGI scripts, systemd units, OpenLDAP installer, `ASTERISK-CONTRACT.md` |
| `odoo/pbx_telephony/` | the Odoo 18 addon |
| `docs/` | `ARCHITECTURE.md`, `INTEGRATION.md`, `SECURITY-NOTES.md`, Odoo and connector API docs |
| `scripts/check-secrets.sh` | secret scan for the working tree |
| `NOTICE`, `SECURITY.md`, `CONTRIBUTING.md`, `LICENSE` | legal and project files |

## Status

v0.1.0. The code comes from a production system and was cleaned for release. Test counts at the time
of writing:

| Part | Result |
|---|---|
| Odoo addon (stock `odoo:18` container) | 307 tests pass |
| Connector (`python3 -m pytest connector -q`) | 190 pass, 5 skipped (need `php`) |
| Asterisk side (config renderer, provisioning, PA agent) | 14 pass |

Not covered by automated tests: the install scripts, firewall, dialplan and PJSIP templates, the
Grandstream module build on versions other than 22.11, and the live link between a real PBX and a
real Odoo. These are adapted from production: verify them on a fresh host. Known limits and open
security items: `docs/SECURITY-NOTES.md`, `docs/odoo/INSTALL.md`.

## Related

- [whatsapp-mcp](https://github.com/sagardubal/whatsapp-mcp): a WhatsApp MCP server for Claude and other AI assistants, with one bridge per phone number.
- [m365-bridge](https://github.com/sagardubal/m365-bridge): one HTTP API for several Microsoft 365 mailboxes and calendars.

## Licence

- The repository is **AGPL-3.0-or-later** (`LICENSE`).
- `asterisk/modules/` (the Grandstream presence module, C) is **GPL-2.0-only**, because it links into
  Asterisk. Text: `asterisk/modules/LICENSE-GPL-2.0`.
- The Odoo addon `pbx_telephony` is derived from the OCA module `voip_oca` (Dixmit, Tecnativa, Odoo
  Community Association). Their copyright and credits stay in the addon (`odoo/pbx_telephony/readme/`).
- `odoo/pbx_telephony/static/lib/sip.js` is SIP.js 0.21.2 and keeps its own licence (MIT; see the file
  header). It contains parts of JsSIP (MIT).

Full list: `NOTICE`. Copyright 2026 Sagar Dubal for the original work in this repository.

## Contributing and security

`CONTRIBUTING.md`. Report a vulnerability through a private GitHub security advisory: `SECURITY.md`.
