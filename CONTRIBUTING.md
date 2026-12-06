# Contributing

Pull requests are welcome. Keep changes small and focused.

1. Open an issue first for a large change.
2. Tests must pass. Connector: `python3 -m pytest connector -q`. Asterisk tools:
   `python3 -m unittest` in `asterisk/config`, `asterisk/provisioning`, `asterisk/paging`.
   Odoo: see "Tests" in `docs/odoo/INSTALL.md` (needs an Odoo 18 container).
3. Add a test for each fix or feature.
4. Never commit a secret, a real IP, a real phone number or a company name. Use `example.com` and
   RFC 5737 addresses (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`). Run
   `bash scripts/check-secrets.sh` before you push.
5. Python in `connector/` uses the standard library only. Do not add a dependency without a reason.
6. Licences: new files are AGPL-3.0-or-later. Code in `asterisk/modules/` is GPL-2.0-only.
   Keep the upstream copyright lines in files derived from OCA `voip_oca`.
7. Report security problems through `SECURITY.md`, not through a public issue.
