# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Dial codes: a short number dialled on any office phone sends a fixed
notification to staff through a signed webhook ([notify] url + secret).

pbx-dialcode.agi <code> <caller ext> <caller name> <uniqueid>
    Looks the code up in [dialcodes], checks the caller may use it, fills
    the message template and posts it to the notification webhook (kind
    telephony.staff_alert). ALWAYS sets
      DP_DC_RESULT  sent | denied | unknown | failed
    and the dialplan plays a tone for it.

Webhook contract: POST <notify url> with
    X-PBX-Timestamp: <unix seconds>
    X-PBX-Signature: sha256=HMAC-SHA256(secret, "<ts>.<raw body>")
    body {kind, title, body, target, reference}
answer {id, sent, reason}. The receiver keeps the target keys -> recipients
allowlist; this side only ever sends a key, never a number.

[dialcodes] line format (ini key = the code):
    501 = gate-alerts | Visitor at gate - {name} (ext {ext}), {time} | 105,305 | reception
    target key | message | allowed caller extensions (empty = everyone) | boards
Placeholders: {name} {ext} {time} {date} {code}.
Target "-" (or empty) = no notification, boards only. Boards (board.py, 12 Oct
2026) = comma list of [board:<name>] screens, e.g. "pantry,reception".
The code counts as sent when it reached the webhook OR at least one board.
"""

import hashlib
import hmac
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime

from . import board

KIND = "telephony.staff_alert"
_CODE = re.compile(r"^\d{2,6}$")
_KEY = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


@dataclass(frozen=True)
class DialCode:
    code: str
    target: str
    template: str
    allowed: tuple  # caller extensions; empty = anyone
    boards: tuple = ()  # board names (board.py); empty = webhook only


def parse_codes(items):
    """[(code, raw line)] -> {code: DialCode}; malformed lines are skipped."""
    codes = {}
    for code, raw in items:
        code = code.strip()
        parts = [p.strip() for p in str(raw).split("|")]
        if not _CODE.match(code) or len(parts) < 2:
            continue
        target, template = parts[0].lower(), parts[1]
        if target == "-":
            target = ""
        if (target and not _KEY.match(target)) or not template:
            continue
        allowed = tuple(x.strip() for x in (parts[2] if len(parts) > 2 else "").split(",") if x.strip())
        boards = board.parse_boards(parts[3] if len(parts) > 3 else "")
        if not target and not boards:
            continue
        codes[code] = DialCode(code, target, template, allowed, boards)
    return codes


class _Blank(dict):
    def __missing__(self, key):
        return ""


def render(dc, ext, name, now=None):
    now = now or datetime.now()
    values = _Blank(
        name=(name or "").strip() or f"ext {ext}",
        ext=ext or "",
        time=now.strftime("%H:%M"),
        date=now.strftime("%d %b"),
        code=dc.code,
    )
    try:
        return dc.template.format_map(values)[:2000]
    except (ValueError, IndexError):
        return dc.template[:2000]


def signed_request(url, secret, payload, timestamp=None):
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    ts = str(int(timestamp if timestamp is not None else time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-PBX-Timestamp", ts)
    req.add_header("X-PBX-Signature", f"sha256={sig}")
    return req


def post_notify(cfg, payload, opener=None):
    """-> (sent: bool, reason: str). Never raises."""
    if not (cfg.notify_url and cfg.notify_secret):
        return False, "notify_not_configured"
    req = signed_request(cfg.notify_url, cfg.notify_secret, payload)
    try:
        if opener:
            resp = opener(req, cfg.notify_timeout)
        else:
            ctx = None if cfg.notify_verify_tls else ssl._create_unverified_context()
            resp = urllib.request.urlopen(req, timeout=cfg.notify_timeout, context=ctx)
        with resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return False, f"http_{e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, f"error: {e}"[:120]
    return bool(data.get("sent")), str(data.get("reason") or "")[:120]


def handle(agi, cfg, poster=None):
    code = (agi.arg(1) or "").strip()
    ext = (agi.arg(2) or "").strip()
    name = (agi.arg(3) or "").strip()
    ref = (agi.arg(4) or "").strip()
    dc = cfg.dialcodes.get(code)
    if not dc:
        result, reason = "unknown", "no such code"
    elif dc.allowed and ext not in dc.allowed:
        result, reason = "denied", f"ext {ext} not allowed"
    else:
        text = render(dc, ext, name)
        reference = f"pbx:{ref or code + ':' + str(int(time.time()))}"
        shown = board.post(cfg, code, text, ext, name, reference, dc.boards) if dc.boards else False
        sent, reason = False, "no webhook target"
        if dc.target:
            payload = {
                "kind": KIND,
                "title": f"Dial code {code} from ext {ext}"[:120],
                "body": text,
                "target": dc.target,
                "reference": reference,
            }
            sent, reason = (poster or post_notify)(cfg, payload)
        if dc.boards:
            reason = f"{reason}; board {'ok' if shown else 'failed'}"
        result = "sent" if (sent or shown) else "failed"
    agi.verbose(f"PBX dial code {code} from {ext}: {result} {reason}", 1)
    agi.set_var("DP_DC_RESULT", result)
    return result
