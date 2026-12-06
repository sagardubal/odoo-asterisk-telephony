#!/usr/bin/env python3
# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Publish Grandstream provisioning files to the provisioning server on FreePBX.

Generates cfg<mac>.xml for every phone in phones.csv (gs_provision.build,
with the provisioning server settings), keeps one random login per phone in
--accounts (private CSV MAC,Password; created/extended as needed) and writes
ONE self-contained install script. Run that script as root on FreePBX: it
replaces /var/lib/pbx-gsprov and the htpasswd file with exactly these phones.

  gs_publish.py --phones phones.csv --credentials creds.csv --secrets gs-secrets.ini \\
      --accounts gsprov-accounts.csv --bundle publish.sh
"""
import argparse, base64, csv, io, os, secrets, string, subprocess, sys, tarfile

import gs_provision as g

ALPHA = string.ascii_letters + string.digits


def load_accounts(path):
    acc = {}
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                acc[g.norm_mac(r["MAC"])] = r["Password"]
    return acc


def save_accounts(path, acc):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["MAC", "Password"])
        for mac in sorted(acc):
            w.writerow([mac, acc[mac]])


def htpasswd_line(user, pw):
    out = subprocess.run(["htpasswd", "-niB", user], input=pw + "\n", capture_output=True, text=True, check=True)
    return out.stdout.strip()


def main(argv=None):
    ap = argparse.ArgumentParser()
    for a in ("--phones", "--credentials", "--accounts", "--bundle"):
        ap.add_argument(a, required=True)
    ap.add_argument("--secrets")
    g.add_site_args(ap)
    a = ap.parse_args(argv)
    g.apply_site(a)
    passwords = g.read_passwords(a.credentials)
    sec = g.load_secrets(a.secrets)
    acc = load_accounts(a.accounts)
    files, ht, bad = {}, [], 0
    with open(a.phones, newline="", encoding="utf-8") as f:
        for phone in csv.DictReader(f):
            try:
                mac = g.norm_mac(phone.get("MAC"))
                acc.setdefault(mac, "".join(secrets.choice(ALPHA) for _ in range(24)))
                files[f"cfg{mac}.xml"] = g.render(mac, g.build(phone, passwords, {}, sec, prov_password=acc[mac]))
                ht.append(htpasswd_line(mac, acc[mac]))
                print(f"cfg{mac}.xml  ext {phone['Extension'].strip()}  ({phone.get('Site') or 'office'})")
            except (ValueError, subprocess.CalledProcessError) as e:
                print(f"SKIPPED: {e}", file=sys.stderr); bad += 1
    save_accounts(a.accounts, acc)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in list(files.items()) + [("htpasswd", "\n".join(ht) + "\n")]:
            b = data.encode(); ti = tarfile.TarInfo(name); ti.size = len(b); t.addfile(ti, io.BytesIO(b))
    payload = base64.b64encode(buf.getvalue()).decode()
    script = f"""#!/bin/bash
# Grandstream provisioning publish ({len(files)} phones). Run as root on FreePBX.
set -euo pipefail
DIR=/var/lib/pbx-gsprov; HT=/etc/apache2/pbx-gsprov.htpasswd
[ -d "$DIR" ] || {{ echo "run prov-host.sh first"; exit 1; }}
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
echo '{payload}' | base64 -d | tar -xz -C "$T"
install -m 0640 -o root -g www-data "$T/htpasswd" "$HT"
rm -f "$DIR"/cfg*.xml
install -m 0640 -o root -g www-data "$T"/cfg*.xml "$DIR/"
echo "published: $(ls "$DIR" | wc -l) file(s)"
"""
    fd = os.open(a.bundle, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(script)
    print(f"{len(files)} phone(s) -> {a.bundle}; logins in {a.accounts}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
