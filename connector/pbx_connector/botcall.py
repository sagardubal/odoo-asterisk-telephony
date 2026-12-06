# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Outbound calls started by an external AI voice bot (or any trusted caller).

POST /botcall/call on [botcall] bind (a private / VPN address), port = [recordings] port
  header X-PBX-Token = AstDB PBX/botcall_token, client IP in [botcall] allowed_ips
  {"call_id": "<uuid4>", "number": "+<E.164>" (optional)}
No number = [botcall] fixed_number (trusted=1). A number needs allow_other_numbers = true
(trusted=0). The number is never put in a dial string unless it matched NUMBER.
The PBX rings it on [botcall] trunk with [botcall] cid; on answer [botcall] context
(default botcall-voice) exten "out" runs your own dialplan (for example a setup POST
to the bot and an AudioSocket / ExternalMedia bridge). Channel variables set on the
call: BOT_OUT_ID, BOT_OUT_TRUST, BOT_OUT_TO. The result (answered | busy | noanswer |
failed) goes to [botcall] result_url (same token header).
"""

import collections
import hmac
import json
import logging
import re
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .ami import AMI, AMIError
from .c2c import REASONS
from .netacl import FailLimiter, ip_allowed

_logger = logging.getLogger("pbx.botcall")
CALL_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
NUMBER = re.compile(r"^\+([1-9]\d{7,14})$")
DAY = 86400


class BotCalls:
    def __init__(self, cfg, ami_factory=None, token_reader=None, poster=None, clock=time.time):
        self.cfg = cfg
        self.ami_factory = ami_factory or (
            lambda: AMI(cfg.ami_host, cfg.ami_port, cfg.ami_user, cfg.ami_secret))
        self.token_reader = token_reader or self._astdb_token
        self.poster = poster or self._post
        self.clock = clock
        self.busy = threading.Lock()
        self.calls = collections.deque()          # (time, digits) of accepted calls, last 24 h
        self.lock = threading.Lock()
        self.limiter = FailLimiter(cfg.rec_fail_limit, cfg.rec_fail_window)
        self._token, self._token_at = "", 0.0

    # -- request --------------------------------------------------------
    def handle(self, client_ip, token, body):
        """-> (http status, reply dict). Starts the call thread on 200."""
        cfg = self.cfg
        if self.limiter.blocked(client_ip):
            return 429, {"error": "too_many_failures"}
        if not ip_allowed(client_ip, cfg.botcall_allowed_ips):
            self.limiter.fail(client_ip)
            _logger.warning("botcall refused: IP %s not allowed", client_ip)
            return 403, {"error": "forbidden"}
        want = self._cached_token()
        if not want or not hmac.compare_digest((token or "").encode(), want.encode()):
            self.limiter.fail(client_ip)
            _logger.warning("botcall refused: bad token from %s", client_ip)
            return 401, {"error": "bad_token"}
        if not cfg.ami_user:
            return 503, {"error": "not_configured"}
        call_id = str(body.get("call_id") or "")
        if not CALL_ID.match(call_id):
            return 400, {"error": "bad_call_id"}
        number = body.get("number")
        if number in (None, ""):
            if not cfg.botcall_fixed_number:
                return 400, {"error": "number_required"}
            digits, trusted = cfg.botcall_fixed_number, "1"
        else:
            m = NUMBER.match(str(number))
            if not m:
                return 400, {"error": "bad_number"}
            if not cfg.botcall_allow_other_numbers:
                return 403, {"error": "other_numbers_off"}
            digits = m.group(1)
            trusted = "1" if digits == cfg.botcall_fixed_number else "0"
        scope = self._over_limit(digits)
        if scope:
            _logger.info("botcall %s to ..%s refused: %s limit", call_id, digits[-4:], scope)
            return 429, {"error": "limit", "scope": scope}
        if not self.busy.acquire(blocking=False):
            return 409, {"error": "busy"}
        with self.lock:
            self.calls.append((self.clock(), digits))
        threading.Thread(target=self._run, args=(call_id, digits, trusted), daemon=True).start()
        return 200, {"accepted": True}

    def _over_limit(self, digits):
        now = self.clock()
        with self.lock:
            while self.calls and self.calls[0][0] < now - DAY:
                self.calls.popleft()
            if sum(1 for t, _d in self.calls if t >= now - 3600) >= self.cfg.botcall_per_hour:
                return "hour"
            if len(self.calls) >= self.cfg.botcall_per_day:
                return "day"
            if digits != self.cfg.botcall_fixed_number and \
                    sum(1 for _t, d in self.calls if d == digits) >= self.cfg.botcall_per_number:
                return "number"
        return ""

    # -- call -----------------------------------------------------------
    def _run(self, call_id, digits, trusted):
        cfg = self.cfg
        result = "failed"
        try:
            with self.ami_factory() as ami:
                action_id = ami.originate_async(
                    channel=f"PJSIP/{cfg.botcall_dial_prefix}{digits}@{cfg.botcall_trunk}", context=cfg.botcall_context,
                    exten="out", callerid=f'"" <{cfg.botcall_cid}>',
                    timeout_ms=cfg.botcall_ring_timeout * 1000,
                    variables={"BOT_OUT_ID": call_id, "BOT_OUT_TRUST": trusted,
                               "BOT_OUT_TO": digits})
                resp = ami.wait_for(lambda m: m.get("Event") == "OriginateResponse"
                                    and m.get("ActionID") == action_id, cfg.botcall_ring_timeout + 15)
            if resp and resp.get("Response") == "Success":
                result = "answered"
            elif resp:
                reason = REASONS.get(resp.get("Reason", ""), "failed")
                result = {"busy": "busy", "no_answer": "noanswer"}.get(reason, "failed")
            else:
                result = "noanswer"
        except AMIError as e:
            _logger.warning("botcall %s: AMI %s", call_id, e)
        finally:
            self.busy.release()
        _logger.info("botcall %s to ..%s: %s", call_id, digits[-4:], result)
        try:
            self.poster({"call_id": call_id, "result": result})
        except Exception as e:  # result is a courtesy; the bot has its own timeout
            _logger.warning("botcall %s: result not delivered (%s)", call_id, type(e).__name__)
        return result

    # -- helpers --------------------------------------------------------
    def _cached_token(self):
        if self.clock() - self._token_at > 60:
            self._token, self._token_at = self.token_reader() or "", self.clock()
        return self._token

    def _astdb_token(self):
        out = subprocess.run([self.cfg.botcall_asterisk_bin, "-rx", "database get PBX botcall_token"],
                             capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"Value:\s*(\S+)", out)
        return m.group(1) if m else ""

    def _post(self, data):
        req = urllib.request.Request(
            self.cfg.botcall_result_url, data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json", "X-PBX-Token": self._cached_token()})
        urllib.request.urlopen(req, timeout=5).close()


def make_handler(bot):
    class Handler(BaseHTTPRequestHandler):
        server_version = "pbx-botcall/1"

        def do_POST(self):
            if self.path.split("?")[0] != "/botcall/call":
                return self.send_error(404)
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1024)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "bad_json"})
            status, data = bot.handle(self.client_address[0], self.headers.get("X-PBX-Token"), body)
            return self._json(status, data)

        def _json(self, status, data):
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            _logger.debug("%s %s", self.client_address[0], self.path.split("?")[0])

    return Handler


def serve(cfg):
    """Bind [botcall] bind:port (retry: the VPN address may come up after us), then serve."""
    bot = BotCalls(cfg)
    while True:
        try:
            server = ThreadingHTTPServer((cfg.botcall_bind, cfg.rec_port), make_handler(bot))
            break
        except OSError as e:
            _logger.warning("botcall: cannot bind %s:%s (%s), retry in 30 s", cfg.botcall_bind, cfg.rec_port, e)
            time.sleep(30)
    _logger.info("botcall: listening on %s:%s", cfg.botcall_bind, cfg.rec_port)
    server.serve_forever()
