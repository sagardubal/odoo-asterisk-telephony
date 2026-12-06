# Phone directory: client settings

| Setting | Value |
|---|---|
| Server | `pbx.example.com`. On the LAN you may use 192.0.2.10, but the certificate name must match, so prefer the DNS name. |
| Port / TLS | 636 LDAPS: the default, works on the LAN and from the internet. 389 plain is off; it can be enabled for the LAN only (`LDAP_PLAIN_LAN=1`). |
| Base DN | `dc=example,dc=com` |
| Bind DN | `cn=directory-reader,ou=system,dc=example,dc=com` |
| Password | Stored in `/root/pbx-ldap-reader.txt` on FreePBX. It is the same for every phone and read-only. |
| Search filter | `(&(objectClass=inetOrgPerson)(\|(cn=*%s*)(telephoneNumber=%s*)))` |
| Name attribute | `displayName` (or `cn`) |
| Number attributes | `telephoneNumber` (desk). `mobile` is only present for people who opted in. |

What the directory contains:
- People (`ou=people`).
- Chat groups (`ou=groups`, 7xx). These take **text only**; calling them does nothing.
- Conference rooms (`ou=rooms`, 800).

## Linphone (desktop 5.x and mobile)

Settings → Contacts → LDAP → Add:
- **Server URL:** `ldaps://pbx.example.com:636`
- **Bind DN / password:** as in the table above.
- **Base object:** `dc=example,dc=com`
- **Filter:** `(&(objectClass=inetOrgPerson)(|(cn=*%s*)(telephoneNumber=%s*)))`
- **Max results:** 50. **Timeout:** 5 s. **Min characters:** 2.
- **Name attribute:** `displayName`. **SIP attribute:** `telephoneNumber`. **SIP domain:** `pbx.example.com`.
- **Use TLS:** on. **Verify certificates:** on (the Let's Encrypt cert).

## Yealink T31P

In the web UI, go to Directory → LDAP:
- **Enable LDAP:** Enabled. **LDAP TLS Mode:** LDAPS. **Server Address:** `pbx.example.com`. **Port:** 636.
- **Base:** `dc=example,dc=com`. **User Name:** the bind DN. **Password:** the reader password.
- **LDAP Name Filter:** `(&(objectClass=inetOrgPerson)(cn=*%*))`
- **LDAP Number Filter:** `(&(objectClass=inetOrgPerson)(telephoneNumber=%*))`
- **LDAP Name Attributes:** `displayName cn`
- **LDAP Number Attributes:** `telephoneNumber mobile`
- **LDAP Display Name:** `%displayName`
- **Max Hits:** 50. **Protocol:** Version 3. **Sort Results:** Enabled. **LDAP Lookup For Incoming Call:** Enabled.

Also set the DSS key (or Directory → Setting) to show "LDAP".

The equivalent provisioning keys are `ldap.enable = 1`, `ldap.tls_mode = 2`, `ldap.host`, `ldap.port = 636`, `ldap.base`, `ldap.user`, `ldap.password`, `ldap.name_filter`, `ldap.number_filter`, `ldap.name_attr`, `ldap.numb_attr`, `ldap.display_name`, `ldap.max_hits = 50`, `ldap.call_in_lookup = 1`.

## Grandstream GRP2601P

In the web UI, go to Phonebook → LDAP:
- **Connection Mode:** LDAPS. **Server Address:** `pbx.example.com`. **Port:** 636.
- **Base DN:** `dc=example,dc=com`. **Username:** the bind DN. **Password:** the reader password.
- **LDAP Name Filter:** `(&(objectClass=inetOrgPerson)(cn=%))`
- **LDAP Number Filter:** `(&(objectClass=inetOrgPerson)(telephoneNumber=%))`
- **LDAP Name Attributes:** `displayName`. **LDAP Number Attributes:** `telephoneNumber mobile`. **LDAP Display Name Attributes:** `displayName`.
- **Max Hits:** 50. **Search Timeout:** 10 s. **LDAP Lookup:** incoming and outgoing calls.
- **Protocol Version:** 3.

## Firewall

| Port | Allowed from | Notes |
|---|---|---|
| TCP 636 | LAN and internet | Needed. Internet access is for remote Linphone. Rate-limit it with fail2ban (below). |
| TCP 389 | nobody | Closed by default. LAN only if `LDAP_PLAIN_LAN=1` is ever used. |

fail2ban for slapd:
- Filter on failed binds, `conn=.* op=.* RESULT tag=97 err=49`, in the syslog lines that slapd writes (`olcLogLevel: stats`).
- Suggested limits: maxretry 5, bantime 1h.
