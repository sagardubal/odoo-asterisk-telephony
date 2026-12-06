#!/usr/bin/env python3
# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Grandstream auto-provisioning files (cfg<mac>.xml) for desk phones.

Grandstream phones (GRP26xx, GXP) load their whole configuration from a file
named cfg<mac>.xml: either uploaded once on the phone's web page
(Maintenance > Upgrade and Provisioning > Upload Device Configuration) or
fetched at every boot from a config server (P237 "Config Server Path", or
DHCP option 66). This script writes one such file per phone.

Settings come from three layers, later wins:
  1. --template: a config EXPORTED from a phone that already works
     (Maintenance > Upgrade and Provisioning > Download Device
     Configuration). Its account fields are dropped; everything else (codecs,
     NAT, time zone, keys, LDAP...) is copied, so every phone matches it.
  2. Defaults below (server, transport, LDAP phone book) per site.
  3. The phone's own account: extension, name, password.

Usage:
  gs_provision.py --phones phones.csv --credentials creds.csv \\
      [--template template-export.txt] [--secrets secrets.ini] --out DIR

phones.csv:   MAC,Extension,Site,Name   (Site = office | remote; Name optional)
creds.csv:    any CSV with "Extension" and "SIP password" columns (and optional "Name")
secrets.ini:  [ldap] password = ...   [phone] admin_password = ...
              (optional; never commit it)
Output files hold SIP passwords: the folder is created 0700, files 0600.
"""

import argparse
import csv
import configparser
import os
import re
import sys
from xml.sax.saxutils import escape

# Account 1 P-values (identical across GRP26xx / GXP16xx-21xx firmware).
ACCOUNT_KEYS = {"P271", "P270", "P47", "P48", "P35", "P36", "P34", "P3", "P130"}

SITES = {
    # in the office: straight to the PBX on the LAN, plain UDP
    "office": {"P47": "10.0.0.5:5060", "P48": "", "P130": "0"},
    # outside: the public name over TLS
    "remote": {"P47": "pbx.example.com:5061", "P48": "", "P130": "2"},
}

# Call settings from a working GRP2601W (firmware 1.0.7.48). Applied to every phone. The rest of a --template is
# only copied with --template-all: an export also holds the phone's network
# and Wi-Fi settings, which would move another phone onto the template phone's network.
COMMON = {
    "P52": "4",      # NAT traversal: auto (keep-alive)
    "P2329": "0",    # SIP URI scheme with TLS: sip (not sips)
    "P64": "auto",   # time zone from DHCP / auto
    "P30": "pool.ntp.org",
    "P2331": "1",    # Use Actual Ephemeral Port in Contact with TCP/TLS (on)
}

# Our provisioning server (provisioning/prov-host.sh).
# With --accounts, every file also points the phone back at it, so after ONE
# manual upload all later changes reach the phone by itself.
PROV_PATH = {"office": "10.0.0.5:8443/gsprov", "remote": "pbx.example.com:8443/gsprov"}


def prov_values(site, mac, password):
    return {
        "P212": "2",            # config via HTTPS
        "P237": PROV_PATH[site],  # config server path
        "P1360": mac,           # config server user = the phone's MAC
        "P1361": password,      # its own password
        "P238": "0",            # always check the file
        "P194": "1",            # automatic check every P193 minutes
        "P193": "720",          # twice a day (a reboot also fetches it)
    }


# LDAP phone book. P-values from the
# phone's own AliasTemplate.xml (GRP2601W 1.0.7.48); options are numeric in
# P-value files (0 = No / LDAP, 1 = Yes / LDAPS).
LDAP = {
    "P8020": "pbx.example.com",   # server address
    "P8021": "636",                     # port
    "P8022": "dc=example,dc=com",  # base DN
    "P8025": "(&(objectClass=inetOrgPerson)(telephoneNumber=%))",  # number filter
    "P8026": "(&(objectClass=inetOrgPerson)(cn=%))",               # name filter
    "P8027": "3",                       # protocol version 3 (typical value)
    "P8028": "displayName",             # name attributes
    "P8029": "telephoneNumber mobile",  # number attributes
    "P8030": "displayName",             # display name attributes
    "P8031": "50",                      # max hits
    "P8032": "10",                      # search timeout (s)
    "P8034": "1",                       # lookup for outgoing calls
    "P8035": "1",                       # lookup for incoming calls
    "P8037": "1",                       # connection mode: LDAPS (slapd is LDAPS-only)
}
LDAP_BIND_KEY, LDAP_PASS_KEY = "P8023", "P8024"
LDAP_BIND_DN = "cn=directory-reader,ou=system,dc=example,dc=com"
ADMIN_PASS_KEY = "P2"

MAC_RX = re.compile(r"^[0-9a-f]{12}$")
P_LINE = re.compile(r"^\s*(P\d+)\s*=\s*(.*?)\s*$")
P_XML = re.compile(r"<(P\d+)>(.*?)</\1>", re.S)


def norm_mac(mac):
    m = re.sub(r"[^0-9a-fA-F]", "", mac or "").lower()
    if not MAC_RX.match(m):
        raise ValueError(f"bad MAC {mac!r}")
    return m


def read_template(path):
    """P-values from a Grandstream export: 'Pnnn = value' text or XML."""
    if not path:
        return {}
    text = open(path, encoding="utf-8", errors="replace").read()
    vals = dict(P_XML.findall(text)) if "<config" in text else {}
    if not vals:
        for line in text.splitlines():
            m = P_LINE.match(line)
            if m:
                vals[m.group(1)] = m.group(2)
    # never inherit the template phone's account, admin password or LDAP password
    for key in ACCOUNT_KEYS | {ADMIN_PASS_KEY, LDAP_PASS_KEY, "P237"}:
        vals.pop(key, None)
    return vals


def read_passwords(path):
    out = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            row = {(k or "").strip().lower(): v for k, v in row.items()}
            ext = (row.get("extension") or "").strip()
            pw = (row.get("sip password") or "").strip()
            if ext and pw:
                out[ext] = (pw, (row.get("name") or "").strip())
    return out


def build(phone, passwords, template, secrets, template_all=False, prov_password=None):
    ext = phone["Extension"].strip()
    site = (phone.get("Site") or "office").strip().lower()
    if site not in SITES:
        raise ValueError(f"{ext}: site must be office or remote, not {site!r}")
    if ext not in passwords:
        raise ValueError(f"{ext}: no SIP password in the credentials file")
    pw, cred_name = passwords[ext]
    name = (phone.get("Name") or "").strip() or cred_name or ext
    vals = dict(template) if template_all else {}
    vals.update(COMMON)
    vals.update(SITES[site])
    vals.update(LDAP)
    if secrets.get("ldap_password"):
        vals[LDAP_BIND_KEY] = LDAP_BIND_DN
        vals[LDAP_PASS_KEY] = secrets["ldap_password"]
    if secrets.get("admin_password"):
        vals[ADMIN_PASS_KEY] = secrets["admin_password"]
    if prov_password:
        vals.update(prov_values(site, norm_mac(phone.get("MAC")), prov_password))
    vals.update({
        "P271": "1",          # account active
        "P270": f"{ext} {name}"[:40],  # account name (shown on screen)
        "P35": ext,           # SIP user ID
        "P36": ext,           # authenticate ID
        "P34": pw,            # authenticate password
        "P3": name[:40],      # display name (caller ID name)
    })
    return vals


def render(mac, vals):
    body = "\n".join(f"    <{k}>{escape(str(v))}</{k}>"
                     for k, v in sorted(vals.items(), key=lambda kv: int(kv[0][1:])))
    return (f'<?xml version="1.0" encoding="UTF-8" ?>\n<gs_provision version="1">\n'
            f"  <mac>{mac}</mac>\n  <config version=\"1\">\n{body}\n  </config>\n</gs_provision>\n")


def load_secrets(path):
    if not path:
        return {}
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path)
    return {"ldap_password": cp.get("ldap", "password", fallback=""),
            "admin_password": cp.get("phone", "admin_password", fallback="")}


def apply_site(args):
    """Override the example server names, base DN and bind DN from the command line."""
    if args.office_server:
        SITES["office"]["P47"] = args.office_server
        PROV_PATH["office"] = args.office_server.split(":")[0] + ":8443/gsprov"
    if args.remote_server:
        SITES["remote"]["P47"] = args.remote_server
        host = args.remote_server.split(":")[0]
        PROV_PATH["remote"] = host + ":8443/gsprov"
        LDAP["P8020"] = host
    if args.ldap_base_dn:
        LDAP["P8022"] = args.ldap_base_dn
    if args.ldap_bind_dn:
        global LDAP_BIND_DN
        LDAP_BIND_DN = args.ldap_bind_dn


def add_site_args(ap):
    ap.add_argument("--office-server", help="host:port of the PBX on the LAN (default 10.0.0.5:5060)")
    ap.add_argument("--remote-server", help="host:port of the PBX over TLS (default pbx.example.com:5061)")
    ap.add_argument("--ldap-base-dn", help="LDAP base DN (default dc=example,dc=com)")
    ap.add_argument("--ldap-bind-dn", help="LDAP reader DN")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--phones", required=True)
    ap.add_argument("--credentials", required=True)
    ap.add_argument("--template")
    ap.add_argument("--template-all", action="store_true",
                    help="copy EVERY setting of --template (incl. network/Wi-Fi): only for phones on the same network as the template phone")
    ap.add_argument("--secrets")
    ap.add_argument("--out", required=True)
    add_site_args(ap)
    a = ap.parse_args(argv)
    apply_site(a)
    passwords = read_passwords(a.credentials)
    template = read_template(a.template)
    secrets = load_secrets(a.secrets)
    os.makedirs(a.out, mode=0o700, exist_ok=True)
    os.chmod(a.out, 0o700)
    ok, failed = 0, 0
    with open(a.phones, newline="", encoding="utf-8") as f:
        for phone in csv.DictReader(f):
            try:
                mac = norm_mac(phone.get("MAC"))
                xml = render(mac, build(phone, passwords, template, secrets, a.template_all))
            except ValueError as e:
                print(f"SKIPPED: {e}", file=sys.stderr)
                failed += 1
                continue
            path = os.path.join(a.out, f"cfg{mac}.xml")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(xml)
            print(f"cfg{mac}.xml  ext {phone['Extension'].strip()}  ({phone.get('Site') or 'office'})")
            ok += 1
    if template and not a.template_all:
        print("NOTE: --template read but not copied (add --template-all to copy it, network/Wi-Fi included).",
              file=sys.stderr)
    print(f"{ok} file(s) written to {a.out}, {failed} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
