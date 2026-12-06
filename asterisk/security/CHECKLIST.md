# Security checklist (for an AI agent or an operator)

Run every item in order on the PBX as root. For each item run the VERIFY command, compare with
EXPECT, and record PASS or FAIL. Do not skip an item. Do not change a setting to make a check
pass without telling the operator. Replace `$PBX_DOMAIN` etc. from `/etc/pbx/pbx.env`
(`eval "$(sed -n 's/^\(PBX_[A-Z0-9_]*\)=\(.*\)$/export \1="\2"/p' /etc/pbx/pbx.env)"`; do not `source` the file: values hold spaces). Run the "from the internet" checks from a host outside the LAN.

| # | Item | VERIFY | EXPECT |
|---|---|---|---|
| 1 | Secrets file mode | `stat -c '%a %U' /etc/pbx/pbx.env /etc/asterisk/pjsip.auth_custom_post.conf`; only if IPsec is used: also `/etc/swanctl/conf.d/*.conf` | `600 root` for every file (skip the swanctl files when IPsec is not used) |
| 2 | No secrets in git | `git -C <repo> grep -nE 'password\s*=\s*[^c]' -- . ':!*.example*'` | no real password; only `change-me-example-only` |
| 3 | Firewall chains exist | `iptables -S INPUT \| head -5` | first rule `-j PBX-IN`; also `PBX-SIP`, `PBX-LDAP` hooked |
| 4 | Firewall at boot | `systemctl is-enabled pbx-firewall; systemctl is-active pbx-firewall` | `enabled`, `active` |
| 5 | 5060 never on the internet | from outside: `nmap -Pn -sU -sT -p 5060 $PBX_PUBLIC_IP` | `filtered` or `closed` |
| 6 | Internet exposes only TLS SIP, WSS, RTP | from outside: `nmap -Pn -p 22,80,443,636,5060,5061,8089,3306,5038 $PBX_PUBLIC_IP` | only `5061` and `8089` open (80 only while a certificate is being issued) |
| 7 | TLS SIP rate limit | `iptables -S PBX-SIP \| grep hashlimit` | rule with `--hashlimit-upto 20/minute` |
| 8 | WSS rate limit | `iptables -S PBX-IN \| grep hashlimit` | rule with `--hashlimit-upto 30/minute` |
| 9 | AMI not exposed | `ss -ltnp \| grep 5038` | bound to `127.0.0.1` only |
| 10 | MariaDB local only | `ss -ltnp \| grep 3306` | bound to `127.0.0.1` only |
| 11 | TLS certificate valid | `openssl s_client -connect $PBX_DOMAIN:5061 </dev/null 2>/dev/null \| openssl x509 -noout -enddate -subject` | subject matches `$PBX_DOMAIN`; expiry more than 14 days away |
| 12 | Certificate renewal | `certbot renew --dry-run </dev/null 2>&1 \| tail -3` and `systemctl list-timers \| grep certbot` | dry run succeeds; timer present |
| 13 | Asterisk can read the key | `sudo -u asterisk head -c1 $PBX_TLS_KEY >/dev/null && echo ok` | `ok` |
| 14 | SSH key-only | `sshd -T \| grep -E 'passwordauthentication\|permitrootlogin\|kbdinteractiveauthentication'` | `no`, `no`, `no` |
| 15 | SSH only from allowed nets | `iptables -S PBX-IN`; from outside: `nc -zv -w3 $PBX_PUBLIC_IP 22` | connection fails from outside |
| 16 | fail2ban running | `fail2ban-client status` | jails `asterisk` and `sshd` listed |
| 17 | fail2ban ignores LAN and gateways | `fail2ban-client get asterisk ignoreip` | contains `$PBX_LAN_NET` and gateway IPs |
| 18 | Asterisk security log on | `grep -c . /var/log/asterisk/fail2ban \|\| true`; `asterisk -rx 'logger show channels' </dev/null \| grep security` | channel `security` enabled (file `fail2ban`: `fail2ban => notice,security`; the jail and the connector read this file) |
| 19 | LDAPS only | `ss -ltn \| grep -E ':(389\|636) '` | only `636` (and `389` bound to 127.0.0.1 if at all) |
| 20 | LDAP reader password file | `stat -c '%a %U' /root/pbx-ldap-reader.txt` | `600 root` |
| 21 | Anonymous LDAP bind refused | `ldapsearch -x -H ldaps://$PBX_DOMAIN -b $PBX_LDAP_BASE_DN -s base 2>&1 \| tail -2` | `Insufficient access` or bind error |
| 22 | SIP endpoints require auth | `asterisk -rx 'pjsip show endpoints' </dev/null \| head`; `asterisk -rx 'pjsip show auths' </dev/null \| grep -c 'Auth:'` | every user endpoint has an auth object |
| 23 | Anonymous SIP off | `grep -n 'allowguest\|allow_guest' /etc/asterisk/*.conf` | `no` or absent |
| 24 | Strong SIP passwords | `mysql -N asterisk -e "select id from sip where keyword='secret' and length(data)<16"` | no rows (or only gateway test ports you accept) |
| 25 | Optimistic SRTP for phones | `asterisk -rx 'pjsip show endpoint <ext>' </dev/null \| grep media_encryption` | `sdes` (or `dtls` for WebRTC) |
| 26 | Admin web UI not public | from outside: `curl -sk -m5 -o /dev/null -w '%{http_code}' https://$PBX_PUBLIC_IP/admin/` | no response (000) |
| 27 | IPsec to carrier (if used) | `swanctl --list-sas \| grep -E 'ESTABLISHED\|INSTALLED'` | both present |
| 28 | Time sync | `chronyc tracking \| grep -E 'Leap status\|System time'`; `grep makestep /etc/chrony/chrony.conf` | `Normal`; `makestep 1 -1` present |
| 29 | Backups protected | `stat -c '%a %U' /var/backups/pbx/* \| sort -u` | no world-readable file (modes 600/640) |
| 30 | Packages pinned | `apt-mark showhold \| grep -E 'asterisk\|freepbx'` | Asterisk packages on hold (install/apt-pins) |
| 31 | IPv6 filtered like IPv4 | `ip6tables -S INPUT \| head -3`; `ip6tables -S PBX-IN \| tail -2`; `ss -ltn6` | first rule `-j PBX-IN`, last rule of `PBX-IN` is `-j DROP`; `ss -ltn6` lists no listener on `::` for 22, 5038, 3306, 8765 (or IPv6 is off) |

After the last item print a table `item / PASS|FAIL / evidence` and stop. Any FAIL on items 1, 3, 5, 6,
9, 14, 26 or 31 is a blocker: report it first.

## Hardening steps behind the items

1. Firewall: `install -m 0755 security/pbx-firewall.sh /usr/local/sbin/`; `install -m 0644 security/pbx-firewall.service /etc/systemd/system/`; `systemctl enable --now pbx-firewall`.
2. fail2ban: `install -m 0644 security/jail.pbx.local /etc/fail2ban/jail.d/pbx.local` (set `ignoreip`); `systemctl restart fail2ban`.
3. SSH: install your public key for the admin user, then `install -m 0644 security/ssh-hardening.conf /etc/ssh/sshd_config.d/10-pbx-hardening.conf`; `sshd -t && systemctl reload ssh`. Keep a second session open until you log in again.
4. TLS: `certbot certonly --standalone -d $PBX_DOMAIN` (port 80 open briefly), then `install -m 0755 security/certbot-deploy-hook.sh /etc/letsencrypt/renewal-hooks/deploy/pbx-asterisk.sh`. The hook copies the certificate to `/etc/asterisk/keys/` (owner `asterisk`, key 0600) and reloads PJSIP and HTTP (WSS). A TLS transport with `allow_reload=no` keeps the old certificate until Asterisk restarts: set `PBX_CERT_RESTART=1` for the graceful `core restart when convenient`.
5. LDAPS: serve OpenLDAP on 636 only, same certificate; the phone book bind user is read-only; firewall chain `PBX-LDAP` limits sources.
6. Secrets: `/etc/pbx/pbx.env`, rendered `pjsip.auth_custom_post.conf`, `pjsip.registration_custom_post.conf` and swanctl files are 0600 root (asterisk-readable files: group `asterisk`, 0640).
