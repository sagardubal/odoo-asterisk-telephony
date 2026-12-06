# Grandstream provisioning

Each phone gets one file `cfg<mac>.xml` with its extension, name and SIP password plus shared
settings (server, transport, LDAP phone book). Setting up a phone is then "load the file".
Python 3 standard library only. Licence: AGPL-3.0-or-later (repository LICENSE).

## 1. Optional: template from a working phone
On the phone's web page: **Maintenance > Upgrade and Provisioning > Download Device Configuration**.
Keep the export private. The generator never copies passwords from it. Add `--template-all` only for
phones on the same network as the template phone (it also copies network and Wi-Fi settings).

## 2. Generate
```
python3 gs_provision.py --phones phones.example.csv --credentials credentials.example.csv \
  --secrets gs-secrets.ini --out gs-out \
  --office-server 10.0.0.5:5060 --remote-server pbx.example.com:5061 \
  --ldap-base-dn dc=example,dc=com --ldap-bind-dn cn=directory-reader,ou=system,dc=example,dc=com
```
- `phones.csv`: `MAC,Extension,Site,Name`. Site is `office` (UDP, LAN) or `remote` (TLS, public name).
- credentials CSV: columns `Extension`, `SIP password` (optional `Name`). Export it from your own tooling.
- `gs-secrets.ini` (optional, never commit): `[ldap] password = ...` and `[phone] admin_password = ...`.
- The output folder is 0700 and the files 0600.

## 3. Load a file
**A. By hand:** phone web page > Maintenance > Upgrade and Provisioning > Upload Device Configuration.
**B. Provisioning server:** run `sudo provisioning/prov-host.sh` once on the PBX (HTTPS on 8443, one login
per phone). Then for every change: `gs_publish.py --phones phones.csv --credentials creds.csv --secrets gs-secrets.ini --accounts accounts.csv --bundle publish.sh`
and run `publish.sh` as root on the PBX (needs `htpasswd` from `apache2-utils` where you run gs_publish).
Upload each phone's `cfg<mac>.xml` once by hand: it points the phone at the server with its own login;
after that it checks twice a day and at every reboot.

Test first with one spare phone: it registers, a call works both ways, a name search in the phone book works.

Tests: `python3 -m unittest test_gs_provision` in this folder.

## Presence and BLF after a failover or restart
Phones keep old BLF subscriptions until they expire. Force a re-subscribe without a reboot:
`asterisk -rx "pjsip send notify gs-resync endpoint <ext>"` (template in `config/templates/sip_notify_custom.conf.tmpl`).
Grandstream challenges the NOTIFY with 401, so give each desk endpoint `outbound_auth=<ext>-auth` in
`pjsip.endpoint_custom_post.conf`.
