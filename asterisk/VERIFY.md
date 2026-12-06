# Verify procedure

Run after install and after every change. `$X` values come from `/etc/pbx/pbx.env`
(`eval "$(sed -n 's/^\(PBX_[A-Z0-9_]*\)=\(.*\)$/export \1="\2"/p' /etc/pbx/pbx.env)"`; do not `source` the file: values hold spaces). In scripts always redirect stdin: `asterisk -rx ... </dev/null`.
Record PASS/FAIL per step.

| # | Test | How | PASS when |
|---|---|---|---|
| 1 | Services up | `systemctl is-active asterisk mariadb apache2 fail2ban pbx-firewall` | all `active` |
| 2 | Config rendered | `config/render.py --env /etc/pbx/pbx.env --dry-run` | `0 file(s) to change` |
| 3 | Register a phone | Set a Grandstream (or softphone) to server `$PBX_LAN_IP`, extension and password from FreePBX. `asterisk -rx 'pjsip show contacts'` | contact `Avail` |
| 4 | Internal call | Call extension B from A. `asterisk -rx 'core show channels concise'` during the call | two channels `Up`; audio both ways |
| 5 | Outbound call | Dial an outside number from a registered phone (outbound route and trunk set in FreePBX). `asterisk -rx 'pjsip show registrations'` first | trunk `Registered`; call answered; CDR row has `disposition=ANSWERED` |
| 6 | Inbound DID | `asterisk -rx 'database put PBX/did <DID> <ext>'`; call the DID from outside | target phone rings; `CDR(did)` set |
| 7 | BLF | Configure a BLF key for another extension on a desk phone; call that extension | key lamp changes: ringing then busy, then idle |
| 8 | Presence (Grandstream) | Set a key to Presence Watcher; `asterisk -rx 'module show like grandstream'`; place a call | module `Running`; key shows "On the phone" and not grey. Needs the module built (`modules/build.sh`) |
| 9 | BLF resync | `asterisk -rx 'pjsip send notify gs-resync endpoint <ext>'` | phone re-subscribes; `pjsip show subscriptions inbound` shows it; no call dropped |
| 10 | TLS from the internet | From outside: `openssl s_client -connect $PBX_DOMAIN:$PBX_SIP_TLS_PORT </dev/null 2>&1 \| grep -E 'Verify return code\|subject'` | `Verify return code: 0 (ok)`; register a remote phone over TLS |
| 11 | 5060 closed | From outside: `nmap -Pn -sU -p 5060 $PBX_PUBLIC_IP` | not open |
| 12 | WSS | From outside: `curl -sk -i -m5 -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGVzdA==' -H 'Sec-WebSocket-Protocol: sip' https://$PBX_DOMAIN:$PBX_WSS_PORT/ws \| head -1` | `HTTP/1.1 101` |
| 13 | WebRTC call | Register a browser softphone (WSS) and call a desk phone | audio both ways; no ICE errors in `asterisk -rx 'core show channels'` log |
| 14 | CDR row | `mysql -N asteriskcdrdb -e "select calldate,src,dst,disposition,billsec from cdr order by calldate desc limit 3"` | rows for the test calls |
| 15 | Recording | `ls -t /var/spool/asterisk/monitor/$(date +%Y/%m/%d) \| head -3` after a recorded call | `.wav` file exists, `CDR(recordingfile)` set |
| 16 | LDAP phone book | `ldapsearch -x -H ldaps://$PBX_DOMAIN -D "$PBX_LDAP_READER_DN" -W -b $PBX_LDAP_BASE_DN '(cn=*)' cn \| head` | entries returned; phone search works |
| 17 | Paging | Dial `$PBX_PAGE_EXT` from an allowed extension, then from a non-allowed one | allowed: desk phones play audio; other: "not in service" |
| 18 | Firewall | `security/CHECKLIST.md` items 3-10 | all PASS |
| 19 | Reboot | `reboot`; after 3 min repeat steps 1, 3, 5 | all PASS without manual steps |
| 20 | Clock | `chronyc tracking \| head -3`; check registrations after a `systemctl restart chrony` | registration count unchanged |

Failover drill: not part of v1 (warm standby is not included).
