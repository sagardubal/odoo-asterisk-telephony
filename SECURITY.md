# Security policy

## Report a vulnerability

Do not open a public issue. Use a private GitHub security advisory:
https://github.com/sagardubal/odoo-asterisk-telephony/security/advisories/new

Include: affected file and version, steps to reproduce, impact, and a suggested fix if you have one.
Do not include real secrets or real customer data. Expected response: acknowledgement within 7 days.
This is a single-maintainer project: fix times are best effort.

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | yes |
| older | no |

## Scope

In scope: `odoo/pbx_telephony`, `connector/`, `asterisk/` scripts and templates.
Known open items and the security model: `docs/SECURITY-NOTES.md`.
Out of scope: vulnerabilities in Asterisk, FreePBX, Odoo, or phone firmware (report those upstream).

## For operators

Run `asterisk/security/CHECKLIST.md` after every install. Run `scripts/check-secrets.sh` before you
publish a fork. Never expose SIP 5060, SSH, the FreePBX admin UI, AMI, MariaDB or the connector port
to the internet.
