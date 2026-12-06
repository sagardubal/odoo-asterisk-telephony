# pbx-connector

A small Python service (standard library only) that runs on the PBX host (Asterisk
with FreePBX) and connects it to the Odoo addon `pbx_telephony` (`odoo/pbx_telephony`).

What it does:

| Part | Direction | What |
|---|---|---|
| CDR poller (`cdr.py`) | PBX -> Odoo | Reads the FreePBX CDR (MariaDB, read-only user), builds one event per call, posts it to Odoo `/pbx_telephony/call_event`. A spool keeps events while Odoo is down. |
| Routing AGI (`bin/pbx-route.agi`) | PBX -> Odoo | Asks Odoo `/pbx_telephony/route` who should get an inbound call. Falls back to a default queue. |
| Outbound caller ID AGI (`bin/pbx-outcid.agi`) | PBX -> Odoo | Asks Odoo `/pbx_telephony/outbound_cid` for the caller ID of an extension. |
| HTTP API (`recordings.py`, port 8765) | Odoo -> PBX | Signed recording stream, click-to-call (`/c2c`), text to speech (`/tts`), extension push and status (`/pbx/*`). |
| Extension push (`pbxadmin.py`, `bin/pbx-ext.php`) | Odoo -> PBX | Odoo is the master for FreePBX extensions: create, rename, password, disable, delete. Off by default. |
| Directory sync (`directory.py`) | Odoo -> PBX | Publishes the phone book into OpenLDAP (`directory/`). |
| `pbx-fwd-sync` timer | Odoo -> PBX | Per-number forwarding and caller tunes into AstDB. |
| `pbx-pickup-sync` timer | Odoo -> PBX | Call pickup groups into a dialplan include. |
| `pbx-watch`, `pbx-gateway-watch` timers | PBX -> webhook | Health watchdogs. Alerts go to a signed notification webhook (`[notify]`). |
| SIP MESSAGE bridge (`messaging.py`) | both | Desk phone messages <-> Odoo Discuss. Off by default. |
| Staff boards, dial codes (`board.py`, `dialcode.py`) | PBX -> screen / webhook | Optional. |
| Bot calls (`botcall.py`) | external -> PBX | Optional. Lets an external AI voice bot start an outbound call. Off by default. |

## Install

```sh
sudo ./install.sh          # runs as the system user pbx-connector
sudo ./install.sh --root   # runs as root (needed for [pbxadmin] and [ldap])
```

The script is idempotent. It creates the system user `pbx-connector` (group `asterisk`),
copies the code to `/usr/local/lib/pbx-connector`, creates the state and spool directories,
installs `/etc/pbx-connector.ini` (mode 0600, never overwritten) and the systemd units
(hardened: `NoNewPrivileges`, `ProtectSystem=strict`, `PrivateTmp`, `ReadWritePaths`).
Then edit the ini file (every key is documented in `connector.ini.example`) and run:

```sh
sudo systemctl enable --now pbx-connector
sudo systemctl enable --now pbx-watch.timer pbx-fwd-sync.timer   # optional
/usr/local/lib/pbx-connector/bin/pbx-connector check              # Odoo reachable, token valid
```

## Paths

| Path | Content |
|---|---|
| `/etc/pbx-connector.ini` | full config (0600) |
| `/etc/pbx-connector-agi.ini` | `[odoo]`, `[routing]`, `[notify]`, `[dialcodes]`, `[board]` only; readable by the `asterisk` group |
| `/usr/local/lib/pbx-connector` | code |
| `/var/lib/pbx-connector` | state |
| `/var/spool/pbx-connector` | spools (messages, board) |

## Tests

```sh
python3 -m pytest connector -q
```

Five tests need `php` and are skipped without it (`tests/test_pbxadmin.py`, the PHP helper against a FreePBX stub).

See also: `ASTERISK-CONTRACT.md` (what the dialplan must provide), `../docs/connector/`,
`../docs/SECURITY-NOTES.md`.
