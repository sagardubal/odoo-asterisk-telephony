# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Plain AGI handlers (Asterisk spawns one process per call).

pbx-route.agi <caller> <did>
    Asks Odoo /route (<= route_timeout_ms). ALWAYS sets:
      DP_TARGET_TYPE   user | team | voicemail
      DP_EXTENSION     desk extension (user) or queue number (team)
      DP_QUEUE         overflow queue for a user target (may be empty)
      DP_RING          seconds to ring the owner
      DP_FORWARD       0XXXXXXXXXX (dial via the outbound trunk) or empty
      DP_OWNER_NAME    ASCII owner name (whisper / logs)
      DP_OWNER_ID      Odoo user id or 0
      DP_TARGETS       exact devices to ring ("&"-joined Dial targets) or
                         empty = ring DP_EXTENSION through Follow Me (user)
                         or the queue DP_EXTENSION (team)
      DP_RING1         seconds for DP_TARGETS (stage 1; = DP_RING
                         unless Odoo staged the call)
      DP_TARGETS2      stage 2: devices rung after stage 1 was not
                         answered (secondary devices), or empty
      DP_RING2         seconds for DP_TARGETS2 (0 when there is none)
      DP_VM_BOX        voicemail box for [vm-fallback] (connector ini)
      DP_ROUTE_REASON  affinity | did_dedicated | did_shared | default | error |
                         connector_error
    Any failure -> team target on the configured default queue.

    Staged ringing (primary device first, then the secondary devices) is
    asked for with ``stages=2``. An Odoo that does not know it ignores the
    parameter and sends no ring_targets2 / ring_seconds1 / ring_seconds2:
    DP_RING1 is then DP_RING and DP_TARGETS2 is empty, i.e. exactly
    the old one-stage behaviour.

pbx-outcid.agi <ampuser>
    Asks Odoo /outbound_cid for the caller's desk extension and sets
    DP_CID (formatted per cid_format) or leaves it empty on any failure,
    so FreePBX's route/trunk caller ID applies.
"""

import re
import sys
import os
import unicodedata

from .extmap import desk_extension, dial_digits, format_cid
from .odoo import OdooClient, OdooError


class AGI:
    def __init__(self, stdin=None, stdout=None):
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.env = {}
        while True:
            line = self.stdin.readline()
            if not line or not line.strip():
                break
            key, _, value = line.partition(":")
            self.env[key.strip()] = value.strip()

    def arg(self, n):
        return self.env.get(f"agi_arg_{n}", "")

    def command(self, cmd):
        self.stdout.write(cmd + "\n")
        self.stdout.flush()
        return self.stdin.readline().strip()

    def set_var(self, name, value):
        # One AGI line: no newlines; quotes and backslashes are escaped
        # (res_agi un-escapes them inside a quoted argument).
        value = str(value if value is not None else "")
        value = value.replace("\r", " ").replace("\n", " / ")
        value = value.replace("\\", "\\\\").replace('"', '\\"')
        return self.command(f'SET VARIABLE {name} "{value}"')

    def verbose(self, msg, level=3):
        msg = str(msg).replace('"', "'")
        return self.command(f'VERBOSE "{msg}" {level}')


_TARGET = re.compile(r"^[A-Za-z0-9/@_.\-]+$")


def safe_targets(value):
    """Only well-formed Dial targets; anything odd -> '' (Follow Me)."""
    parts = [p for p in str(value or "").split("&") if p]
    # 20: a whole team's devices can be one stage
    if parts and all(_TARGET.match(p) for p in parts) and len(parts) <= 20:
        return "&".join(parts)
    return ""


def _seconds(value, default, low=1, high=300):
    """Ring time from Odoo, clamped; anything odd -> default."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(n, low), high)


def ascii_name(name):
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9 .'-]", "", text)[:40]


def _digits(value):
    """An extension or queue number goes into the dialplan: digits only, else dropped."""
    value = str(value or "")
    return value if re.fullmatch(r"\d{1,8}", value) else ""


def route(agi, cfg, client=None):
    caller, did = agi.arg(1), agi.arg(2)
    client = client or OdooClient(cfg)
    fallback = {
        "DP_TARGET_TYPE": "team" if cfg.default_queue else "voicemail",
        "DP_EXTENSION": cfg.default_queue,
        "DP_QUEUE": cfg.default_queue,
        "DP_RING": 20,
        "DP_FORWARD": "",
        "DP_OWNER_NAME": "",
        "DP_OWNER_ID": 0,
        "DP_ROUTE_REASON": "connector_error",
        "DP_VM_BOX": cfg.voicemail_box,
        "DP_TARGETS": "",
        "DP_RING1": 20,
        "DP_TARGETS2": "",
        "DP_RING2": 0,
        "DP_RECORD": "yes" if cfg.record_owner_leg else "no",
        "DP_VM_MSG": "",
    }
    out = dict(fallback)
    try:
        data = client.route(caller, did)
        target = data.get("target_type")
        if target not in ("user", "team", "voicemail"):
            raise OdooError("bad answer")
        forward = data.get("forward_mobile") or ""
        ring = int(data.get("ring_seconds") or 20)
        targets2 = safe_targets(data.get("ring_targets2"))
        out.update(
            {
                "DP_TARGET_TYPE": target,
                "DP_EXTENSION": _digits(data.get("extension")),
                "DP_QUEUE": _digits(data.get("fallback_queue")) or cfg.default_queue,
                "DP_RING": ring,
                "DP_FORWARD": dial_digits(forward, cfg.default_country_code),
                "DP_OWNER_NAME": ascii_name(data.get("owner_name")),
                "DP_OWNER_ID": int(data.get("owner_user_id") or 0),
                "DP_ROUTE_REASON": data.get("reason") or "",
                "DP_TARGETS": safe_targets(data.get("ring_targets")),
                "DP_RING1": _seconds(data.get("ring_seconds1"), ring),
                "DP_TARGETS2": targets2,
                "DP_RING2": _seconds(data.get("ring_seconds2"), 15) if targets2 else 0,
            }
        )
        # Odoo's message for the voicemail greeting (after hours), only
        # a voice file the connector made and that is on disk
        vm_sound = str(data.get("vm_sound") or "")
        if re.fullmatch(r"tts/[0-9a-f]{16}", vm_sound) and os.path.exists(
                os.path.join(os.path.dirname(cfg.c2c_tts_dir.rstrip("/")), vm_sound + ".wav")):
            out["DP_VM_MSG"] = vm_sound
        if not out["DP_TARGETS"]:
            # stage 2 only ever follows explicit stage-1 devices
            out["DP_TARGETS2"], out["DP_RING2"] = "", 0
        if target != "voicemail" and not (out["DP_EXTENSION"] or out["DP_TARGETS"]):
            raise OdooError("no extension")
    except (OdooError, ValueError, TypeError) as e:
        out = dict(fallback)
        agi.verbose(f"PBX route fallback: {e}", 1)
    for name, value in out.items():
        agi.set_var(name, value)
    return out


def outbound_cid(agi, cfg, client=None):
    raw = (agi.arg(1) or "").strip()
    ext = desk_extension(raw, cfg)
    client = client or OdooClient(cfg)
    cid = ""
    try:
        data = client.outbound_cid(ext, endpoint=raw)
        cid = format_cid(data.get("caller_id") or "", cfg.cid_format, cfg.default_country_code)
    except (OdooError, ValueError, TypeError) as e:
        agi.verbose(f"PBX outbound CID skipped: {e}", 1)
    agi.set_var("DP_CID", cid)
    return cid
