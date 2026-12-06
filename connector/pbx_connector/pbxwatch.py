# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""PBX health watchdog (connector notify if the FreePBX server goes offline or has an issue).

Run every minute as root by pbx-watch.timer. Checks:
  asterisk    the phone engine answers (core show uptime)
  connector   pbx-connector service is active
  trunk:<aor> each [pbxwatch] trunks AOR has an Avail contact (Plivo)
  reg:<name>  each [pbxwatch] registrations line is Registered
  phones      at least min_phones phone contacts are Avail
  disk        / has at least disk_min_free_pct free
  odoo        Odoo answers /web/health
  calls:<t> outbound calls on trunk <t> are not being refused: in the
              last call_window_minutes, at least call_min_refused calls ended
              unanswered within 3 s, they are most of the attempts and none was
              answered. The trunk can look Avail while it refuses every call
              (31 Oct 2026, internet on the backup line).
  public_ip the PBX's public IPv4 is the address it announces in SIP
              (external_signaling_address). A mismatch = the office internet
              moved to another line: outside phones and incoming calls fail.
              external_ip_action = switch also changes the announced address
              (FreePBX setting + reload + restart when no call is up).
  internet the PBX can reach the internet at all
  backup the last off-site backup is younger than backup_max_age_hours

A check alerts after ``fail_after`` failed runs in a row, repeats every
``repeat_minutes`` while it lasts, and says when it recovers. Every
``heartbeat_minutes`` a heartbeat goes to the webhook so the receiver can alert when the
PBX itself is gone (the PBX cannot report its own death). Alerts are always
in the journal; the webhook needs [notify] url + secret and [pbxwatch] target.

    [pbxwatch]
    enabled = yes
    target = pbx-alerts
    trunks = Plivo
    registrations =
    min_phones = 20
    disk_min_free_pct = 10
    fail_after = 2
    repeat_minutes = 60
    heartbeat_minutes = 2
    call_window_minutes = 15
    call_min_refused = 5
    public_ip_urls = https://api.ipify.org, https://ifconfig.me/ip
    external_ip_action = alert        ; alert | switch
    backup_max_age_hours = 36         ; 0 = no backup check
"""

import configparser
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.request

_logger = logging.getLogger("pbx_connector.pbxwatch")

STATE_FILE = "/var/lib/pbx-connector/pbxwatch.json"
BACKUP_MARKER = "/var/backups/pbx/last-offsite-ok"
NAMES = {
    "asterisk": "Phone engine (Asterisk)",
    "connector": "Odoo connector service",
    "phones": "Phones online",
    "disk": "PBX disk",
    "odoo": "Odoo (from the PBX)",
    "public_ip": "Office internet line",
    "internet": "Internet from the PBX",
    "backup": "Off-site PBX backup",
}
IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def settings(cfg_path):
    p = configparser.ConfigParser()
    p.read(cfg_path)
    s = p["pbxwatch"] if p.has_section("pbxwatch") else {}
    split = lambda v: [x.strip() for x in str(v or "").split(",") if x.strip()]  # noqa: E731
    return {
        "enabled": str(s.get("enabled", "no")).strip().lower() in ("1", "yes", "true", "on"),
        "targets": split(s.get("target", "")),  # one or more notify target keys
        "trunks": split(s.get("trunks", "Plivo")),
        "registrations": split(s.get("registrations", "")),
        "min_phones": int(s.get("min_phones", 20)),
        "disk_min_free_pct": float(s.get("disk_min_free_pct", 10)),
        "fail_after": max(1, int(s.get("fail_after", 2))),
        "repeat_minutes": int(s.get("repeat_minutes", 60)),
        "heartbeat_minutes": int(s.get("heartbeat_minutes", 2)),
        "call_window_minutes": max(5, int(s.get("call_window_minutes", 15))),
        "call_min_refused": max(2, int(s.get("call_min_refused", 5))),
        "public_ip_urls": split(s.get("public_ip_urls", "https://api.ipify.org, https://ifconfig.me/ip")),
        "external_ip_action": "switch" if str(s.get("external_ip_action", "alert")).split(";")[0].strip()
                              .lower() == "switch" else "alert",
        "backup_max_age_hours": float(str(s.get("backup_max_age_hours", 0)).split(";")[0] or 0),
    }


# ---------------------------------------------------------------- parsing
def parse_contacts(text):
    """'pjsip show contacts' -> {aor: [status, ...]}."""
    out = {}
    for m in re.finditer(r"^\s*Contact:\s+([^/\s]+)/\S+\s+\S+\s+(\S+)", text or "", re.M):
        if m.group(1) == "<Aor":
            continue
        out.setdefault(m.group(1), []).append(m.group(2))
    return out


def parse_registrations(text):
    """'pjsip show registrations' -> {name: status}."""
    out = {}
    for m in re.finditer(r"^\s*([\w.-]+)/\S+\s+\S+\s+(\w+)", text or "", re.M):
        if m.group(1) != "<Registration":
            out[m.group(1)] = m.group(2)
    return out


def evaluate(contacts_text, regs_text, s, connector_active, disk_free_pct, odoo_ok):
    """-> {check: (ok, detail)} from raw inputs (pure; tested)."""
    res = {}
    res["asterisk"] = (contacts_text is not None, "" if contacts_text is not None else "no answer")
    if contacts_text is None:
        return res  # nothing else can be judged
    contacts = parse_contacts(contacts_text)
    for aor in s["trunks"]:
        states = contacts.get(aor, [])
        res[f"trunk:{aor}"] = ("Avail" in states, ",".join(states) or "no contact")
    regs = parse_registrations(regs_text)
    for name in s["registrations"]:
        st = regs.get(name, "missing")
        res[f"reg:{name}"] = (st == "Registered", st)
    skip = set(s["trunks"])
    # desk and analog phones only: Odoo browser (99xxx) and app (98xxx) phones
    # come and go with laptops and mobiles, every night
    phones = sum(1 for aor, sts in contacts.items()
                 if aor not in skip and aor.isdigit() and not aor.startswith(("98", "99"))
                 and "Avail" in sts)
    res["phones"] = (phones >= s["min_phones"], f"{phones} online")
    res["connector"] = (connector_active, "" if connector_active else "not active")
    res["disk"] = (disk_free_pct >= s["disk_min_free_pct"], f"{disk_free_pct:.0f}% free")
    res["odoo"] = (odoo_ok, "" if odoo_ok else "no answer")
    return res


REFUSED = ("NO ANSWER", "FAILED", "CONGESTION")


def trunk_calls(rows, s):
    """rows = [(disposition, duration_s)] of one trunk's outbound legs in the window.

    -> (ok, detail), or (None, detail) when too few calls to judge (the state is
    then left alone: no false 'recovered' just because people stopped dialling).
    """
    attempts = len(rows)
    answered = sum(1 for d, _ in rows if d == "ANSWERED")
    refused = sum(1 for d, sec in rows if d in REFUSED and sec <= 3)
    detail = f"{refused} of {attempts} calls refused in {s['call_window_minutes']} min, {answered} answered"
    if answered:
        return True, detail
    if refused >= s["call_min_refused"] and refused * 10 >= attempts * 6:
        return False, detail
    if attempts >= s["call_min_refused"]:
        return True, detail  # enough calls, mostly ringing out normally
    return None, detail


def public_ip_check(public, announced):
    """-> {check: (ok|None, detail)} for the internet line."""
    if public is None:
        return {"internet": (False, "no public IP service answers")}
    out = {"internet": (True, public)}
    if not announced:
        out["public_ip"] = (None, "PBX announces no external address")
    elif public == announced:
        out["public_ip"] = (True, f"main line {public}")
    else:
        out["public_ip"] = (False, f"office internet now goes out as {public}, the PBX announces "
                                   f"{announced}: outside phones and incoming calls fail")
    return out


def backup_check(age_hours, s):
    if not s["backup_max_age_hours"]:
        return {}
    if age_hours is None:
        return {"backup": (False, "no off-site backup yet")}
    ok = age_hours <= s["backup_max_age_hours"]
    return {"backup": (ok, f"last one {age_hours:.0f} h ago")}


def should_switch(st, public, s, now):
    """Switch the announced address only for a stable new IP, at most every 30 min."""
    return bool(s["external_ip_action"] == "switch" and public and IPV4.match(public)
                and st.get("fails", 0) >= 3 and now - st.get("switched", 0) >= 1800)


def decide(state, results, s, now):
    """Update state, -> list of (check, 'problem'|'still'|'recovered', detail)."""
    out = []
    for check, (ok, detail) in sorted(results.items()):
        st = state.setdefault(check, {"fails": 0, "alerted": False, "since": None, "last": 0})
        if ok is None:
            continue  # cannot judge this run
        if ok:
            if st["alerted"]:
                out.append((check, "recovered", detail))
            st.update(fails=0, alerted=False, since=None, last=0)
            continue
        st["fails"] += 1
        st["since"] = st["since"] or now
        if not st["alerted"] and st["fails"] >= s["fail_after"]:
            st.update(alerted=True, last=now)
            out.append((check, "problem", detail))
        elif st["alerted"] and s["repeat_minutes"] and now - st["last"] >= s["repeat_minutes"] * 60:
            st["last"] = now
            out.append((check, "still", detail))
    return out


def message(check, what, detail, since, now):
    if check.startswith("trunk:"):
        name = f"Trunk {check[6:]}"
    elif check.startswith("calls:"):
        name = f"Outgoing calls on {check[6:]}"
    elif check.startswith("reg:"):
        name = f"Registration {check[4:]}"
    else:
        name = NAMES.get(check, check)
    if what == "switched":
        return (f"CHANGED - phone system: the PBX now announces {detail} (FreePBX External Address); "
                "Asterisk restarts as soon as no call is up.")
    if what == "switch_failed":
        return f"PROBLEM - phone system: could not change the PBX's announced address to {detail}."
    if what == "recovered":
        return f"RECOVERED - phone system: {name} OK again ({detail})." if detail else \
            f"RECOVERED - phone system: {name} OK again."
    when = time.strftime("%H:%M", time.localtime(since or now))
    head = "STILL DOWN" if what == "still" else "PROBLEM"
    return f"{head} - phone system: {name}: {detail or 'failing'} since {when}. FreePBX 192.0.2.10."


# ---------------------------------------------------------------- probes
def _run(args, timeout=10):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _odoo_ok(base_url):
    if not base_url:
        return True  # not configured: not this watchdog's business
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/web/health", timeout=8) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001 - any failure = not reachable
        return False


def _trunk_rows(cfg, trunk, minutes):
    from .mysqlcli import MySQLError, query

    if not re.match(r"^[\w.-]+$", trunk):
        return None
    try:
        rows = query(cfg, "SELECT disposition, duration FROM cdr WHERE dstchannel LIKE "
                          f"'PJSIP/{trunk}-%' AND calldate >= NOW() - INTERVAL {int(minutes)} MINUTE")
    except (MySQLError, OSError, subprocess.SubprocessError) as e:
        _logger.warning("calls:%s: CDR not readable: %s", trunk, e)
        return None
    return [(r.get("disposition") or "", int(r.get("duration") or 0)) for r in rows]


def _public_ip(urls):
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=6) as r:
                ip = r.read(64).decode("ascii", "replace").strip()
            if IPV4.match(ip):
                return ip
        except Exception:  # noqa: BLE001 - try the next service
            continue
    return None


def parse_announced(text):
    m = re.search(r"external_signaling_address\s*:\s*(\S+)", text or "")
    return m.group(1) if m and IPV4.match(m.group(1)) else None


def _backup_age_hours(now):
    try:
        return (now - os.path.getmtime(BACKUP_MARKER)) / 3600
    except OSError:
        return None


def _switch_external(cfg, ip):
    """FreePBX External Address -> ip, rebuild config, restart Asterisk once no call is up.
    pjsip transports have allow_reload=no, so only a restart applies the address."""
    if not IPV4.match(ip):
        return False
    sql = f"UPDATE kvstore_Sipsettings SET val='{ip}' WHERE `key`='externip'"
    steps = [["mysql", "asterisk", "-e", sql], ["fwconsole", "reload"],
             [cfg.asterisk_bin, "-rx", "core restart when convenient"]]
    for args in steps:
        if _run(args, timeout=180) is None:
            _logger.error("public_ip switch: %s failed", args[0])
            return False
    return True


def run(cfg_path="/etc/pbx-connector.ini", state_file=STATE_FILE, now=None):
    from .config import load
    from .dialcode import post_notify

    s = settings(cfg_path)
    if not s["enabled"]:
        return 0
    cfg = load(cfg_path)
    now = now or time.time()
    contacts = _run([cfg.asterisk_bin, "-rx", "pjsip show contacts"])
    regs = _run([cfg.asterisk_bin, "-rx", "pjsip show registrations"]) or ""
    active = (_run(["systemctl", "is-active", "pbx-connector"]) or "").strip() == "active"
    du = shutil.disk_usage("/")
    results = evaluate(contacts, regs, s, active, du.free * 100 / du.total, _odoo_ok(cfg.base_url))
    public = _public_ip(s["public_ip_urls"]) if s["public_ip_urls"] else None
    announced = parse_announced(_run([cfg.asterisk_bin, "-rx", "pjsip show transport 0.0.0.0-udp"]))
    if s["public_ip_urls"] and contacts is not None:
        results.update(public_ip_check(public, announced))
        for trunk in s["trunks"]:
            rows = _trunk_rows(cfg, trunk, s["call_window_minutes"])
            if rows is not None:
                results[f"calls:{trunk}"] = trunk_calls(rows, s)
    results.update(backup_check(_backup_age_hours(now), s))
    try:
        with open(state_file) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    checks = state.setdefault("checks", {})
    can_send = bool(s["targets"] and cfg.notify_url and cfg.notify_secret)
    events = decide(checks, results, s, now)
    ip_st = checks.get("public_ip", {})
    if results.get("public_ip", (True,))[0] is False and should_switch(ip_st, public, s, now):
        done = _switch_external(cfg, public)
        ip_st["switched"] = now
        events.append(("public_ip", "switched" if done else "switch_failed", public))
    for check, what, detail in events:
        text = message(check, what, detail, checks.get(check, {}).get("since"), now)
        _logger.warning("%s", text)
        for target in (s["targets"] if can_send else []):
            sent, reason = post_notify(cfg, {
                "kind": "telephony.staff_alert", "title": text[:120], "body": text,
                "target": target, "reference": f"pbx:watch:{check}:{what}:{int(now)}:{target}"})
            _logger.info("alert to %s: %s %s", target, "sent" if sent else "NOT sent", reason)
    if can_send and s["heartbeat_minutes"] and now - state.get("heartbeat", 0) >= s["heartbeat_minutes"] * 60:
        # receiver dead-man check: exactly these four fields
        sent, reason = post_notify(cfg, {
            "kind": "telephony.heartbeat", "title": "ok", "target": s["targets"][0],
            "reference": f"pbx-heartbeat-{int(now)}"})
        _logger.info("heartbeat: %s", reason or ("sent" if sent else "no answer"))
        if reason == "heartbeat recorded":
            state["heartbeat"] = now
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    tmp = state_file + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, state_file)
    return 0
