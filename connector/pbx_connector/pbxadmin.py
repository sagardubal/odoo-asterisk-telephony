# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""FreePBX administration for Odoo: Odoo is the master for extensions.

Served by the recording server (same LAN-only port, allowed IPs and token
``X-PBX-Connector-Token`` = [recordings] admin_token, as /c2c):

  GET  /pbx/extensions[?number=139]  all PJSIP extensions incl. secrets
  POST /pbx/extensions               {"actions": [...]} create / update /
                                     set_password / disable / enable / delete
  GET  /pbx/status                   contacts, calls, trunks, GSM registration, DND
  GET  /pbx/health                   disk, recordings, fail2ban, failed logins, backlog
  GET  /pbx/ldap-reader              the directory reader password (for Linphone setup)
  GET  /pbx/gateways                 Dinstar FXS gateways and their ports (gateway.py)
  POST /pbx/gateways/port            put a number on a gateway port / clear it
  GET  /pbx/auth-failures?since=T    failed SIP logins after epoch T, grouped

Secrets cross the LAN in plain HTTP, exactly like /c2c and the route token:
the port is bound to the LAN address and only Odoo's IP may connect. There is
no AES in the standard library; the payload is not encrypted on top. Nothing
here ever logs a secret.

Writes go through ``bin/pbx-ext.php`` (FreePBX's own Core API and its
database handle), run as root outside the service sandbox (FreePBX writes all
over /etc/asterisk). Every value is validated first and passed as JSON on
stdin, never through a shell. Several writes in a row share ONE debounced
``fwconsole reload``.

Disabling keeps the number reserved: FreePBX 17 has no disable flag, so the
SIP secret is replaced by a random one that nobody knows (registrations fail
at the next refresh) and astdb PBX/disabled/<ext> = 1 marks it. Enabling
puts Odoo's secret back.
"""

import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

from .gateway import GatewayError

_logger = logging.getLogger("pbx.pbxadmin")

NUMBER = re.compile(r"^\d{2,8}$")
# what FreePBX shows as the extension name: "Grace & Erin & Fiona",
# "Alice Example (Odoo)"; no quotes, angle brackets, ; or control chars
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,&()'/_+-]{0,49}$")
SECRET = re.compile(r"^[A-Za-z0-9]{12,64}$")
KINDS = ("pjsip", "webrtc")
ACTIONS = ("create", "update", "set_password", "disable", "enable", "delete")
RECORDING_KEYS = ("in/external", "out/external", "in/internal", "out/internal")
RECORDING_VALUES = ("force", "yes", "dontcare", "no", "never")
# AMI/CLI contact states that mean "no usable registration"
OFFLINE = {"unavail", "unavailable", "unreachable", "removed", "unknown", "created"}
SECURITY_FAILURES = ("InvalidAccountID", "ChallengeResponseFailed", "InvalidPassword",
                     "FailedACL", "AuthMethodNotAllowed")


class AdminError(Exception):
    pass


# ----------------------------------------------------------------------
# validation
# ----------------------------------------------------------------------
def validate_action(raw, cfg):
    """Return (clean action dict, "") or (None, reason). Never echoes secrets."""
    if not isinstance(raw, dict):
        return None, "not an object"
    action = str(raw.get("action") or "")
    if action not in ACTIONS:
        return None, "unknown action"
    number = str(raw.get("number") or "")
    if not NUMBER.match(number):
        return None, "bad number"
    out = {"action": action, "number": number}
    if action in ("create", "update"):
        name = str(raw.get("name") or "").strip()
        if not NAME.match(name):
            return None, "bad name (letters, digits, space . , & ( ) ' / _ + -; max 50)"
        out["name"] = name
        try:
            max_contacts = int(raw.get("max_contacts") or 0)
        except (TypeError, ValueError):
            return None, "bad max_contacts"
        if max_contacts and not 1 <= max_contacts <= 10:
            return None, "max_contacts must be 1-10"
        out["max_contacts"] = max_contacts
        # internal caller ID number: an Odoo browser phone shows
        # its person's desk number. "" = the extension's own number. Absent =
        # left as it is (older Odoo).
        if "cid_number" in raw:
            cid = str(raw.get("cid_number") or "").strip()
            if cid and not NUMBER.match(cid):
                return None, "bad cid_number (2-8 digits)"
            out["cid_number"] = cid
    if action == "create":
        kind = str(raw.get("kind") or "pjsip")
        if kind not in KINDS:
            return None, "bad kind"
        out["kind"] = kind
        out["max_contacts"] = out["max_contacts"] or (
            cfg.browser_max_contacts if kind == "webrtc" else cfg.desk_max_contacts)
    if action in ("create", "set_password", "enable"):
        secret = str(raw.get("secret") or "")
        if not SECRET.match(secret):
            return None, "bad secret (12-64 letters/digits)"
        out["secret"] = secret
    return out, ""


# sip keywords every NEW extension gets unless the ini names the keyword
# itself (2 Oct 2026: the live box runs direct_media=no everywhere, set by
# hand; media must always flow through Asterisk for recording and NAT)
FORCED_SETTINGS = {"direct_media": "no"}


def _parse_settings(text):
    """ "webrtc=yes, avpf=yes" -> {keyword: value}; anything odd is dropped."""
    out = {}
    for part in (text or "").split(","):
        key, sep, value = part.strip().partition("=")
        key, value = key.strip(), value.strip()
        if sep and re.match(r"^[a-z_]{2,30}$", key) and re.match(r"^[A-Za-z0-9_.-]{0,30}$", value):
            out[key] = value
    return out


def browser_settings(cfg):
    """[pbxadmin] browser_settings -> {keyword: value} for new WebRTC extensions."""
    return {**FORCED_SETTINGS, **_parse_settings(cfg.browser_settings)}


def desk_settings(cfg):
    """[pbxadmin] desk_settings -> {keyword: value} for new desk/softphone extensions."""
    return {**FORCED_SETTINGS, **_parse_settings(getattr(cfg, "desk_settings", ""))}


# ----------------------------------------------------------------------
# running commands
# ----------------------------------------------------------------------
def run(argv, stdin=None, timeout=120):
    """subprocess.run with an argv list (never a shell)."""
    proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


class Reloader:
    """One ``fwconsole reload`` for a burst of changes, never two at once."""

    def __init__(self, cfg, runner=run, delay=None):
        self.cfg = cfg
        self.runner = runner
        self.delay = cfg.reload_debounce if delay is None else delay
        self._lock = threading.Lock()
        self._due = None
        self._running = False
        self._thread = None
        self.reloads = 0
        self.last_result = None

    def request(self):
        with self._lock:
            self._due = time.monotonic() + self.delay
            if not self._running:
                self._running = True
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()
        return "scheduled"

    def _loop(self):
        # waits until no new request came in for `delay` seconds, reloads,
        # and goes round again if a request arrived during the reload
        while True:
            with self._lock:
                if self._due is None:
                    self._running = False
                    return
                wait = self._due - time.monotonic()
                if wait <= 0:
                    self._due = None
            if wait > 0:
                time.sleep(min(wait, 1.0))
                continue
            self.reload_now()

    def reload_now(self):
        argv = wrap(self.cfg, [self.cfg.fwconsole_bin, "reload"])
        try:
            code, _out, err = self.runner(argv, timeout=300)
        except (OSError, subprocess.SubprocessError) as e:
            code, err = 1, type(e).__name__
        self.reloads += 1
        self.last_result = {"ok": code == 0, "at": int(time.time())}
        if code:
            _logger.error("fwconsole reload failed (%s): %s", code, (err or "").strip()[-200:])
        else:
            _logger.info("fwconsole reload done")
        return code == 0

    def wait(self, timeout=10):
        t = self._thread
        if t:
            t.join(timeout)


def wrap(cfg, argv):
    """Prefix the sandbox escape (systemd-run ...) for commands that write."""
    prefix = shlex.split(cfg.admin_wrapper or "")
    return prefix + argv if prefix else argv


def helper_path(cfg):
    if cfg.ext_helper:
        return cfg.ext_helper
    here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    return os.path.join(here, "bin", "pbx-ext.php")


# ----------------------------------------------------------------------
# extensions
# ----------------------------------------------------------------------
def _log_result(result):
    """One INFO line per extension action: number, action, ok or the error
    (and a repair note). Never the secret: results do not carry it."""
    line = "ok" if result.get("ok") else f"error: {result.get('error') or 'failed'}"
    if result.get("note"):
        line += f" ({result['note']})"
    _logger.info("extension %s %s: %s", result.get("number") or "-", result.get("action") or "-", line)


class ExtensionAdmin:
    def __init__(self, cfg, runner=run, reloader=None):
        self.cfg = cfg
        self.runner = runner
        self.reloader = reloader or Reloader(cfg, runner)
        self._lock = threading.Lock()  # one batch at a time

    def _php(self, payload):
        argv = wrap(self.cfg, [self.cfg.php_bin, helper_path(self.cfg)])
        try:
            code, out, err = self.runner(argv, stdin=json.dumps(payload), timeout=120)
        except (OSError, subprocess.SubprocessError) as e:
            raise AdminError(f"helper not runnable: {type(e).__name__}") from None
        try:
            data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
        except ValueError:
            data = {}
        if code or not data.get("ok"):
            # the helper never prints secrets; stderr may hold PHP warnings
            raise AdminError(data.get("error") or (err or "helper failed").strip()[-200:])
        return data

    def _cli(self, command):
        try:
            code, out, _err = self.runner([self.cfg.asterisk_bin, "-rx", command], timeout=20)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out if code == 0 else ""

    def _astdb_put(self, family, key, value):
        self._cli(f"database put {family} {key} {value}")

    def _astdb_del(self, family, key):
        self._cli(f"database del {family} {key}")

    def disabled_numbers(self):
        return set(parse_astdb(self._cli("database show PBX/disabled"), "PBX/disabled"))

    def list(self, number=None):
        data = self._php({"op": "list"})
        disabled = self.disabled_numbers()
        out = []
        for ext in data.get("extensions", []):
            num = str(ext.get("number") or "")
            if number and num != number:
                continue
            try:
                max_contacts = int(ext.get("max_contacts") or 1)
            except (TypeError, ValueError):
                max_contacts = 1
            out.append({
                "number": num,
                "name": ext.get("name") or "",
                "tech": ext.get("tech") or "",
                "webrtc": str(ext.get("webrtc") or "").lower() == "yes",
                "max_contacts": max_contacts,
                "message_context": ext.get("message_context") or "",
                "secret": "" if num in disabled else (ext.get("secret") or ""),
                "disabled": num in disabled,
            })
        return out

    def apply(self, actions):
        """Validate everything, run the helper once, then one reload."""
        if not isinstance(actions, list) or not actions or len(actions) > 100:
            raise AdminError("actions must be a list of 1-100 items")
        clean, results = [], []
        for raw in actions:
            act, error = validate_action(raw, self.cfg)
            if not act:
                results.append({"number": str((raw or {}).get("number") or "")
                                if isinstance(raw, dict) else "",
                                "action": str(raw.get("action") or "") if isinstance(raw, dict) else "",
                                "ok": False, "error": error})
                _log_result(results[-1])
                continue
            clean.append(act)
        if not clean:
            return results, ""
        php_actions = []
        for act in clean:
            item = dict(act)
            if act["action"] == "create":
                item["message_context"] = (self.cfg.desk_message_context
                                           if act["kind"] == "pjsip" else "")
                item["sip"] = (browser_settings(self.cfg) if act["kind"] == "webrtc"
                               else desk_settings(self.cfg))
                item["recording"] = self.cfg.recording if self.cfg.recording in RECORDING_VALUES else "force"
            elif act["action"] == "disable":
                item = {"action": "set_password", "number": act["number"],
                        "secret": secrets.token_hex(20)}  # nobody knows it
            elif act["action"] == "enable":
                item = {"action": "set_password", "number": act["number"], "secret": act["secret"]}
            php_actions.append(item)
        with self._lock:
            try:
                data = self._php({"op": "apply", "actions": php_actions})
            except AdminError as e:
                for act in clean:
                    _log_result({"number": act["number"], "action": act["action"], "ok": False,
                                 "error": f"helper failed: {e}"})
                raise
            by_key = {(r.get("number"), i): r for i, r in enumerate(data.get("results", []))}
            changed = False
            for i, act in enumerate(clean):
                res = by_key.get((act["number"], i)) or {"ok": False, "error": "no result"}
                ok = bool(res.get("ok"))
                if ok:
                    changed = True
                    self._after(act)
                results.append({"number": act["number"], "action": act["action"], "ok": ok,
                                "error": "" if ok else str(res.get("error") or "failed")[:200]})
                if res.get("note"):
                    results[-1]["note"] = str(res["note"])[:200]
                if ok and "cid_number" in act:
                    # tells Odoo this connector applied the caller ID
                    results[-1]["cid_number"] = act["cid_number"]
                _log_result(results[-1])
            reload = self.reloader.request() if changed else ""
        return results, reload

    def _after(self, act):
        """astdb bits FreePBX's own API does not cover."""
        num = act["number"]
        if act["action"] == "create":
            value = self.cfg.recording if self.cfg.recording in RECORDING_VALUES else "force"
            for key in RECORDING_KEYS:
                self._astdb_put("AMPUSER", f"{num}/recording/{key}", value)
            self._astdb_del("PBX/disabled", num)
        elif act["action"] == "disable":
            self._astdb_put("PBX/disabled", num, "1")
        elif act["action"] in ("enable", "delete"):
            self._astdb_del("PBX/disabled", num)


# ----------------------------------------------------------------------
# status: asterisk -rx parsing (and AMI for user agents)
# ----------------------------------------------------------------------
def parse_contacts(text):
    """``pjsip show contacts`` -> [{aor, uri, status, rtt_ms}]."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("Contact:") or "<Aor/ContactUri" in line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        aor_uri = parts[1]
        aor, _, uri = aor_uri.partition("/")
        status = parts[3] if len(parts) >= 4 else ""
        rtt = None
        if len(parts) >= 5:
            try:
                rtt = round(float(parts[4]), 1)
                if rtt != rtt:  # nan
                    rtt = None
            except ValueError:
                rtt = None
        out.append({"aor": aor, "uri": uri, "status": status, "rtt_ms": rtt, "user_agent": ""})
    return out


def contacts_from_ami(events):
    """AMI PJSIPShowContacts ContactList events -> same shape, with user agent."""
    out = []
    for ev in events:
        if ev.get("Event") != "ContactList":
            continue
        try:
            rtt = round(int(ev.get("RoundtripUsec") or 0) / 1000.0, 1) or None
        except ValueError:
            rtt = None
        out.append({
            "aor": ev.get("Aor") or ev.get("Endpoint") or "",
            "uri": ev.get("Uri") or "",
            "status": ev.get("Status") or "",
            "rtt_ms": rtt,
            "user_agent": (ev.get("UserAgent") or "")[:80],
        })
    return out


REG_STATES = ("Registered", "Unregistered", "Rejected", "Stopped", "Failed",
              "Unknown", "Registering")


def parse_registrations(text):
    """``pjsip show registrations`` -> [{name, server, status, expires}]."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if (not line or line.startswith(("<", "=", "Objects found", "No objects"))):
            continue
        parts = line.split()
        name, _, server = parts[0].partition("/")
        status = next((p for p in parts[1:] if p in REG_STATES), "")
        if not status:
            continue
        m = re.search(r"\(exp\.\s*(\d+)s\)", line)
        out.append({"name": name, "server": server, "status": status,
                    "expires": int(m.group(1)) if m else None})
    return out


_CHAN_EP = re.compile(r"^(?:PJSIP|SIP)/([^-/]+)-[0-9a-f]+$", re.IGNORECASE)


def parse_channels_concise(text):
    """``core show channels concise`` (14 fields, "!" separated)."""
    out = []
    for line in (text or "").splitlines():
        parts = line.strip().split("!")
        if len(parts) < 14:
            continue
        head, tail = parts[:6], parts[-7:]
        data = "!".join(parts[6:-7])
        channel, context, exten, _prio, state, app = head
        cid, _acct, _peer, _ama, duration, bridge, uniqueid = tail
        m = _CHAN_EP.match(channel)
        try:
            duration = int(duration or 0)
        except ValueError:
            duration = 0
        out.append({"channel": channel, "endpoint": m.group(1) if m else "",
                    "context": context, "exten": exten, "state": state, "application": app,
                    "data": data[:120], "caller": cid, "duration": duration,
                    "bridge": bridge, "uniqueid": uniqueid})
    return out


def calls_by_endpoint(channels, trunks=()):
    """Who is on a call with whom: one entry per extension channel."""
    by_bridge = {}
    for ch in channels:
        if ch["bridge"]:
            by_bridge.setdefault(ch["bridge"], []).append(ch)
    trunk_names = {t.lower() for t in trunks}
    calls = []
    for ch in channels:
        ep = ch["endpoint"]
        if not ep or ep.lower() in trunk_names or not ep.isdigit():
            continue
        peers = [p for p in by_bridge.get(ch["bridge"], []) if p is not ch] if ch["bridge"] else []
        peer = ""
        for p in peers:
            if p["endpoint"].isdigit():
                peer = p["endpoint"]
                break
        if not peer:
            if ch["caller"] and ch["caller"] != ep:
                peer = ch["caller"]
            elif re.match(r"^\+?\d{2,15}$", ch["exten"] or ""):
                peer = ch["exten"]
            elif peers:
                peer = peers[0]["caller"]
        calls.append({"endpoint": ep, "peer": peer, "state": ch["state"],
                      "duration": ch["duration"], "talking": bool(ch["bridge"]) and ch["state"] == "Up",
                      "channel": ch["channel"]})
    return calls


def parse_astdb(text, family):
    """``database show <family>`` -> {key: value}; '/DND/139 : YES' -> {'139': 'YES'}."""
    out = {}
    prefix = f"/{family}/"
    for line in (text or "").splitlines():
        key, sep, value = line.partition(":")
        key = key.strip()
        if sep and key.startswith(prefix):
            out[key[len(prefix):]] = value.strip()
    return out


class StatusReader:
    def __init__(self, cfg, runner=run, ami_factory=None):
        self.cfg = cfg
        self.runner = runner
        self.ami_factory = ami_factory

    def _cli(self, command):
        try:
            code, out, _ = self.runner([self.cfg.asterisk_bin, "-rx", command], timeout=15)
        except (OSError, subprocess.SubprocessError) as e:
            raise AdminError(f"asterisk not reachable: {type(e).__name__}") from None
        if code:
            raise AdminError("asterisk -rx failed (is Asterisk running?)")
        return out

    def _contacts(self):
        if self.ami_factory and self.cfg.ami_user:
            try:
                with self.ami_factory() as ami:
                    resp, events = ami.action("PJSIPShowContacts")
                return contacts_from_ami(events)
            except Exception as e:  # fall back to the CLI (no user agents)
                _logger.warning("AMI contacts failed: %s", type(e).__name__)
        return parse_contacts(self._cli("pjsip show contacts"))

    def status(self):
        contacts = self._contacts()
        registrations = parse_registrations(self._cli("pjsip show registrations"))
        channels = parse_channels_concise(self._cli("core show channels concise"))
        dnd = parse_astdb(self._cli("database show DND"), "DND")
        trunks = []
        for name in self.cfg.status_trunks:
            mine = [c for c in contacts if c["aor"].lower() == name.lower()]
            up = [c for c in mine if c["status"].lower() not in OFFLINE]
            trunks.append({"name": name,
                           "status": "up" if up else ("down" if mine else "unknown"),
                           "rtt_ms": up[0]["rtt_ms"] if up else None})
        gsm = next((r for r in registrations if r["name"] == self.cfg.gsm_registration), None)
        endpoints = {}
        trunk_names = {t.lower() for t in self.cfg.status_trunks}
        for c in contacts:
            if c["aor"].lower() in trunk_names:
                continue
            e = endpoints.setdefault(c["aor"], {"number": c["aor"], "contacts": 0,
                                                "online": False, "user_agents": [], "rtt_ms": None})
            if c["status"].lower() not in OFFLINE:
                e["contacts"] += 1
                e["online"] = True
                if c["rtt_ms"] is not None:
                    e["rtt_ms"] = c["rtt_ms"]
            if c["user_agent"] and c["user_agent"] not in e["user_agents"]:
                e["user_agents"].append(c["user_agent"])
        return {
            "ok": True,
            "time": int(time.time()),
            "endpoints": sorted(endpoints.values(), key=lambda e: e["number"]),
            "calls": calls_by_endpoint(channels, self.cfg.status_trunks),
            "trunks": trunks,
            "registrations": registrations,
            "gsm": {"name": self.cfg.gsm_registration,
                    "status": gsm["status"] if gsm else "missing",
                    "registered": bool(gsm and gsm["status"] == "Registered")},
            "dnd": sorted(k for k, v in dnd.items() if v.upper() in ("YES", "1", "ON")),
        }


# ----------------------------------------------------------------------
# health
# ----------------------------------------------------------------------
def dir_size(path, limit_files=500000):
    total = 0
    seen = 0
    stack = [path]
    while stack and seen < limit_files:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    seen += 1
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def parse_fail2ban_jails(text):
    m = re.search(r"Jail list:\s*(.*)", text or "")
    if not m:
        return []
    return [j.strip() for j in m.group(1).split(",") if j.strip()]


def parse_fail2ban_jail(text):
    def num(label):
        m = re.search(rf"{label}:\s*(\d+)", text or "")
        return int(m.group(1)) if m else 0

    m = re.search(r"Banned IP list:\s*(.*)$", text or "", re.MULTILINE)
    ips = [ip for ip in (m.group(1).split() if m else []) if re.match(r"^[0-9a-fA-F:.]{3,45}$", ip)]
    return {"banned": num("Currently banned"), "total_banned": num("Total banned"),
            "failed": num("Currently failed"), "ips": ips[:200]}


_SEC_TS = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def count_failed_auth(text, now=None, minutes=15):
    """Asterisk security log lines (res_security_log) in the last N minutes."""
    now = now or datetime.now()
    since = now - timedelta(minutes=minutes)
    count = 0
    for line in (text or "").splitlines():
        if "SecurityEvent=" not in line or not any(f'"{ev}"' in line for ev in SECURITY_FAILURES):
            continue
        m = _SEC_TS.match(line)
        if not m:
            continue
        try:
            when = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if since <= when <= now + timedelta(minutes=1):
            count += 1
    return count


_SEC_FIELD = re.compile(r'(\w+)="([^"]*)"')
_SEC_ADDR = re.compile(r"^IPV[46]/(\w+)/([0-9a-fA-F:.]+)/(\d+)$")


def _event_epoch(tv):
    """EventTV "2026-10-09T18:41:11.764+0530" -> epoch seconds (None if bad)."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?([+-])(\d{2}):?(\d{2})$", tv or "")
    if not m:
        return None
    try:
        when = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    offset = timedelta(hours=int(m.group(3)), minutes=int(m.group(4)))
    utc = when - offset if m.group(2) == "+" else when + offset
    return utc.replace(tzinfo=timezone.utc).timestamp()


def auth_failures(text, since, limit=500):
    """Failed SIP logins after epoch ``since``, grouped by (address, account,
    event, transport): count, first, last (epoch seconds), so Odoo can show WHO fails, not just how many."""
    rows = {}
    newest = since
    for line in (text or "").splitlines():
        if "SecurityEvent=" not in line or not any(f'"{ev}"' in line for ev in SECURITY_FAILURES):
            continue
        f = dict(_SEC_FIELD.findall(line))
        epoch = _event_epoch(f.get("EventTV", ""))
        if epoch is None:
            continue
        if epoch <= since:
            continue
        addr = _SEC_ADDR.match(f.get("RemoteAddress", ""))
        ip, transport = (addr.group(2), addr.group(1).lower()) if addr else ("", "")
        key = (ip, f.get("AccountID", "")[:80], f.get("SecurityEvent", ""), transport)
        row = rows.get(key)
        if not row:
            if len(rows) >= limit:
                continue
            row = rows[key] = {"ip": ip, "account": key[1], "event": key[2], "transport": transport,
                               "service": f.get("Service", ""), "count": 0,
                               "first": epoch, "last": epoch}
        row["count"] += 1
        row["first"] = min(row["first"], epoch)
        row["last"] = max(row["last"], epoch)
        newest = max(newest, epoch)
    return sorted(rows.values(), key=lambda r: -r["count"]), newest


def tail(path, max_bytes=4 * 1024 * 1024):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(size - max_bytes, 0))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


class HealthReader:
    RECORDINGS_TTL = 600  # walking 20 GB of recordings: at most every 10 min

    def __init__(self, cfg, runner=run, stats=None):
        self.cfg = cfg
        self.runner = runner
        self.stats = stats if stats is not None else {}
        self._rec = (0.0, None)

    def _recordings(self):
        at, size = self._rec
        if size is None or time.time() - at > self.RECORDINGS_TTL:
            size = dir_size(self.cfg.monitor_dir)
            self._rec = (time.time(), size)
        return size

    def _fail2ban(self):
        if not shutil.which(self.cfg.fail2ban_bin) and not os.path.exists(self.cfg.fail2ban_bin):
            return {"available": False, "jails": {}, "banned_total": 0}
        jails = {}
        try:
            code, out, _ = self.runner([self.cfg.fail2ban_bin, "status"], timeout=10)
            for jail in parse_fail2ban_jails(out if code == 0 else ""):
                if not re.match(r"^[\w.-]{1,40}$", jail):
                    continue
                code, out, _ = self.runner([self.cfg.fail2ban_bin, "status", jail], timeout=10)
                if code == 0:
                    jails[jail] = parse_fail2ban_jail(out)
        except (OSError, subprocess.SubprocessError):
            return {"available": False, "jails": {}, "banned_total": 0}
        return {"available": True, "jails": jails,
                "banned_total": sum(j["banned"] for j in jails.values())}

    def health(self):
        try:
            st = os.statvfs(self.cfg.spool_path)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            disk = {"path": self.cfg.spool_path, "total_bytes": total, "free_bytes": free,
                    "free_pct": round(100.0 * free / total, 1) if total else None}
        except OSError:
            disk = {"path": self.cfg.spool_path, "total_bytes": None, "free_bytes": None,
                    "free_pct": None}
        outbox = os.path.join(self.cfg.state_dir, "outbox")
        dead = os.path.join(self.cfg.state_dir, "dead")

        def count(path):
            try:
                return len([f for f in os.listdir(path) if f.endswith(".json")])
            except OSError:
                return 0

        now = time.time()
        last_poll = self.stats.get("cdr_last_poll")
        return {
            "ok": True,
            "time": int(now),
            "disk": disk,
            "recordings_bytes": self._recordings(),
            "fail2ban": self._fail2ban(),
            "failed_auth_15m": count_failed_auth(tail(self.cfg.security_log)),
            "connector": {
                "outbox": count(outbox),
                "dead": count(dead),
                "cdr_enabled": self.cfg.cdr_enabled,
                "cdr_last_poll_age": int(now - last_poll) if last_poll else None,
                "cdr_last_error": self.stats.get("cdr_last_error") or "",
                "uptime": int(now - self.stats["started"]) if self.stats.get("started") else None,
            },
        }


# ----------------------------------------------------------------------
# Ring modes: where a person's calls ring
# ----------------------------------------------------------------------
RING_MODES = ("office", "away", "mobile", "dnd")
AWAY_PREFIX = "88"  # CF target: 88<desk> = [away] (extensions_custom.conf)
RING_DEVICES = re.compile(r"^Local/\d{2,8}@ring-device/n(&Local/\d{2,8}@ring-device/n){0,5}$")
DEFAULT_MOBILE_RX = re.compile(r"^[1-9]\d{7,14}$")  # any E.164 number, no "+"


def ringmode_commands(item, mobile_rx=DEFAULT_MOBILE_RX):
    """One person's number + mode -> the asterisk CLI commands that set it.

    office: FreePBX call forward (CF) and DND off.
    away / mobile: CF/<n> = 88<n>, so every call to the number (colleagues,
      Odoo routing through from-internal, ring groups that follow CF) goes to
      [away], which reads PBX/ringmode/<n> and PBX/away/<n>
      ("devices|mobile"): away rings the Odoo / app devices for 20 s, then
      the mobile; mobile goes straight to the mobile.
    dnd: FreePBX DND (DND/<n> = YES, BLF busy), callers get voicemail.
    Raises ValueError on anything that does not validate."""
    number = str(item.get("number") or "").strip()
    mode = str(item.get("mode") or "").strip()
    devices = str(item.get("devices") or "").strip()
    mobile = str(item.get("mobile") or "").strip()
    if not NUMBER.match(number):
        raise ValueError("bad number")
    if mode not in RING_MODES:
        raise ValueError("bad mode")
    if devices and not RING_DEVICES.match(devices):
        raise ValueError("bad devices")
    if mobile and not mobile_rx.match(mobile):
        raise ValueError("bad mobile")
    if mode == "mobile" and not mobile:
        raise ValueError("mobile mode needs a mobile number")
    if mode == "away" and not (devices or mobile):
        raise ValueError("away mode needs Odoo / app devices or a mobile")
    cmds = []
    if mode in ("office", "dnd"):
        cmds += [f"database del CF {number}", f"database del PBX/away {number}"]
    if mode == "dnd":
        cmds += [f"database put DND {number} YES", f"devstate change Custom:DND{number} BUSY"]
    else:
        cmds += [f"database del DND {number}", f"devstate change Custom:DND{number} NOT_INUSE"]
    if mode in ("away", "mobile"):
        cmds += [f"database put PBX/away {number} {devices}|{mobile}",
                 f"database put CF {number} {AWAY_PREFIX}{number}"]
    if mode == "office":
        cmds.append(f"database del PBX/ringmode {number}")
    else:
        cmds.append(f"database put PBX/ringmode {number} {mode}")
    return number, mode, cmds


class RingModes:
    def __init__(self, cfg, runner=run):
        self.cfg = cfg
        self.runner = runner

    def _cli(self, command):
        try:
            code, out, _err = self.runner([self.cfg.asterisk_bin, "-rx", command], timeout=20)
        except (OSError, subprocess.SubprocessError):
            return False, ""
        return code == 0, out

    def apply(self, items):
        if not isinstance(items, list) or not items or len(items) > 50:
            return {"ok": False, "error": "items: a list of 1-50 entries", "results": []}
        results = []
        for item in items:
            try:
                number, mode, cmds = ringmode_commands(item if isinstance(item, dict) else {},
                                                       self.cfg.rx("forward_number_regex"))
            except ValueError as e:
                results.append({"ok": False, "number": str((item or {}).get("number", ""))[:8]
                                if isinstance(item, dict) else "", "error": str(e)})
                continue
            ok = all(self._cli(c)[0] for c in cmds)
            results.append({"ok": ok, "number": number, "mode": mode})
            _logger.info("ring mode %s -> %s%s", number, mode, "" if ok else " (FAILED)")
        return {"ok": all(r["ok"] for r in results), "results": results}

    def current(self):
        """{number: mode} for everyone not in 'office'."""
        ok, out = self._cli("database show PBX/ringmode")
        return parse_astdb(out, "PBX/ringmode") if ok else {}


# ----------------------------------------------------------------------
# Listen in: ring a manager's phone and connect
# it to a live call with ChanSpy ([call-spy] in extensions_custom.conf)
# ----------------------------------------------------------------------
SPY_MODES = {"listen": "qE", "whisper": "qEw", "join": "qEB"}
SPY_CHANNEL = re.compile(r"^PJSIP/[0-9]{2,8}-[0-9a-f]{8}$")


def spy_request(body):
    """Validate a /pbx/spy body -> (channel, listener, mode, label); ValueError."""
    body = body if isinstance(body, dict) else {}
    channel = str(body.get("channel") or "").strip()
    listener = str(body.get("listener") or "").strip()
    mode = str(body.get("mode") or "listen").strip()
    label = re.sub(r"[^A-Za-z0-9 ._-]", "", str(body.get("label") or ""))[:30]
    if not SPY_CHANNEL.match(channel):
        raise ValueError("bad channel")
    if not NUMBER.match(listener):
        raise ValueError("bad listener")
    if mode not in SPY_MODES:
        raise ValueError("bad mode")
    if channel.split("/", 1)[1].split("-", 1)[0] == listener:
        raise ValueError("cannot listen to your own call")
    return channel, listener, mode, label


class Spy:
    def __init__(self, cfg, runner=run, ami_factory=None):
        self.cfg = cfg
        self.runner = runner
        self.ami_factory = ami_factory

    def live_channels(self):
        try:
            code, out, _err = self.runner([self.cfg.asterisk_bin, "-rx", "core show channels concise"],
                                          timeout=20)
        except (OSError, subprocess.SubprocessError):
            return set()
        return {c["channel"] for c in parse_channels_concise(out)} if code == 0 else set()

    def start(self, body):
        try:
            channel, listener, mode, label = spy_request(body)
        except ValueError as e:
            return 400, {"ok": False, "error": str(e)}
        if channel not in self.live_channels():
            return 409, {"ok": False, "error": "that call has ended"}
        if not (self.ami_factory and self.cfg.ami_user):
            return 503, {"ok": False, "error": "AMI not configured ([ami])"}
        ext = channel.split("/", 1)[1].split("-", 1)[0]
        try:
            with self.ami_factory() as ami:
                ami.originate_async(
                    f"Local/{listener}@ring-device/n", "call-spy", "s",
                    f'"{mode.title()} {label or ext}" <{ext}>', 30000,
                    {"DP_SPY_CHAN": channel, "DP_SPY_OPTS": SPY_MODES[mode]})
        except Exception as e:  # noqa: BLE001 - AMI errors are reported to Odoo
            return 502, {"ok": False, "error": f"originate failed: {str(e)[:120]}"}
        _logger.warning("listen-in: %s on %s rings %s", mode, channel, listener)
        return 200, {"ok": True, "channel": channel, "listener": listener, "mode": mode}


# ----------------------------------------------------------------------
# HTTP dispatch (called by the recording server after the token check)
# ----------------------------------------------------------------------
class PbxServices:
    def __init__(self, cfg, runner=run, ami_factory=None, stats=None):
        self.cfg = cfg
        self.extensions = ExtensionAdmin(cfg, runner) if cfg.pbxadmin_enabled else None
        self.status_reader = StatusReader(cfg, runner, ami_factory)
        self.health_reader = HealthReader(cfg, runner, stats)
        self.ringmodes = RingModes(cfg, runner)
        self.spy = Spy(cfg, runner, ami_factory)
        from .gateway import GatewayService, from_config
        self.gateways = GatewayService(from_config(cfg.gateways), self._secret_for)

    def _secret_for(self, number):
        if not self.extensions:
            return ""
        rows = self.extensions.list(number)
        return rows[0]["secret"] if rows and not rows[0]["disabled"] else ""

    def handle(self, method, path, query, body):
        """Return (http status, json dict)."""
        try:
            if path == "/pbx/extensions":
                if not self.extensions:
                    return 503, {"ok": False, "error": "pbx admin not enabled ([pbxadmin] enabled)"}
                if method == "GET":
                    number = (query.get("number") or "").strip()
                    if number and not NUMBER.match(number):
                        return 400, {"ok": False, "error": "bad number"}
                    return 200, {"ok": True, "extensions": self.extensions.list(number or None)}
                if not isinstance(body, dict):
                    return 400, {"ok": False, "error": "bad json"}
                results, reload = self.extensions.apply(body.get("actions"))
                return 200, {"ok": all(r["ok"] for r in results), "results": results,
                             "reload": reload}
            if path == "/pbx/spy":
                if method != "POST":
                    return 405, {"ok": False, "error": "method not allowed"}
                return self.spy.start(body)
            if path == "/pbx/ringmode":
                if method == "GET":
                    return 200, {"ok": True, "modes": self.ringmodes.current()}
                if method != "POST":
                    return 405, {"ok": False, "error": "method not allowed"}
                if not isinstance(body, dict):
                    return 400, {"ok": False, "error": "bad json"}
                res = self.ringmodes.apply(body.get("items"))
                return (200 if res["results"] else 400), res
            if path == "/pbx/gateways/port":
                if method != "POST":
                    return 405, {"ok": False, "error": "method not allowed"}
                if not self.extensions:
                    return 503, {"ok": False, "error": "pbx admin not enabled ([pbxadmin] enabled)"}
                return 200, self.gateways.set_port(body)
            if method != "GET":
                return 405, {"ok": False, "error": "method not allowed"}
            if path == "/pbx/auth-failures":
                try:
                    since = float(query.get("since") or 0)
                except ValueError:
                    return 400, {"ok": False, "error": "bad since"}
                now = time.time()
                since = max(since, now - 86400)  # at most a day back
                rows, newest = auth_failures(tail(self.cfg.security_log), since)
                f2b = self.health_reader._fail2ban()
                banned = sorted({ip for j in f2b.get("jails", {}).values() for ip in j.get("ips", [])})
                return 200, {"ok": True, "now": now, "until": newest, "rows": rows,
                             "banned": banned}
            if path == "/pbx/gateways":
                return 200, {"ok": True, "gateways": self.gateways.list()}
            if path == "/pbx/status":
                return 200, self.status_reader.status()
            if path == "/pbx/health":
                return 200, self.health_reader.health()
            if path == "/pbx/ldap-reader":
                password = read_ldap_password(self.cfg.ldap_reader_file)
                if not password:
                    return 404, {"ok": False, "error": "no reader password file"}
                _logger.info("LDAP reader password handed to Odoo")
                return 200, {"ok": True, "password": password}
        except AdminError as e:
            return 502, {"ok": False, "error": str(e)[:200]}
        except GatewayError as e:
            return 502, {"ok": False, "error": str(e)[:200]}
        return 404, {"ok": False, "error": "not found"}


# ----------------------------------------------------------------------
# LDAP reader password
# ----------------------------------------------------------------------
def read_ldap_password(path):
    """/root/pbx-ldap-reader.txt: a bare password line, or `password: X` /
    `password = X` among other lines. Returns "" if nothing usable."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh.read().splitlines()]
    except OSError:
        return ""
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    for ln in lines:
        m = re.match(r"^(?:password|passwd|pw)\s*[:=]\s*(.+)$", ln, re.IGNORECASE)
        if m:
            return m.group(1).strip().strip("'\"")
    keyed = [ln for ln in lines if re.match(r"^[\w .-]+\s*[:=]", ln)]
    if len(lines) == 1 and not keyed:
        return lines[0]
    bare = [ln for ln in lines if ln not in keyed]
    return bare[0] if len(bare) == 1 else ""
