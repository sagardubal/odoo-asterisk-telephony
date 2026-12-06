# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Company phone directory: Odoo /pbx_telephony/directory -> OpenLDAP.

The connector (root) talks to the local slapd over ldapi:/// with SASL
EXTERNAL, so no LDAP admin password exists anywhere. Sync = diff:
read the managed subtrees, compute adds / modifies / deletes, apply them
with ldapmodify. Each entry change is atomic and the whole sync is
idempotent, so an interrupted run is repaired by the next one (every
15 min). Guard: if Odoo suddenly returns far fewer people than LDAP has
(default: more than 50 % fewer), nothing is deleted unless --force.

Entries (all inetOrgPerson so one client filter finds everything):
  uid=u<odoo id>,ou=people    person: cn, sn, givenName, displayName,
                              telephoneNumber (desk), ou, title, mail,
                              mobile only if the user opted in
  uid=p<id>,ou=people         Phone User without an Odoo login (Odoo): name and numbers only
  uid=d<number>,ou=people     shared desk, named after the desk
                              (description: who uses it)
telephoneNumber holds every number of the entry ("phones", e.g. desk and
own Linphone); older payloads only have "ext".
  uid=g<7xx>,ou=groups        chat group (text only)
  uid=r<800>,ou=rooms         conference room
  uid=c<511>,ou=codes         dial code for a staff board (,
                              pantry codes in the phone
                              book): displayName "Pantry: Tea", cn both
                              "Pantry: Tea" and "Tea" so either name finds it.
                              From [dialcodes] lines with boards, plus
                              [ldap] extra_codes (e.g. 521 = Pantry: Bell).
"""

import base64
import subprocess

OC = ["top", "person", "organizationalPerson", "inetOrgPerson"]
MANAGED_OUS = ("people", "groups", "rooms", "codes")


class LdapError(Exception):
    pass


def board_codes(dialcodes, extra=None):
    """[dialcodes] with boards (+ [ldap] extra_codes) -> [(code, group, label)].

    The label is the message up to its first {placeholder}; the group is the
    first board's name ("pantry" -> "Pantry")."""
    out = {}
    for code, dc in (dialcodes or {}).items():
        if not dc.boards:
            continue
        label = dc.template.split("{", 1)[0].strip(" -,(:|")
        if label:
            out[code] = (code, dc.boards[0].replace("-", " ").replace("_", " ").title(), label)
    for code, raw in (extra or {}).items():
        group, _sep, label = str(raw).partition(":")
        if code.isdigit() and label.strip():
            out[code] = (code, group.strip(), label.strip())
        elif code.isdigit() and group.strip():
            out[code] = (code, "", group.strip())
    return [out[k] for k in sorted(out, key=int)]


def desired_entries(data, base_dn, codes=()):
    entries = {}

    def add(dn, **attrs):
        entry = {"objectClass": list(OC)}
        for key, value in attrs.items():
            if value in (None, "", []):
                continue
            entry[key] = value if isinstance(value, list) else [str(value)]
        entries[dn.lower()] = (dn, entry)

    for p in data.get("people", []):
        add(
            f"uid={p['uid']},ou=people,{base_dn}",
            uid=p["uid"], cn=p["name"], sn=p.get("sn") or p["name"],
            givenName=p.get("given_name"), displayName=p["name"],
            telephoneNumber=list(p.get("phones") or [p["ext"]]), ou=p.get("department"),
            title=p.get("title"), mail=p.get("mail"), mobile=p.get("mobile"),
            description=p.get("description"),
        )
    for g in data.get("groups", []):
        add(
            f"uid=g{g['number']},ou=groups,{base_dn}",
            uid=f"g{g['number']}", cn=f"Chat: {g['name']}", sn="Chat group",
            displayName=f"Chat: {g['name']}", telephoneNumber=g["number"],
            description="Text messages only (SIP MESSAGE)",
        )
    for r in data.get("conferences", []):
        add(
            f"uid=r{r['number']},ou=rooms,{base_dn}",
            uid=f"r{r['number']}", cn=r["name"], sn="Conference",
            displayName=r["name"], telephoneNumber=r["number"],
        )
    for code, group, label in codes:
        name = f"{group}: {label}" if group else label
        add(
            f"uid=c{code},ou=codes,{base_dn}",
            uid=f"c{code}", cn=sorted({name, label}), sn=label, displayName=name,
            telephoneNumber=code, ou=group or None,
            description="Dial code: request on the staff board",
        )
    return entries


def parse_ldif(text):
    """Parse `ldapsearch -LLL -o ldif-wrap=no` output."""
    entries = {}
    for block in text.strip().split("\n\n"):
        dn, attrs = None, {}
        for line in block.splitlines():
            if not line or line.startswith("#"):
                continue
            if ":: " in line:
                key, value = line.split(":: ", 1)
                value = base64.b64decode(value).decode("utf-8")
            elif ": " in line:
                key, value = line.split(": ", 1)
            else:
                continue
            if key.lower() == "dn":
                dn = value
            else:
                attrs.setdefault(key, []).append(value)
        if dn:
            entries[dn.lower()] = (dn, attrs)
    return entries


def _line(key, value):
    raw = str(value)
    safe = raw.isascii() and raw == raw.strip() and not raw.startswith((":", "<")) \
        and "\n" not in raw and "\r" not in raw
    if safe:
        return f"{key}: {raw}"
    return f"{key}:: {base64.b64encode(raw.encode()).decode()}"


def _norm(attrs):
    return {k.lower(): sorted(v) for k, v in attrs.items()}


def diff_ldif(current, desired, base_dn, allow_delete=True):
    """Return (ldif text, stats)."""
    chunks, stats = [], {"add": 0, "modify": 0, "delete": 0}
    managed = tuple(f",ou={ou},{base_dn}".lower() for ou in MANAGED_OUS)
    for key, (dn, attrs) in desired.items():
        if key not in current:
            chunks.append("\n".join([_line("dn", dn), "changetype: add"]
                                    + [_line(k, v) for k, vals in attrs.items() for v in vals]))
            stats["add"] += 1
            continue
        have = _norm(current[key][1])
        want = _norm(attrs)
        ops = []
        for k, vals in attrs.items():
            if k.lower() == "objectclass":
                continue
            if have.get(k.lower()) != sorted(vals):
                ops.append("\n".join([f"replace: {k}"] + [_line(k, v) for v in vals]))
        for k in current[key][1]:
            if k.lower() not in want and k.lower() != "objectclass":
                ops.append(f"delete: {k}")
        if ops:
            chunks.append("\n".join([_line("dn", dn), "changetype: modify"]) + "\n"
                          + "\n-\n".join(ops) + "\n-")
            stats["modify"] += 1
    if allow_delete:
        for key, (dn, _attrs) in current.items():
            if key not in desired and key.endswith(managed):
                chunks.append("\n".join([_line("dn", dn), "changetype: delete"]))
                stats["delete"] += 1
    return ("\n\n".join(chunks) + "\n") if chunks else "", stats


class LdapDirectory:
    def __init__(self, cfg, runner=subprocess.run):
        self.cfg, self.runner = cfg, runner

    def _auth(self):
        return ["-H", self.cfg.ldap_uri, "-Y", "EXTERNAL", "-Q"]

    def ensure_ous(self):
        """Create a managed ou (e.g. ou=codes) the first time."""
        for ou in MANAGED_OUS:
            proc = self.runner(
                ["ldapsearch", "-LLL", *self._auth(), "-b", f"ou={ou},{self.cfg.ldap_base_dn}",
                 "-s", "base", "(objectClass=*)", "dn"],
                capture_output=True, text=True, timeout=60)
            if proc.returncode == 32:
                self.apply(f"dn: ou={ou},{self.cfg.ldap_base_dn}\nchangetype: add\n"
                           f"objectClass: organizationalUnit\nou: {ou}\n")

    def read_current(self):
        entries = {}
        for ou in MANAGED_OUS:
            proc = self.runner(
                ["ldapsearch", "-LLL", "-o", "ldif-wrap=no", *self._auth(),
                 "-b", f"ou={ou},{self.cfg.ldap_base_dn}", "-s", "one", "(objectClass=*)", "*"],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode not in (0, 32):  # 32 = no such object
                raise LdapError((proc.stderr or "ldapsearch failed").strip()[:200])
            entries.update(parse_ldif(proc.stdout))
        return entries

    def apply(self, ldif):
        if not ldif:
            return
        proc = self.runner(["ldapmodify", *self._auth()], input=ldif,
                           capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise LdapError((proc.stderr or "ldapmodify failed").strip()[:300])

    def sync(self, data, force=False):
        codes = board_codes(getattr(self.cfg, "dialcodes", {}), getattr(self.cfg, "ldap_extra_codes", {}))
        desired = desired_entries(data, self.cfg.ldap_base_dn, codes)
        if codes:
            self.ensure_ous()
        current = self.read_current()
        people_now = sum(1 for k in current if ",ou=people," in k)
        people_new = sum(1 for k in desired if ",ou=people," in k)
        allow_delete = True
        if not force and people_now and people_new < people_now * (100 - self.cfg.ldap_max_shrink_pct) / 100:
            allow_delete = False
        ldif, stats = diff_ldif(current, desired, self.cfg.ldap_base_dn, allow_delete)
        self.apply(ldif)
        stats["deletes_blocked"] = not allow_delete
        stats["people"] = people_new
        return stats
