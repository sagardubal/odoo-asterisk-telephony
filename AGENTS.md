# AGENTS.md: integrate odoo-asterisk-telephony (instructions for an AI coding agent)

You are an AI coding agent (Claude Code, Codex, Cursor or similar). A human pointed you at this
repository and asked you to "integrate this". Read this file fully, then do the job end to end.
Humans: read `README.md` instead.

Repository: https://github.com/sagardubal/odoo-asterisk-telephony (v0.1.0, AGPL-3.0-or-later).
Paths below are relative to the repository root unless they start with `/`.

What this repository gives you:

- Track A: a FreePBX 17 / Asterisk 22 PBX on Debian 12, hardened, with Grandstream BLF and presence.
- Track B: the Odoo 18 Community addon `pbx_telephony` plus the `pbx-connector` service on the PBX host.

The human may want Track A, Track B, or both. Ask (section 1). Do Track A first if both.

---

## 0. Ground rules (never break these)

1. Never commit, push, paste into chat, or log a secret. Never put a real secret in this repository.
2. Ask the human for every secret and every real value in the list below. Do not invent values.
   Do not reuse a value from an example file. Example files contain dummy values on purpose
   (`example.com`, RFC 5737 addresses, `change-me-example-only`, `CHANGE_ME`).
3. Generate every shared secret yourself with `openssl rand -hex 32`. Show the human only where it
   is stored, never the value, unless the human asks.
4. Every file that holds a secret gets mode `0600` (owner root). Files that Asterisk or the AGI
   scripts must read get group `asterisk` and mode `0640`. Check with `stat -c '%a %U:%G' <file>`.
5. Never open port 5060 (plain SIP) to the internet. Never expose SSH, the FreePBX admin web UI,
   AMI (5038), MariaDB (3306), or the connector port (8765) to the internet.
6. STOP and ask the human before any of these steps:
   - reboot of any host;
   - applying the firewall (`security/pbx-firewall.sh`) on a remote host where you have no console
     or out-of-band access (a wrong allow-list locks you out);
   - SSH hardening (`security/ssh-hardening.conf`): keep a second session open until a new login works;
   - any database change on a production Odoo (module install or update, parameter change);
   - restarting Asterisk when calls are active. Check first:
     `asterisk -rx 'core show channels count' </dev/null`. If calls are active, use
     `asterisk -rx 'core restart when convenient' </dev/null` (waits for calls to end) and tell the human.
   - deleting or overwriting any file you did not create.
7. In every script call `fwconsole` and `asterisk -rx` with stdin redirected: `... </dev/null`.
8. Run one step at a time. After each step run its verify command. If the verify fails, stop,
   report the output, and do not continue until the cause is fixed or the human decides.
9. Do not edit code under `odoo/`, `connector/` or `asterisk/` to make a check pass. If you find a
   bug, report it to the human with the file and the evidence.
10. Keep a log of every command you ran and every file you changed. You need it for section 5.
11. Do not use real company names, real phone numbers or real IP addresses of the human in any file
    that goes into git. Real values live only in `/etc/pbx/pbx.env`, `/etc/pbx-connector.ini` and Odoo.

### Secrets and real values: ask the human for exactly these

| Item | Secret? | Used in | Notes |
|---|---|---|---|
| PBX domain (FQDN with DNS A record) | no | `PBX_DOMAIN` | must resolve to the PBX public IP |
| PBX LAN IP, LAN network | no | `PBX_LAN_IP`, `PBX_LAN_NET` | |
| PBX public IPv4 (NAT address) | no | `PBX_PUBLIC_IP` | |
| Networks allowed to reach admin/SIP/LDAPS | no | `PBX_ALLOW_NETS`, `PBX_ALLOW_PUBLIC_IPS`, `PBX_SSH_ALLOW_NETS` | too wide = exposure |
| Email for Let's Encrypt | no | certbot | |
| SIP carrier server, user | no | `PBX_TRUNK_SERVER`, `PBX_TRUNK_USER` | skip if the human sets the trunk in the FreePBX GUI |
| SIP carrier password | YES | `PBX_TRUNK_PASSWORD` | ask; never echo |
| IPsec pre-shared key (only if carrier uses IPsec) | YES | `PBX_IPSEC_PSK` | |
| Admin SSH public key | no | `PBX_ADMIN_USER` | never ask for a private key |
| FreePBX / sudo access to the PBX host | YES | the session itself | |
| Odoo base URL and database name | no | connector `[odoo] base_url` | |
| Odoo administrator access (to install the addon, read Settings) | YES | Track B | ask for a session, not a password in chat, if possible |
| Odoo host IP (for the connector allow-list) | no | connector allowed IPs | |
| PBX host IP as seen by Odoo (for the Odoo allow-list) | no | Odoo PBX IP allow-list | |
| Grandstream phone admin password (only if provisioning) | YES | `gs-secrets.ini` `[phone] admin_password` | |
| Notification webhook URL and secret (only if watchdogs or dial codes) | secret YES | connector `[notify]` | optional |

You generate (do not ask): connector admin secret, recording-signing secret, AMI user secret,
`pbxcdr` MariaDB password, connector-to-Odoo bot tokens. The Odoo routing token is created by
Odoo on install: read it from Odoo, do not invent it.

---

## 1. Discovery questions (ask before you touch anything)

Ask the human, in one message, and wait for the answers.

| Question | Variable or decision | Example |
|---|---|---|
| Which track: A (PBX), B (Odoo), or both? | scope | both |
| Is the PBX host a fresh Debian 12 install? Is it a VM (VMware)? Can you reach its console without SSH? | `00-base.sh --vmware`; firewall safety | fresh, VMware, console yes |
| PBX domain | `PBX_DOMAIN` | `pbx.example.com` |
| PBX LAN IP and network | `PBX_LAN_IP`, `PBX_LAN_NET` | `192.0.2.10`, `192.0.2.0/24` |
| PBX public IP | `PBX_PUBLIC_IP` | `203.0.113.10` |
| Networks and fixed public IPs that may use SIP, SSH, LDAPS | `PBX_ALLOW_NETS`, `PBX_ALLOW_PUBLIC_IPS` | `192.0.2.0/24` |
| Do remote phones or browsers connect from the internet (TLS SIP, WSS)? | firewall, TLS | yes: WSS on 8089 |
| Extension numbering: desk phones, browser phones (WebRTC), voicemail box, default queue | connector `[routing]` | desk `101`, browser `99101`, queue `400` |
| SIP carrier: details, or "I add it in the FreePBX GUI"? Does it need IPsec? | `PBX_TRUNK_*` | GUI |
| Grandstream phones with BLF or presence keys? Which Asterisk version (module build)? | modules | yes, 22.11.0 |
| Provision phones? CSV of MAC, extension, site, name | provisioning | yes |
| LDAP phone book for the phones? | `PBX_LDAP_*` | yes |
| Paging (PA player on a Raspberry Pi)? | `PBX_PAGE_*`, `PBX_PA_EXT` | no |
| Odoo URL, database, is it production, where does it run (same host or other)? Does a reverse proxy sit in front? | Track B | `https://odoo.example.com`, production, other host, proxy yes |
| Default country dial code for 10-digit national numbers | Odoo and connector setting | `+1` |
| Does Odoo push extensions to FreePBX (needs the connector as root)? | `[pbxadmin] enabled` | no at first |
| Backups: is there a recent backup of the PBX and the Odoo database? | safety | yes |

If an answer is missing, write "UNKNOWN", ask again, and do not guess.

Then pick the install path:

- Track A only: sections 2, 4, 5.
- Track B only: sections 3, 4, 5. The PBX must already exist and meet section 2 results.
- Both: 2, 3, 4, 5.

---

## 2. Track A: Asterisk / FreePBX

Target: Debian 12, FreePBX 17.0.x, Asterisk 22.x (module tested on 22.11), PJSIP only.
Run steps as root on the PBX host. Copy this repository to the PBX host first
(for example `git clone https://github.com/sagardubal/odoo-asterisk-telephony /opt/odoo-asterisk-telephony`),
then `cd /opt/odoo-asterisk-telephony`.

Status of the parts:

- TESTED by automated tests: `asterisk/config/render.py` (`asterisk/config/test_render.py`),
  `asterisk/provisioning/gs_provision.py`, `asterisk/paging/pa_agent.py`.
- PRODUCTION-DERIVED, verify on a fresh host (no automated test): `asterisk/install/*.sh`, the
  dialplan templates (`extensions_custom`, `extensions_pbx_custom`, `extensions_override_freepbx`; syntax-loaded in an Asterisk 22 container, never run on a live FreePBX), `install/30-integration-users.sh`, `security/certbot-deploy-hook.sh`, the PJSIP templates
  (`pjsip.transports_custom` and the other `pjsip.*` templates), the firewall, fail2ban jail,
  OpenLDAP installer, Grandstream module build on other Asterisk versions.

### A1. Base system

1. Check the OS: `. /etc/os-release; echo "$ID $VERSION_ID"`. Verify: `debian 12`. Else stop and ask.
2. Run base tuning. On VMware add `--vmware`:
   `bash asterisk/install/00-base.sh --vmware`
   Verify: `chronyc tracking </dev/null | grep 'Leap status'` shows `Normal`, and
   `grep '^makestep' /etc/chrony/chrony.conf` shows `makestep 1 -1`.

### A2. FreePBX and Asterisk

3. Run the official Sangoma FreePBX installer for Debian 12 (`sng_freepbx_debian_install.sh` from the
   FreePBX GitHub organisation) with stdin from a terminal. Choose Asterisk 22. This repository does
   not re-implement the installer. STOP and ask the human if the host has no internet access
   (offline install needs an apt mirror: see `asterisk/install/README.md`).
   Verify: `systemctl is-active asterisk mariadb apache2 </dev/null` prints three lines `active`.
4. Check the Asterisk version: `asterisk -V </dev/null`. Compare with `ASTERISK_PKG_VERSION` in
   `asterisk/install/pins.env`. If different, edit `pins.env` to the installed version (it is a pin
   list, not a secret).
5. Ask the human to do the one-time FreePBX GUI step (you cannot script it safely): Settings >
   Asterisk SIP Settings: External Address = `PBX_PUBLIC_IP`, Local Networks, TLS certificate,
   enable the TLS and WebSocket (WSS) transports, RTP range equal to `PBX_RTP_START`/`PBX_RTP_END`.
   Do this after step 11 (certificate) if no certificate exists yet.

### A3. Config

6. Create the env file from the example:
   `install -d -m 0700 /etc/pbx && install -m 0600 asterisk/config/example.env /etc/pbx/pbx.env`
7. Edit `/etc/pbx/pbx.env` with the answers from section 1. Replace every dummy value you are
   given a real value for. Keep `PBX_TRUNK_PASSWORD` and `PBX_IPSEC_PSK` only if the human gave them.
   Verify: `stat -c '%a %U' /etc/pbx/pbx.env` prints `600 root`, and
   `grep -nE 'example\.com|203\.0\.113|change-me' /etc/pbx/pbx.env` lists only values you decided to keep.
8. Dry-run the render: `python3 asterisk/config/render.py --env /etc/pbx/pbx.env --dry-run`.
   Verify: the output lists the files that would change and has no `${PBX_...}` error.
9. The firewall is opt-in: `20-postinstall.sh` does NOT apply it unless you pass `--apply-firewall`.
   Do not pass it unless you have console access and the human agreed; do step A5 later with the human watching.
   Fill `PBX_ALLOW_NETS` (IPv4) and, if the host has IPv6, `PBX_ALLOW_NETS6` first.
10. Run the post-install. Add `--apply-firewall` only as decided in step 9:
    `bash asterisk/install/20-postinstall.sh --env /etc/pbx/pbx.env`
    It pins Asterisk packages, installs the Apache hook drop-in, renders the templates into
    `/etc/asterisk`, installs the fail2ban jail, runs `fwconsole reload </dev/null`, and loads the
    Grandstream module if it is built.
    Verify: it prints `postinstall OK`; `apt-mark showhold | grep asterisk` lists packages;
    `asterisk -rx 'core show version' </dev/null` works.

### A4. TLS certificate and WSS

11. Issue the certificate (port 80 must be open briefly; STOP and ask the human to open it):
    `certbot certonly --standalone -d "$PBX_DOMAIN"` (load the env first:
    `eval "$(sed -n 's/^\(PBX_[A-Z0-9_]*\)=\(.*\)$/export \1="\2"/p' /etc/pbx/pbx.env)"`; do not `source` the file).
12. Install the deploy hook: `install -m 0755 asterisk/security/certbot-deploy-hook.sh /etc/letsencrypt/renewal-hooks/deploy/pbx-asterisk.sh`.
    It copies `fullchain.pem`, `privkey.pem` and `chain.pem` to `PBX_TLS_CERT`, `PBX_TLS_KEY`, `PBX_TLS_CA`
    (owner `asterisk`, key `0600`) and reloads PJSIP and the HTTP server (WSS) without a restart. A TLS
    transport with `allow_reload=no` keeps the old certificate until Asterisk restarts: run
    `env PBX_CERT_RESTART=1 /etc/letsencrypt/renewal-hooks/deploy/pbx-asterisk.sh` for the graceful
    `core restart when convenient`, or tell the human to restart in a quiet hour. Run the hook once now:
    `RENEWED_LINEAGE=/etc/letsencrypt/live/$PBX_DOMAIN /etc/letsencrypt/renewal-hooks/deploy/pbx-asterisk.sh`.
    Verify: `sudo -u asterisk head -c1 "$PBX_TLS_KEY" >/dev/null && echo ok` prints `ok`;
    `certbot renew --dry-run </dev/null 2>&1 | tail -3` succeeds.
13. Finish the GUI step of A2.5 if not done. Apply with `asterisk -rx 'core restart when convenient' </dev/null`
    (check active calls first, rule 0.6).
    Verify TLS: `openssl s_client -connect "$PBX_DOMAIN:$PBX_SIP_TLS_PORT" </dev/null 2>&1 | grep -E 'Verify return code'`
    prints `0 (ok)`. Verify WSS: the `curl` command in `asterisk/VERIFY.md` row 12 returns `HTTP/1.1 101`.

### A5. Firewall, fail2ban, SSH

14. Apply the firewall (rule 0.6: console access needed; STOP and ask). If step 10 did not apply it:
    `install -m 0755 asterisk/security/pbx-firewall.sh /usr/local/sbin/pbx-firewall.sh`
    `install -m 0644 asterisk/security/pbx-firewall.service /etc/systemd/system/pbx-firewall.service`
    `systemctl daemon-reload && systemctl enable --now pbx-firewall`
    The script validates every allow-list entry before it changes a rule; a bad entry stops it with the old rules intact.
    Verify: `iptables -S INPUT | head -3` shows `-j PBX-IN`; `ip6tables -S INPUT | head -3` shows `-j PBX-IN` (IPv6); `systemctl is-active pbx-firewall`
    prints `active`. Keep a second SSH session open while you test a new login from an allowed network.
15. The post-install wrote fail2ban `ignoreip` from `PBX_ALLOW_NETS` and `PBX_ALLOW_NETS6` into
    `/etc/fail2ban/jail.d/pbx.local`; the jail reads `/var/log/asterisk/fail2ban`. `systemctl restart fail2ban`
    after any change. Verify: `fail2ban-client status </dev/null` lists `asterisk` and `sshd`.
16. SSH hardening (rule 0.6: STOP and ask; the human's public key must already be in
    `~/.ssh/authorized_keys` of `PBX_ADMIN_USER`):
    `install -m 0644 asterisk/security/ssh-hardening.conf /etc/ssh/sshd_config.d/10-pbx-hardening.conf`
    `sshd -t && systemctl reload ssh`
    Verify: a new SSH session with the key works; `sshd -T | grep -E 'passwordauthentication|permitrootlogin'` shows `no`.

### A6. LDAPS phone book (optional)

17. Run `sh connector/directory/install-slapd.sh` (it is in `connector/`, not `asterisk/`). Set
    `BASE_DN`, `DOMAIN`, `CERT_DIR` for the human's domain first (environment variables, see the
    script header). It stores the reader password in `/root/pbx-ldap-reader.txt`.
    Verify: `stat -c '%a %U' /root/pbx-ldap-reader.txt` prints `600 root`;
    `ss -ltn | grep -E ':(389|636) '` shows only 636 on public addresses;
    anonymous bind is refused (VERIFY row 16 and CHECKLIST item 21).
    Note: the path `/root/pbx-ldap-reader.txt` is the one the connector uses. `asterisk/security/CHECKLIST.md`
    item 20 names `/root/.pbx-ldap-reader`: check the file that really exists.

### A7. Grandstream BLF and presence module (optional)

18. Build the module on a machine with Docker (the PBX needs no compiler). Use the installed
    Asterisk version: `bash asterisk/modules/build.sh --version 22.11.0` (add `--arch linux/arm64`
    for a Raspberry Pi). Output: `asterisk/modules/build-out/res_pjsip_pidf_grandstream_body_supplement.so`.
19. Compare the printed `AST_BUILDOPT_SUM` with `/usr/include/asterisk/buildopts.h` on the PBX
    (package `asterisk22-devel`). If different, Asterisk refuses to load the module: stop and report.
20. Copy the `.so` to the PBX and run `bash asterisk/modules/install.sh --so <path to .so>`.
    Verify: `asterisk -rx 'module show like grandstream' </dev/null` shows `Running`.
    Rebuild the module after every Asterisk upgrade.

### A8. Phone provisioning (optional)

21. Make `phones.csv` (`MAC,Extension,Site,Name`) and the credentials CSV from the human's data
    (formats: `asterisk/provisioning/phones.example.csv`, `credentials.example.csv`). Real files go
    outside the repository or are covered by `.gitignore`; never commit them.
22. Generate the config files with the command in `asterisk/provisioning/README.md` section 2.
    Output folder is `0700`, files `0600`.
23. Test with ONE spare phone first. Load the file by hand (phone web page > Maintenance > Upgrade and
    Provisioning). Verify: `asterisk -rx 'pjsip show contacts' </dev/null` shows the contact `Avail`,
    a call works both ways, a name search in the phone book works.
24. For a provisioning server run `bash asterisk/provisioning/prov-host.sh` once (HTTPS on 8443),
    then `asterisk/provisioning/gs_publish.py` as described in the README. Ask the human before opening
    8443 to anything outside the LAN.
25. After a PBX restart, force BLF re-subscribe without a phone reboot:
    `asterisk -rx 'pjsip send notify gs-resync endpoint <ext>' </dev/null`. This needs
    `outbound_auth=<ext>-auth` on the endpoint (see the README).

### A9. Paging (optional)

26. Follow `asterisk/paging/README.md` (Raspberry Pi, baresip, `pipewire-alsa` required). Set
    `PBX_PAGE_ALLOWED`, `PBX_PAGE_EXT`, `PBX_PA_EXT` in `/etc/pbx/pbx.env`, re-run the render (step 8
    then `dialplan reload`). The Odoo side needs Track B. Verify: VERIFY row 17.

### A10. Verify Track A

27. Run every row of `asterisk/VERIFY.md` and record PASS or FAIL. Rows that need a phone, an
    outside host or a reboot: ask the human to do them, or mark "NOT RUN" with the reason.
    Do not reboot without asking (rule 0.6).
28. Go to section 4.

---

## 3. Track B: Odoo telephony

Target: Odoo 18 Community. The addon depends on `mail`, `sales_team`, `hr`, `crm`, `web`. It excludes
the Enterprise `voip` module and `voip_oca`: they must NOT be installed together with it.
Full detail: `docs/odoo/INSTALL.md`, `docs/connector/HTTP-API.md`, `docs/INTEGRATION.md`.

Status: the addon and the connector have automated tests (see `README.md` for the counts). The
live wiring between a real PBX and a real Odoo is production-derived: verify it step by step.

### B1. Odoo addon

1. STOP and ask (rule 0.6, production database). Confirm the human has a backup of the Odoo
   database. If production, prefer a copy first.
2. Copy `odoo/pbx_telephony` into an addons path of the Odoo server. Check the path in the Odoo
   config (`addons_path`). Verify: `ls <addons_path>/pbx_telephony/__manifest__.py`.
3. Confirm `voip` and `voip_oca` are not installed: in Odoo Apps search "VoIP". If installed, stop and ask.
4. Install: Apps > Update Apps List > install "PBX Telephony", or on the server
   `odoo -d <db> -i pbx_telephony --stop-after-init` (the service must be stopped or restarted after).
   Verify: Odoo menu "Telephony" appears; Settings > Telephony opens.
5. Read the routing token: Settings > Telephony (system parameter `pbx_telephony.route_token`).
   Keep it for step B2.7. Do not paste it into chat or files in the repository.
6. If Odoo runs behind a reverse proxy, the PBX allow-list check sees the proxy address unless
   Odoo `proxy_mode = True` is set. Ask the human to confirm. Verify later in B3.

### B2. Connector on the PBX host

The connector is Python 3 standard library only. It needs `python3`, `systemd`, the `mysql` client.
Optional: `php` (extension push), `flite` and `sox` (click-to-call announcements).

7. Install: `sh connector/install.sh` (service user `pbx-connector`). Use `sh connector/install.sh --root`
   only if the human wants extension push (`[pbxadmin]`) or LDAP sync (`[ldap]`); root mode is a larger
   risk: tell the human. Verify: `systemctl cat pbx-connector | head -3`; `ls -l /etc/pbx-connector.ini`
   shows mode `600`.
8. Create the connector users (read-only CDR user and AMI user) with one script:
   `sudo asterisk/install/30-integration-users.sh --env /etc/pbx/pbx.env`. It is idempotent. It writes the
   AMI user to `/etc/asterisk/manager_custom.conf` (`0600 asterisk:asterisk`, `permit 127.0.0.1` only,
   `read = system,reporting,call,user`, `write = system,message,originate`), creates MariaDB user `pbxcdr`@localhost
   with `SELECT` on `asteriskcdrdb.cdr` only, and stores both generated secrets in
   `/etc/pbx/integration-secrets.env` (`0600 root`). It prints file names, never the secrets.
   Verify: `ss -ltnp | grep 5038` shows `127.0.0.1` only; `asterisk -rx 'manager show user pbxconnector' </dev/null`
   lists the user; with the password from the secrets file `mysql -u pbxcdr -p asteriskcdrdb -e 'select count(*) from cdr'`
   works and an `insert` fails.
9. Read the two secrets from `/etc/pbx/integration-secrets.env` (as root, never print them in the chat).
   Put `PBX_AMI_SECRET` into `[ami] secret` and `PBX_CDR_DB_PASSWORD` into `[cdr] db_password` in step 10.
10. Edit `/etc/pbx-connector.ini` (every `CHANGE_ME`). Keys to set (names as in `connector/connector.ini.example`;
    if the example file differs from this list, the example file is the truth):
    - `[odoo] base_url`, `[odoo] token` = the Odoo routing token from B1.5;
    - `[cdr] db_user` (`PBX_CDR_DB_USER`), `db_password` (`PBX_CDR_DB_PASSWORD`), `timezone`, `trunk_channel_regex` (names of the human's trunks);
    - `[recordings] bind` = a private PBX address that Odoo can reach (LAN or VPN), never a public one;
      `[recordings] port`; the admin secret (generated); the separate recording-signing secret
      (generated, different from the admin secret); the allowed Odoo addresses or CIDRs
      (an empty list allows nobody);
    - `[ami] secret` = `PBX_AMI_SECRET` of step 9;
    - `[routing]` extension regexes and `default_queue` from the discovery answers;
    - leave `[pbxadmin]`, `[ldap]`, `[messaging]`, `[board]`, `[botcall]` disabled unless the human asked.
    Verify: `stat -c '%a %U:%G' /etc/pbx-connector.ini` is `600`; no `CHANGE_ME` remains:
    `grep -n CHANGE_ME /etc/pbx-connector.ini` prints nothing for the enabled sections.
11. Copy only `[odoo]`, `[routing]`, `[notify]`, `[dialcodes]`, `[board]` into `/etc/pbx-connector-agi.ini`
    (`install.sh` created it from the example; edit `token` and `default_queue`). Mode `0640`, group `asterisk`.
    The AGI scripts run as `asterisk` and must not see the other secrets.
12. Start: `systemctl enable --now pbx-connector`. Then run the check:
    `/usr/local/lib/pbx-connector/bin/pbx-connector check`
    Verify: prints `Odoo OK: route reason=...`. If it prints `NOT OK`, see section 6.
13. Optional timers: `systemctl enable --now pbx-watch.timer pbx-fwd-sync.timer pbx-gateway-watch.timer pbx-pickup-sync.timer`.
    Enable only the ones the human needs. `pbx-watch` needs a `[notify]` webhook.

### B3. Wire Odoo to the connector

14. In Odoo Settings > Telephony (system administrator):
    - PBX Connector URL: `https://<proxy host>` (TLS reverse proxy, see `docs/connector/HTTP-API.md` "TLS") or
      `http://<connector bind address>:<port>` (the address of B2.10). The API carries SIP secrets:
      if Odoo is not on the PBX host, require a TLS reverse proxy OR a WireGuard/VPN tunnel. Plain
      `http://` over a LAN is allowed only on an isolated, trusted segment. STOP and ask the human if
      neither is possible;
    - the recording-signing secret (same value as in the connector ini, key named in the example file);
    - PBX IP allow-list: the PBX address as Odoo sees it (comma separated; empty means token only: do not leave it empty in production);
    - business hours calendar and default queue if the human asked.
15. Verify Odoo to connector: from the Odoo host, `curl -s -m5 -o /dev/null -w '%{http_code}\n' -H 'X-PBX-Connector-Token: <admin secret>' http://<connector bind>:<port>/pbx/status`
    prints `200`. Without the header it must not print `200`. From a host that is not in the allow-list it must fail.
16. Verify connector to Odoo: step B2.12 and one CDR post:
    `/usr/local/lib/pbx-connector/bin/pbx-connector poll-once` prints a `finished_calls=... sent=...` line with `dead=0`.

### B4. WebRTC softphone

The softphone is SIP.js in the browser. It registers to Asterisk over WSS with the user's extension.

17. In Odoo, with developer mode: Settings > Technical > Discuss > PBX Servers (model `voip.pbx`).
    Create one record: Name; Domain = `PBX_DOMAIN`; WebSocket link = `wss://<PBX_DOMAIN>:<PBX_WSS_PORT>/ws`;
    Environment = `Production` (`Test` never contacts the PBX).
18. For each user: Settings > Users & Companies > Users > VOIP tab: PBX Server = the record of step 17;
    VoIP username = the browser extension (for example `99101`); password = the SIP password of that
    FreePBX extension. Browser extensions must exist in FreePBX with WebRTC enabled
    (`webrtc=yes`; see `[pbxadmin] browser_settings` in the connector example). Do not paste SIP passwords in chat.
19. Verify: the user opens Odoo, the softphone icon turns green, and
    `asterisk -rx 'pjsip show contacts' </dev/null` lists the browser extension `Avail`. A test call to a
    desk phone has audio both ways. If registration fails: section 6 (WSS, certificate, domain).

### B5. Call routing (inbound)

20. In Odoo: Telephony > Phone Users (one record per person with desk, browser and mobile numbers),
    Telephony > DIDs (inbound numbers and owners), Telephony > Trunks.
21. The shipped `[from-trunk]` (in `asterisk/config/templates/extensions_custom.conf.tmpl`) already calls the
    Odoo routing AGI. Order: (1) `pbx-route.agi` asks Odoo (sticky agent, DID owner, team queue); (2) if the AGI is
    missing or Odoo or the connector failed, the AstDB table `PBX/did/<DID>`; (3) the Odoo default queue, then
    `PBX_DEFAULT_DEST`, then voicemail. So a dead Odoo never drops a call. Set `PBX_AGI_DIR` (default
    `/usr/local/lib/pbx-connector/bin`), `PBX_DEFAULT_DEST` and `PBX_FALLBACK_VM` in `/etc/pbx/pbx.env`, render
    (`asterisk/config/render.py --env /etc/pbx/pbx.env`), then `asterisk -rx 'dialplan reload' </dev/null`.
    Point the carrier's inbound route (FreePBX GUI: Connectivity > Inbound Routes, or the trunk context)
    at `from-trunk`. STOP and ask the human before you change the live inbound route; test on a spare DID
    first. Set `[routing] default_queue` in the connector ini to a queue or ring group whose no-answer goes to voicemail.
    Verify: `asterisk -rx 'dialplan show from-trunk' </dev/null` lists `pbx-route.agi`; call the test DID;
    `grep pbx-route /var/log/asterisk/full` shows the AGI ran and the `PBX route:` NoOp line shows
    `why=` (not empty); the owner's phone rings.
22. Verify the call log: after a test call, wait for `settle_seconds` (default 120 s), then in Odoo
    Telephony > Calls shows the call with direction, duration and (if recorded) the recording.
    Play the recording from Odoo: it streams through the signed URL.

### B6. Click-to-call

23. The connector starts click-to-call with an AMI `Originate` into context `c2c`. `[c2c]` is shipped in
    `asterisk/config/templates/extensions_pbx_custom.conf.tmpl` (rendered to `/etc/asterisk/extensions_pbx_custom.conf`,
    included by `extensions_custom.conf`). Set `PBX_C2C_DIAL_TIMEOUT` equal to `[c2c] customer_timeout` in the
    connector ini, render, and `asterisk -rx 'dialplan reload' </dev/null`. Show the human `dialplan show c2c`
    output. The connector needs `flite` and `sox` for the spoken announcement (`[c2c] tts_*`); without them calls
    work with no announcement.
24. Verify: in Odoo click a phone number on a Contact or Lead; the user's phone rings first, then the
    customer is dialled. Logs: `journalctl -u pbx-connector -n 50 </dev/null`.

    Other shipped contexts (all in `extensions_pbx_custom.conf`; each works only when its connector section is on):
    `ring-person` (per-person forwarding, `pbx-fwd-sync`), `away` (ring modes, needs `PBX_AWAY_PATTERN*`,
    `PBX_MOBILE_PREFIX`, `PBX_MOBILE_CID`, `PBX_TRUNK_NAME`), `messages` (SIP MESSAGE bridge, `[messaging]`),
    `pickup` (call pickup; groups come from `pbx-pickup-sync`), `botcall-voice` (off until
    `asterisk -rx 'database put PBX botcall_audio <host:port>'`). `ring-device`, `call-spy`, `call-record`,
    `vm-fallback` and `outcid` are in `extensions_custom.conf`. Do not enable a connector section for a feature
    you did not render and verify.

### B7. Extension push from Odoo (optional)

25. Only if the human asked. It needs `install.sh --root`. Run `/usr/local/lib/pbx-connector/bin/pbx-connector pbx-extensions`
    as root: it must list the existing FreePBX extensions. Only then set `[pbxadmin] enabled = true`
    in `/etc/pbx-connector.ini` and `systemctl restart pbx-connector`.
26. In Odoo create one test extension (Telephony > Phone Users or Extensions) and push. Verify with
    `fwconsole` equivalent: `asterisk -rx 'pjsip show endpoint <ext>' </dev/null`. Delete the test
    extension afterwards (ask the human first: this changes the live PBX).

### B8. Optional modules

27. LDAP phone book sync: see A6 and connector `[ldap]`. PA player: `asterisk/paging/README.md`
    plus Odoo Telephony > PA / Announcements. Call API for client apps: `docs/odoo/CALL-API.md`.
    Call analysis: `docs/odoo/CALL-ANALYSIS-API.md`.

### B9. Odoo tests (optional, on a test database only)

28. Run the module tests in a throw-away container as in `docs/odoo/INSTALL.md` (section Tests).
    Never run tests on the production database.

---

## 4. Mandatory security pass

Do this after every install, even if the human did not ask. Do not skip an item. Do not change a
setting just to make a check pass without telling the human.

1. Load the env: `eval "$(sed -n 's/^\(PBX_[A-Z0-9_]*\)=\(.*\)$/export \1="\2"/p' /etc/pbx/pbx.env)"` (the file is not shell syntax: values hold spaces).
2. Run `asterisk/security/CHECKLIST.md` items 1 to 31, in order, on the PBX as root. Run the
   "from the internet" items (5, 6, 15, 26) from a host outside the LAN; ask the human for one, or mark them
   "NOT RUN". Skip items that need a feature the human did not install (27: IPsec; 19 to 21: LDAP) and
   mark them "N/A" with the reason.
3. Run the connector and Odoo checks below.

| # | Item | Verify | Expect |
|---|---|---|---|
| C1 | Connector ini modes | `stat -c '%a %U:%G' /etc/pbx-connector.ini /etc/pbx-connector-agi.ini` | `600` for the full file; `640 root:asterisk` for the AGI file |
| C2 | AGI ini holds no admin secrets | `grep -nE '^\[(recordings\|ami\|cdr)\]' /etc/pbx-connector-agi.ini` | no match |
| C3 | Connector bind is private | `ss -ltnp \| grep -E ':(8765\|8780) '` | bound to a private/VPN address or `127.0.0.1`, never `0.0.0.0` on a public interface |
| C3a | Connector traffic is encrypted | where Odoo is not on the PBX host: the Odoo connector URL is `https://` or points at a VPN/WireGuard address (`wg show` lists the peer) | TLS proxy or VPN in use; plain `http://` only on an isolated trusted segment, with the human's written OK |
| C4 | Connector port not on the internet | from outside: `nc -zv -w3 $PBX_PUBLIC_IP 8765` | fails |
| C5 | Connector rejects no token | `curl -s -o /dev/null -w '%{http_code}' http://<bind>:<port>/pbx/status` | not `200` (401 or 403) |
| C6 | Connector rejects bad IP | request from a host not in the allow-list | refused |
| C7 | Empty allow-list means nobody | read `[recordings]` allowed list in the ini | not empty |
| C8 | Secrets distinct | compare (do not print) the admin secret, recording-signing secret, Odoo route token, AMI secret | all different |
| C9 | Secrets strong | length of each secret | at least 32 characters |
| C10 | Odoo uses HTTPS | `curl -sI https://<odoo>/web/login \| head -1` | `200`; `http://` redirects to HTTPS |
| C11 | Odoo routing endpoint needs the token | `curl -s -o /dev/null -w '%{http_code}' https://<odoo>/pbx_telephony/route` (no header) | not `200` |
| C12 | Token not in URLs | grep the Odoo or proxy access log for `token=` | no hits from the PBX (the connector sends it in the header `X-PBX-Token`) |
| C13 | Odoo allow-list set | Odoo Settings > Telephony > PBX IP allow-list | not empty (CIDR or addresses of the PBX) |
| C14 | Mobile forwarding is limited | Odoo system parameter `pbx_telephony.forward_number_regex` | set to an allow-list of countries/prefixes the business calls (for example `^\+91[6-9]\d{9}$`). Users can set their own forwarding number (`pbx_forward_mobile`, self-writeable on purpose); an empty regex lets a user make the PBX dial any number: toll fraud |
| C14 | Recording ACL | open `/pbx_telephony/recording/<id>` without a session, then as a user without access | redirect to login / access denied |
| C15 | Failed-token limit | send 20 requests with a wrong token; then send a right one | wrong ones answer 401/403; (if the release has a rate limit, later wrong ones answer 429) |
| C16 | No secret in git | `bash scripts/check-secrets.sh` in the repository copy | exit 0, or only values you can justify |
| C17 | Default queue has voicemail fallback | read `[routing] default_queue` target in FreePBX | no-answer goes to `vm-fallback,s,1` |
| C18 | Services run least privilege | `systemctl show pbx-connector -p User` | `pbx-connector` (root only if `--root` was chosen on purpose) |
| C19 | Only needed features on | read ini | `[pbxadmin]`, `[ldap]`, `[messaging]`, `[board]`, `[botcall]` disabled unless asked |

4. Print a table `item / PASS|FAIL|N/A|NOT RUN / evidence`. Blockers (report first): checklist items
   1, 3, 5, 6, 9, 14, 26 and C3, C4, C5.
5. Do not fix a FAIL silently. Tell the human, propose the fix, ask, then re-run the item.

---

## 5. Final report template (give this to the human)

```
INTEGRATION REPORT  (date: DD MMM YYYY)

1. Scope done:   Track A / Track B / both. Parts installed: <list>. Parts skipped and why: <list>.
2. Hosts:        PBX <hostname>, Asterisk <version>, FreePBX <version>; Odoo <URL>, module <version>.
3. Files changed on the PBX:   <list of paths, with mode and owner for each secret file>
   Files changed on Odoo:      <addon path, settings changed>
   Repository changes:         none (or list). Secrets committed: none.
4. Secrets created (names and storage paths only, NO values):
   <e.g. connector admin secret -> /etc/pbx-connector.ini [recordings]; rotate when staff leave>
5. Ports exposed to the internet: <list>. Expected: 5061, 8089, the RTP range only.
6. Verify results:
   Track A  VERIFY.md rows:        <n> PASS, <n> FAIL, <n> NOT RUN  (table attached)
   Track B  checks B2.12, B3.15, B3.16, B4.19, B5.21, B5.22, B6.24:  PASS/FAIL each
7. Security pass (section 4): table of items with PASS/FAIL/N-A/NOT RUN and evidence. Blockers: <none | list>.
8. Open items and gaps:       <e.g. c2c not tested end to end; inbound AGI not wired to the live route; ...>
9. Not tested here (needs the human): <phones, outside-network checks, reboot test, ...>
10. Rollback:   <how to undo each major step: firewall service disable, restore of /etc/asterisk backup,
    uninstalling the Odoo module is not a clean undo: restore the database backup>
11. Next steps for the human: <rotate secrets, set up off-site backups, test failover, ...>
```

---

## 6. Troubleshooting (lessons from production)

| Symptom | Cause | Fix |
|---|---|---|
| Asterisk will not start or loses `PBX/*` data after a power loss | AstDB (`/var/lib/asterisk/astdb.sqlite3`) corrupted | Stop Asterisk. `sqlite3 /var/lib/asterisk/astdb.sqlite3 'pragma integrity_check'`. If not `ok`, restore the last backup copy. Delete `-journal`, `-wal`, `-shm` files before you put a copy in place. Re-run `pbx-fwd-sync` to refill DID tables. |
| A script hangs on `fwconsole` or `asterisk -rx` | they read stdin | always add `</dev/null` |
| FreePBX web UI shows sysadmin errors; Apache hook not run | `fwconsole chown` strips the `+x` bit of the sysadmin hook | `20-postinstall.sh` installs a systemd drop-in (`asterisk/install/apache2-pbx-hook.conf`) that runs the hook with bash. Re-run `20-postinstall.sh`. |
| Phones lose registration after a VM resume; registrations expire | VMware Tools copies the host clock back in time | `00-base.sh --vmware` disables time sync; chrony `makestep 1 -1`. Check `chronyc tracking </dev/null`. |
| BLF keys stay grey or frozen after a PBX restart | phones keep old subscriptions until they expire | `asterisk -rx 'pjsip send notify gs-resync endpoint <ext>' </dev/null` per phone; the endpoint needs `outbound_auth=<ext>-auth` |
| Grandstream Presence Watcher keys are grey | Asterisk presence body says "Ready" | build and install the module (A7); check `module show like grandstream` |
| `module load` refuses the Grandstream module | build options differ from the running Asterisk | rebuild with the same version; compare `AST_BUILDOPT_SUM` |
| Transport or certificate change has no effect | transports have `allow_reload=no`; certificate read at start | `asterisk -rx 'core restart when convenient' </dev/null` (check active calls first) |
| Phones re-register too often or too rarely | registration expiry | set a sensible expiry on the endpoint/AOR (FreePBX: Advanced Settings; or the templates in `asterisk/config/templates/pjsip.aor_custom_post.conf.tmpl`) and keep NAT keep-alive on; browser extensions use `qualifyfreq=0` (the WebSocket closing removes the contact); check `pjsip show aors` |
| Cron script cannot find `asterisk` or `fwconsole` | cron has a short PATH | put `/usr/sbin:/usr/bin:/sbin:/bin` in the script |
| `pbx-connector check` prints `NOT OK` | wrong `[odoo] token`, Odoo unreachable, TLS verify fails, or PBX IP not in Odoo allow-list | test `curl -sI <base_url>/web/login`; compare token (do not print); check Odoo `proxy_mode`; check the Odoo allow-list |
| CDR posts stay `pending` | Odoo down, or token wrong | `journalctl -u pbx-connector -n 100 </dev/null`; the spool keeps events and retries |
| Recording does not play in Odoo | connector URL wrong or Odoo not in the connector allow-list; signing secret differs | compare the signing secret in both places; test `/pbx/status` from the Odoo host (B3.15) |
| Softphone shows "SIP is not defined" | `static/lib/sip.js` missing after a deploy | restore `odoo/pbx_telephony/static/lib/sip.js` |
| Softphone cannot register | WSS URL wrong, certificate not valid for the domain, firewall blocks 8089, browser extension lacks `webrtc=yes` | run VERIFY row 12; open the WSS URL's host in the browser to see the certificate; `asterisk -rx 'pjsip show endpoint <ext>' </dev/null` |
| No audio one way | wrong `external_*_address`, RTP range not open, NAT | check `PBX_PUBLIC_IP`, `PBX_LOCAL_NETS`, RTP range in firewall and FreePBX |
| Odoo upgrade fails on `voip` conflict | Enterprise `voip` or `voip_oca` installed | uninstall them first; they cannot be co-installed |
| Inbound calls go to voicemail | Odoo unreachable or route returns the fallback; AGI not wired | `pbx-connector check`; read `/var/log/asterisk/full` for `pbx-route.agi` |
| Odoo: wrong country on 10-digit numbers | default country code is India-first in v0.1.0 unless the release you installed has the setting | set the default country code in Odoo Settings > Telephony if present; else report to the human (see `docs/odoo/INSTALL.md` known limits) |

Stuck? Stop, give the human the exact failing command, its output (secrets removed), and your
hypothesis. Do not guess in production.
