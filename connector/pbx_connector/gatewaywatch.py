# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Gateway watchdog.

The gateway at 10.0.9.2 kept its IP (ping fine) while its SIP side stopped
answering, so every analog phone on it went silent until someone rebooted
it. Run every minute (systemd timer pbx-gateway-watch.timer):

- per gateway: phones registered from its IP and answering the PBX's
  qualify ("Avail"), and a ping;
- ``down_checks`` bad minutes in a row (no phone answering) -> if the box
  pings: restart it through its web UI (at most once per
  ``reboot_cooldown_minutes``), else nothing to restart; either way one
  notification through the webhook (target key in
  [gatewaywatch] target);
- when phones answer again: one "back" alert;
- a gateway is only watched once a phone on it has answered, so a
  new or not-yet-cabled unit stays quiet.

[gatewaywatch] in /etc/pbx-connector.ini:
    enabled = yes
    auto_reboot = yes
    target = gateway-alerts        ; target key (the receiver maps it to recipients)
    down_checks = 3
    reboot_cooldown_minutes = 30
Alerts are always written to the journal; the webhook needs [notify] url + secret.
"""

import configparser
import json
import logging
import os
import re
import subprocess
import time

_logger = logging.getLogger("pbx.gatewaywatch")

STATE_FILE = "/var/lib/pbx-connector/gateway-watch.json"
CONTACT = re.compile(r"Contact:\s+\S+/sip:[^@\s]+@(\d+\.\d+\.\d+\.\d+):\d+\S*\s+\S+\s+(\w+)")


def watch_settings(path):
    c = configparser.ConfigParser(interpolation=None)
    c.read(path)
    s = c["gatewaywatch"] if c.has_section("gatewaywatch") else {}

    def flag(key, default):
        return str(s.get(key, default)).strip().lower() in ("1", "yes", "true", "on")

    return {
        "enabled": flag("enabled", "no"),
        "auto_reboot": flag("auto_reboot", "no"),
        "target": str(s.get("target", "")).strip(),
        "down_checks": max(int(s.get("down_checks", 3) or 3), 2),
        "cooldown": max(int(s.get("reboot_cooldown_minutes", 30) or 30), 10) * 60,
    }


def count_contacts(text, host):
    """(registered, answering) contacts from ``pjsip show contacts`` for one IP."""
    total = avail = 0
    for ip, status in CONTACT.findall(text or ""):
        if ip == host:
            total += 1
            avail += status == "Avail"
    return total, avail


def decide(st, total, avail, ping_ok, now, settings):
    """Pure decision for one gateway. ``st`` is its saved state (dict, may be
    empty). Returns (new state, list of actions): ("reboot",),
    ("alert", title, body)."""
    st = dict(st or {})
    actions = []
    bad = avail == 0
    # A new gateway (no saved state) is not watched until a phone on it has
    # answered once: an unplugged box or one with no phones yet must not
    # alert or be restarted every half hour (unit 3, 30 Oct 2026). States
    # saved by older versions have no "seen" key and count as seen.
    seen = st.get("seen") or (bool(st) and not st.get("waiting"))
    if bad and not seen:
        return {"waiting": True}, actions
    if not bad:
        if st.get("alerted"):
            actions.append(("alert", "back", f"{avail} of {total} phones answering again"))
        return {"bad": 0, "alerted": False, "seen": True, "last_reboot": st.get("last_reboot", 0)}, actions
    st["seen"] = True
    st["bad"] = st.get("bad", 0) + 1
    if st["bad"] < settings["down_checks"] or st.get("alerted"):
        return st, actions
    minutes = st["bad"]
    if not ping_ok:
        actions.append(("alert", "down", f"no phone answering for {minutes} min and the box does not ping "
                        "(power / cable?) - not restarted"))
    elif settings["auto_reboot"] and (not st.get("last_reboot")
                                      or now - st["last_reboot"] >= settings["cooldown"]):
        actions.append(("reboot",))
        actions.append(("alert", "restarted", f"no phone answering for {minutes} min ({total} registered, "
                        "box pings) - restarted it automatically"))
        st["last_reboot"] = now
    else:
        why = "auto restart off" if not settings["auto_reboot"] else "restarted less than " \
            f"{settings['cooldown'] // 60} min ago"
        actions.append(("alert", "down", f"no phone answering for {minutes} min (box pings; {why})"))
    st["alerted"] = True
    return st, actions


def _ping(host):
    try:
        return subprocess.run(["ping", "-c", "2", "-W", "1", host], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _contacts(asterisk_bin):
    try:
        return subprocess.run([asterisk_bin, "-rx", "pjsip show contacts"], capture_output=True,
                              text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def reboot(gw):
    """POST the web UI's Device Restart (Restart.htm -> /goform/EiaRestart)."""
    with gw._lock:
        ok, loc = gw._post("/goform/EiaRestart", {"reboot": "Restart"}, "Restart.htm")
    return ok or "SetFail" not in (loc or "")


def run(cfg_path="/etc/pbx-connector.ini", state_file=STATE_FILE, now=None):
    from .config import load
    from .dialcode import post_notify
    from .gateway import from_config

    settings = watch_settings(cfg_path)
    if not settings["enabled"]:
        return 0
    cfg = load(cfg_path)
    gateways = from_config(cfg.gateways)
    text = _contacts(cfg.asterisk_bin)
    if text is None:
        _logger.warning("gateway watch: asterisk not answering, skipped")
        return 1
    try:
        with open(state_file) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    now = now or time.time()
    for key, gw in sorted(gateways.items()):
        total, avail = count_contacts(text, gw.host)
        ping_ok = _ping(gw.host)
        state[key], actions = decide(state.get(key), total, avail, ping_ok, now, settings)
        for action in actions:
            if action[0] == "reboot":
                try:
                    done = reboot(gw)
                except Exception as e:  # noqa: BLE001 - the alert says what happened
                    done = False
                    _logger.error("gateway %s (%s): restart failed: %s", key, gw.host, e)
                _logger.warning("gateway %s (%s): restart %s", key, gw.host, "sent" if done else "FAILED")
                continue
            _kind, what, body = action
            title = f"Phone gateway {gw.host} {what}"
            _logger.warning("%s: %s", title, body)
            if settings["target"] and cfg.notify_url and cfg.notify_secret:
                sent, reason = post_notify(cfg, {
                    "kind": "telephony.staff_alert", "title": title[:120],
                    "body": f"{title}: {body}. Analog desk phones on it are affected.",
                    "target": settings["target"],
                    "reference": f"pbx:gateway:{key}:{what}:{int(now)}",
                })
                _logger.info("alert to %s: %s %s", settings["target"], "sent" if sent else "NOT sent", reason)
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    tmp = state_file + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, state_file)
    return 0
