# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""LAN-only recording server. Recordings never leave FreePBX except as a
stream to Odoo, which has checked that the Odoo user may see the call.

GET /recording?file=YYYY/MM/DD/name.wav&exp=<unix>&sig=<hex>
GET /recording?file=voicemail/<context>/<box>/<msg_id>&exp=..&sig=..
    (a voicemail message of an allowed box, see voicemail.py)
    sig = HMAC-SHA256(secret, "<file>\\n<exp>")
    exp must be in the future and at most max_ttl seconds ahead.
    Client IP allow-list (the Odoo host, IPs or CIDR ranges; an empty list
    allows nobody).
    Supports one Range.

The same server answers Odoo's click-to-call (/c2c, c2c.py) and the FreePBX
administration endpoints /pbx/* (pbxadmin.py). Those need the IP allow-list
AND the header X-PBX-Connector-Token = [recordings] admin_token (a different
secret from the one that signs recording URLs). Too many failed checks from
one IP (fail_limit in fail_window seconds) answer HTTP 429.
"""

import hashlib
import hmac
import logging
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import voicemail
from .netacl import FailLimiter, ip_allowed

_logger = logging.getLogger("pbx.recordings")
SAFE = re.compile(r"^[\w][\w./+-]*$")
_DENIED = {403: "forbidden", 429: "too_many_failures"}
TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".gsm": "audio/x-gsm",
         ".ogg": "audio/ogg"}


def secure_eq(a, b):
    """Constant-time string compare that never raises on non-ASCII input."""
    return hmac.compare_digest(str(a).encode(), str(b).encode())


def sign(secret, rel, exp):
    return hmac.new(secret.encode(), f"{rel}\n{exp}".encode(), hashlib.sha256).hexdigest()


def resolve(cfg, rel, exp, sig, client_ip, now=None):
    """Return (status, absolute path or None)."""
    now = int(now if now is not None else time.time())
    if not cfg.rec_secret:
        return _refuse(503, "no recording secret configured", client_ip, rel)
    if not ip_allowed(client_ip, cfg.rec_allowed_ips):  # fail closed
        return _refuse(403, "client IP not allowed", client_ip, rel)
    try:
        exp = int(exp)
    except (TypeError, ValueError):
        return _refuse(403, "bad expiry", client_ip, rel)
    if exp < now or exp > now + cfg.rec_max_ttl:
        return _refuse(403, f"expiry out of range ({exp - now:+d}s, clock skew?)", client_ip, rel)
    if not sig or not secure_eq(sign(cfg.rec_secret, rel, exp), sig):
        return _refuse(403, "bad signature (recording secret differs from Odoo's?)", client_ip, rel)
    if not rel or not SAFE.match(rel) or ".." in rel.split("/"):
        return _refuse(404, "unsafe file name", client_ip, rel)
    if rel.startswith(voicemail.PREFIX):
        # second allowed base: the voicemail spool, allowed boxes only
        path = voicemail.resolve(cfg, rel)
        if not path:
            return _refuse(404, "voicemail message not found or box not allowed",
                           client_ip, rel)
    else:
        base = os.path.realpath(cfg.monitor_dir)
        path = os.path.realpath(os.path.join(base, rel))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            return _refuse(404, "file not found", client_ip, rel)
    if os.path.splitext(path)[1].lower() not in TYPES:
        return _refuse(404, "unsupported file type", client_ip, rel)
    return 200, path


def _refuse(status, reason, client_ip, rel):
    _logger.warning("recording %s refused (%s): %s from %s", rel, status, reason, client_ip)
    return status, None


def make_handler(cfg, c2c=None, admin=None):
    limiter = FailLimiter(cfg.rec_fail_limit, cfg.rec_fail_window)

    class Handler(BaseHTTPRequestHandler):
        server_version = "pbx-rec/1"

        def _auth(self):
            """None if allowed, else the HTTP status to answer (403 or 429)."""
            ip = self.client_address[0]
            if limiter.blocked(ip):
                return 429
            token = self.headers.get("X-PBX-Connector-Token", "")
            if (ip_allowed(ip, cfg.rec_allowed_ips) and cfg.rec_admin_token  # fail closed
                    and secure_eq(token, cfg.rec_admin_token)):
                return None
            limiter.fail(ip)
            return 403

        def _admin(self, method):
            """/pbx/*: FreePBX administration for Odoo (pbxadmin.py)."""
            import json

            url = urlparse(self.path)
            denied = self._auth()
            if denied:
                _logger.warning("%s %s refused (%s) from %s", method, url.path, denied,
                                self.client_address[0])
                return self._json(denied, {"ok": False, "error": _DENIED[denied]})
            if admin is None:
                return self._json(503, {"ok": False, "error": "pbx admin not available"})
            body = None
            if method == "POST":
                try:
                    length = min(int(self.headers.get("Content-Length") or 0), 256 * 1024)
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self._json(400, {"ok": False, "error": "bad json"})
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            status, data = admin.handle(method, url.path, query, body)
            return self._json(status, data)

        def _json(self, status, data):
            import json

            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            """POST /c2c: click-to-call request from Odoo."""
            import json

            from .c2c import validate

            if urlparse(self.path).path.startswith("/pbx/"):
                return self._admin("POST")
            if urlparse(self.path).path == "/tts":
                return self._tts()
            if urlparse(self.path).path != "/c2c":
                return self.send_error(404)
            denied = self._auth()
            if denied:
                return self._json(denied, {"accepted": False, "error": _DENIED[denied]})
            if c2c is None or not cfg.ami_user:
                return self._json(503, {"accepted": False, "error": "click-to-call not configured"})
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._json(400, {"accepted": False, "error": "bad json"})
            job, error = validate(payload, cfg.cid_format, cfg.default_country_code)
            if not job:
                return self._json(400, {"accepted": False, "error": error})
            c2c.start(job)
            return self._json(200, {"accepted": True})

        def _tts(self):
            """POST /tts {"text"}: voice a message (flite) into the
            Asterisk sounds dir; -> {"sound": "tts/<key>"}."""
            import json

            from .c2c import Tts, clean_text

            denied = self._auth()
            if denied:
                return self._json(denied, {"ok": False, "error": _DENIED[denied]})
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                text = clean_text(json.loads(self.rfile.read(length) or b"{}").get("text"))
            except (ValueError, AttributeError):
                return self._json(400, {"ok": False, "error": "bad json"})
            if not text:
                return self._json(400, {"ok": False, "error": "no text"})
            sound = Tts(cfg).sound(text)
            return self._json(200 if sound else 500, {"ok": bool(sound), "sound": sound})

        def log_message(self, fmt, *args):  # keep signatures out of logs
            _logger.debug("%s %s", self.client_address[0], self.path.split("?")[0])

        def do_GET(self):
            url = urlparse(self.path)
            if url.path.startswith("/pbx/"):
                return self._admin("GET")
            if url.path != "/recording":
                return self.send_error(404)
            ip = self.client_address[0]
            if limiter.blocked(ip):
                return self.send_error(429)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            status, path = resolve(cfg, q.get("file", ""), q.get("exp"), q.get("sig"), ip)
            if status != 200:
                if status == 403:
                    limiter.fail(ip)
                return self.send_error(status)
            size = os.path.getsize(path)
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            partial = bool(m and (m.group(1) or m.group(2)))
            if partial:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(size - int(m.group(2)), 0)
                end = min(end, size - 1)
                if start > end:
                    return self.send_error(416)
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", TYPES[os.path.splitext(path)[1].lower()])
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with open(path, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

    return Handler


def make_server(cfg, c2c=None, admin=None):
    return ThreadingHTTPServer((cfg.rec_bind, cfg.rec_port), make_handler(cfg, c2c, admin))
