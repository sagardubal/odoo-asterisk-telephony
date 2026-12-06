# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Dinstar DAG2000 analog (FXS) gateways, driven for Odoo.

Odoo assigns a Phone User's number to a gateway port; the connector writes
that SIP account into the gateway's web interface. Served by the recording
server next to /pbx/extensions (same LAN-only port, IPs and token):

  GET  /pbx/gateways                   every [gateway:<key>]: reachable, ports
                                       (index, number, name) as on the device
  POST /pbx/gateways/port              {"gateway": key, "port": 0-23,
                                        "number": "101" | "", "name": "..."}
                                       number "" clears the port

The port's password is read from FreePBX (the extension's own secret), so
Odoo never sends one. The admin login lives only in the connector ini.

The DAG2000 web UI (firmware 2.83.13.05) as used here, worked out on the
real units on 9 Oct 2026:
- login: POST /goform/IADIdentityAuth, username/password hex-encoded
  ("0x" + hex of each char), plus the page's verificationCode and ANY
  cookie (else 403 "Need Cookie!"); the session is the devckie cookie,
  which must be sent ALONE.
- add: POST /goform/EiaPortAdd (form of PortAdd.htm). Display name: letters
  and digits only (a space gives "Parameters error"); autodial delay is not
  sent when there is no autodial number.
- clear: switch the Port.htm list to the port's page (16 per page,
  /goform/EiaPortPageChange page=N), then /goform/EiaPortGoClear with
  PortEnable<N>=on.
- success = 302 to Port.htm, failure = 302 to SetFail.htm.
The device answers with old TLS and a weak certificate: no verification,
SECLEVEL=0, legacy renegotiation (LAN only).
"""

import hashlib
import hmac
import http.client
import logging
import re
import ssl
import threading
from urllib.parse import urlencode

_logger = logging.getLogger("pbx.gateway")

PAGE_SIZE = 16
NUMBER = re.compile(r"^\d{2,8}$")
KEY = re.compile(r"^[a-z0-9_-]{1,32}$")
VC = re.compile(r'id="verificationCode" value="([^"]*)"')
# row ids restart at 0 on every page; the checkbox name holds the real port
ROW = re.compile(r"<tr id='idPort\d+'.*?</tr>", re.S)
ROW_PORT = re.compile(r"name='PortEnable(\d+)'")
ROW_NAME = re.compile(r"id='idPrimDisplayName\d+'>([^<]*)<")
ROW_ACC = re.compile(r"id='idPrimSipAcc\d+'>([^<]*)<")
PORTADD_MAP = re.compile(r"MM_callJS\('[^']*', '(\d+)','([01]+)'")


class GatewayError(Exception):
    pass


def hexenc(text):
    """The web UI's StrToHex: "0x" + each char's code in hex; "" stays ""."""
    if not text:
        return ""
    return "0x" + "".join(format(ord(ch), "x") for ch in text)


def display_name(name, number):
    """Letters and digits only, max 31 chars (the device refuses others)."""
    clean = re.sub(r"[^A-Za-z0-9]", "", name or "")[:31]
    return clean or str(number)


def tls_context(legacy=False):
    """The gateway has a self-signed certificate, so the chain is not verified: pin its
    fingerprint (``gateway_cert_sha256``) and keep the gateway on an isolated VLAN.
    TLS 1.2 or newer, unless ``gateway_legacy_tls = yes`` (old firmware that speaks TLS 1.0/1.1)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if legacy:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        try:
            ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        except (AttributeError, ValueError):
            pass
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    else:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def normalize_fingerprint(text):
    """"AB:cd ..." -> 64 lower-case hex digits, or "" when unset. ValueError if malformed."""
    fp = re.sub(r"[\s:]", "", text or "").lower()
    if fp and not re.fullmatch(r"[0-9a-f]{64}", fp):
        raise ValueError("gateway_cert_sha256 must be 64 hex digits (SHA-256 of the DER certificate)")
    return fp


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that refuses a peer whose certificate sha256 differs from ``pin``."""

    def __init__(self, *args, pin="", **kw):
        super().__init__(*args, **kw)
        self._pin = pin

    def connect(self):
        super().connect()
        if self._pin:
            der = self.sock.getpeercert(binary_form=True) or b""
            if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), self._pin):
                self.close()
                raise ssl.SSLError("certificate fingerprint does not match gateway_cert_sha256")


class Dinstar:
    """One gateway. Keeps its session cookie between calls (logging in on
    every request is slow and fills the device's session table)."""

    def __init__(self, key, host, user, password, ports=24, port=443, timeout=15,
                 connection_factory=None, cert_sha256="", legacy_tls=False):
        self.key, self.host, self.user, self.password = key, host, user, password
        self.ports, self.port, self.timeout = int(ports), int(port), timeout
        self.cert_sha256 = normalize_fingerprint(cert_sha256)
        self.legacy_tls = bool(legacy_tls)
        self._conn_factory = connection_factory or (
            lambda: PinnedHTTPSConnection(self.host, self.port, context=tls_context(self.legacy_tls),
                                          timeout=self.timeout, pin=self.cert_sha256))
        self._cookie = ""
        self._lock = threading.Lock()

    # -- HTTP -----------------------------------------------------------
    def _request(self, method, path, form=None, cookie=None):
        conn = self._conn_factory()
        try:
            headers = {"Cookie": cookie if cookie is not None else self._cookie}
            body = None
            if form is not None:
                body = urlencode(form)
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", "replace")
            return resp.status, resp.getheader("Location") or "", resp.getheader("Set-Cookie") or "", data
        except (OSError, http.client.HTTPException) as e:
            raise GatewayError(f"{self.key}: gateway {self.host} unreachable ({type(e).__name__})") from None
        finally:
            conn.close()

    def _page(self, path):
        path = path if path.startswith("/") else "/" + path
        status, location, _c, body = self._request("GET", path)
        if status == 302 and "Login.htm" in location:
            self._login()
            status, location, _c, body = self._request("GET", path)
        if status != 200:
            raise GatewayError(f"{self.key}: {path} answered {status}")
        return body

    def _login(self):
        _s, _l, _c, body = self._request("GET", "/Login.htm", cookie="language=en")
        m = VC.search(body)
        status, location, set_cookie, _b = self._request("POST", "/goform/IADIdentityAuth", {
            "Show_username": "", "username": hexenc(self.user),
            "password": hexenc(self.password), "verificationCode": m.group(1) if m else "",
        }, cookie="language=en")
        cookie = set_cookie.split(";", 1)[0].strip()
        if status != 302 or "Login.htm" in location or not cookie.startswith("devckie="):
            raise GatewayError(f"{self.key}: login refused (check user/password in the connector ini)")
        self._cookie = cookie
        _logger.info("gateway %s: logged in", self.key)

    def _post(self, path, form, page_for_vc):
        body = self._page(page_for_vc)
        m = VC.search(body)
        form = dict(form, verificationCode=m.group(1) if m else "")
        status, location, _c, _b = self._request("POST", path, form)
        if status == 302 and "Login.htm" in location:
            raise GatewayError(f"{self.key}: session expired during {path}")
        return status == 302 and "SetFail" not in location, location

    # -- reading --------------------------------------------------------
    def _goto_page(self, page):
        ok, _loc = self._post("/goform/EiaPortPageChange",
                              {"page": str(page), "PageSlot": str(page), "QuickSetupFlag": "0"},
                              "Port.htm")
        if not ok:
            raise GatewayError(f"{self.key}: cannot open port page {page}")

    def read_ports(self):
        ports = {i: {"index": i, "number": "", "name": ""} for i in range(self.ports)}
        for page in range((self.ports + PAGE_SIZE - 1) // PAGE_SIZE):
            self._goto_page(page)
            body = self._page("Port.htm")
            for row in ROW.findall(body):
                port, acc, name = ROW_PORT.search(row), ROW_ACC.search(row), ROW_NAME.search(row)
                if port and int(port.group(1)) in ports:
                    ports[int(port.group(1))].update(number=(acc.group(1) if acc else "").strip(),
                                                     name=(name.group(1) if name else "").strip())
        return [ports[i] for i in sorted(ports)]

    def used_map(self):
        m = PORTADD_MAP.search(self._page("PortAdd.htm"))
        if not m:
            raise GatewayError(f"{self.key}: cannot read the port list")
        return [ch == "1" for ch in m.group(2)]

    # -- writing --------------------------------------------------------
    def clear(self, index):
        self._goto_page(index // PAGE_SIZE)
        ok, loc = self._post("/goform/EiaPortGoClear",
                             {f"PortEnable{index}": "on", "page": str(index // PAGE_SIZE),
                              "PageSlot": str(index // PAGE_SIZE), "QuickSetupFlag": "0"},
                             "Port.htm")
        if not ok:
            raise GatewayError(f"{self.key}: clearing port {index} failed ({loc})")

    def add(self, index, number, secret, name):
        dname = display_name(name, number)
        ok, loc = self._post("/goform/EiaPortAdd", {
            "QuickSetupFlag": "0", "Port": str(index), "Registration": "on",
            "IPProfile": "0", "TelProfile": "0",
            "PrimDisplayName": dname, "Hide_PrimDisplayName": hexenc(dname),
            "PrimAcnt": number, "Hide_PrimAcnt": hexenc(number),
            "PrimAuthID": number, "Hide_PrimAuthID": hexenc(number),
            "PrimAuthPswd": hexenc(secret),
            "OffhookAutodial": "", "Hide_OffhookAutodial": "",
            "CallerIDEnable": "on", "CallLimitCount": "0", "CallLimitPeriod": "60",
            "UnConditionalForwarding": "", "Hide_UnConditionalForwarding": "",
            "BusyForwarding": "", "Hide_BusyForwarding": "",
            "NoAnswerForwarding": "", "Hide_NoAnswerForwarding": "",
            "ok": "Save",
        }, "PortAdd.htm")
        if not ok:
            raise GatewayError(f"{self.key}: the gateway refused port {index} ({loc})")

    def set_port(self, index, number, secret, name):
        """Put ``number`` on port ``index`` (clearing what was there), or
        clear it when ``number`` is empty."""
        with self._lock:
            if self.used_map()[index]:
                self.clear(index)
            if number:
                self.add(index, number, secret, name)
            if self.used_map()[index] != bool(number):
                raise GatewayError(f"{self.key}: port {index} did not take the change")


class GatewayService:
    """The /pbx/gateways endpoints. ``secret_for(number)`` returns the
    extension's FreePBX secret ("" if unknown or disabled)."""

    def __init__(self, gateways, secret_for):
        self.gateways = gateways
        self.secret_for = secret_for

    def list(self):
        out = []
        for key, gw in sorted(self.gateways.items()):
            row = {"key": key, "host": gw.host, "ports": gw.ports, "reachable": True,
                   "error": "", "port_list": []}
            try:
                with gw._lock:
                    row["port_list"] = gw.read_ports()
            except GatewayError as e:
                row.update(reachable=False, error=str(e)[:200])
            out.append(row)
        return out

    def set_port(self, body):
        if not isinstance(body, dict):
            raise GatewayError("bad json")
        key = str(body.get("gateway") or "")
        gw = self.gateways.get(key) if KEY.match(key) else None
        if not gw:
            raise GatewayError(f"unknown gateway {key!r}")
        try:
            index = int(body.get("port"))
        except (TypeError, ValueError):
            index = -1
        if not 0 <= index < gw.ports:
            raise GatewayError(f"port must be 0-{gw.ports - 1}")
        number = str(body.get("number") or "").strip()
        secret = ""
        if number:
            if not NUMBER.match(number):
                raise GatewayError("bad number")
            secret = self.secret_for(number)
            if not secret:
                raise GatewayError(f"extension {number} is not on FreePBX (or disabled): push it first")
        gw.set_port(index, number, secret, str(body.get("name") or ""))
        _logger.info("gateway %s port %s -> %s", key, index, number or "(cleared)")
        return {"ok": True, "gateway": key, "port": index, "number": number}


def from_config(sections):
    """{key: {host, user, password, ports}} (config.load) -> {key: Dinstar}."""
    out = {}
    for key, s in (sections or {}).items():
        if KEY.match(key) and s.get("host"):
            out[key] = Dinstar(key, s["host"], s.get("user") or "admin", s.get("password") or "",
                               ports=int(s.get("ports") or 24),
                               cert_sha256=s.get("gateway_cert_sha256") or "",
                               legacy_tls=str(s.get("gateway_legacy_tls") or "").strip().lower()
                               in ("yes", "true", "1", "on"))
    return out
