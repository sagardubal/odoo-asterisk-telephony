# Install

Target: Debian 12, FreePBX 17, Asterisk 22 (Sangoma packages), PJSIP only (no chan_sip).

1. Base: `sudo install/00-base.sh [--vmware]`.
2. FreePBX: run the official installer from Sangoma (`sng_freepbx_debian_install.sh`, FreePBX GitHub
   organisation) on the clean host, with stdin from a terminal. Choose Asterisk 22.
   This repo does not re-implement it. Offline install: mirror the Sangoma apt repo and point the
   installer at the mirror; keep the `.deb` files for the pinned versions (`pins.env`).
3. FreePBX GUI (once): Settings > Asterisk SIP Settings: External Address = your public IP, Local
   Networks, TLS certificate (`PBX_TLS_CERT`), enable WebSocket (WSS) and TLS transports, RTP range as in `pbx.env`.
4. Config: `sudo mkdir -p /etc/pbx && sudo cp config/example.env /etc/pbx/pbx.env`, edit, then
   `sudo install/20-postinstall.sh --env /etc/pbx/pbx.env`.
5. Harden: follow `security/CHECKLIST.md`.
6. Verify: `asterisk/VERIFY.md`.

Lessons built into the scripts:
- VMware Tools copies the host clock at first start; chrony `makestep 1 -1` and `--vmware` stop clock steps from dropping registrations.
- The FreePBX sysadmin Apache hook can lose its execute bit; a systemd drop-in runs it with bash.
- `fwconsole` reads stdin; scripts call it with `</dev/null`.
- Transports have `allow_reload=no`: a transport change needs `core restart when convenient`.
- AstDB (`/var/lib/asterisk/astdb.sqlite3`) can corrupt on power loss: run `sqlite3 ... 'pragma integrity_check'` after an unclean stop and restore the last backup copy if it fails. Never install a copy next to an old `-journal` file; delete `-journal/-wal/-shm` first.
- Cron has a short PATH: put `/usr/sbin` in every cron script.
- Back up `/etc/asterisk`, the `asterisk` and `asteriskcdrdb` databases, LDAP, certificates, voicemail and custom sounds nightly; test a restore.
