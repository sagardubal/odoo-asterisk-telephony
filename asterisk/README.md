# Asterisk / FreePBX side

Everything to run a small-office PBX on **Debian 12 + FreePBX 17 + Asterisk 22** (Sangoma packages,
version pinned), PJSIP only. Components:

| Dir | What |
|---|---|
| `install/` | idempotent base tuning, post-install, connector users (`30-integration-users.sh`), apt version pins, Apache hook drop-in |
| `config/` | templates of custom Asterisk confs, `example.env` (every variable), `render.py` (stdlib), tests |
| `security/` | front firewall chains + systemd unit, fail2ban jail, SSH hardening, IPsec template, `CHECKLIST.md` |
| `modules/` | Grandstream PIDF presence supplement (C, GPL-2.0-only), `build.sh`, `install.sh` |
| `provisioning/` | Grandstream provisioning generator, publisher, HTTPS server script |
| `paging/` | optional Raspberry Pi PA player with baresip |
| `VERIFY.md` | test procedure |

Supported: Debian 12, FreePBX 17.0.x, Asterisk 22.x (module tested on 22.11), Grandstream GRP26xx/GXP
phones (BLF, presence), Dinstar/GSM gateways (as PJSIP endpoints), Raspberry Pi (PA player, `arm64` module build).

Quick start: `install/README.md`, then `security/CHECKLIST.md`, then `VERIFY.md`.
Licences: the repository licence applies except `modules/` (GPL-2.0-only). Copyright 2026 Sagar Dubal.
