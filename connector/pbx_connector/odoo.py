# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Tiny urllib client for the pbx_telephony token endpoints."""

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request


class OdooError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class OdooClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self._ctx = None
        if cfg.base_url.startswith("https") and not cfg.verify_tls:
            self._ctx = ssl._create_unverified_context()  # noqa: S323 (LAN self-signed)

    def _open(self, req, timeout):
        req.add_header("X-PBX-Token", self.cfg.token)
        req.add_header("User-Agent", "pbx-connector")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self._ctx) as resp:
                body = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            body = e.read()
            status = e.code
            e.close()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise OdooError(f"unreachable: {type(e).__name__}") from None
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = {}
        if status >= 400:
            raise OdooError(f"HTTP {status}", status)
        return data

    def get(self, path, params, timeout):
        url = f"{self.cfg.base_url}{path}?{urllib.parse.urlencode(params)}"
        return self._open(urllib.request.Request(url, method="GET"), timeout)

    def post_json(self, path, payload, timeout):
        req = urllib.request.Request(
            f"{self.cfg.base_url}{path}",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        return self._open(req, timeout)

    # endpoints
    def route(self, caller, did):
        # stages=2: this connector can ring primary, then secondary devices
        return self.get("/pbx_telephony/route",
                        {"caller": caller, "did": did, "stages": 2},
                        self.cfg.route_timeout)

    def outbound_cid(self, extension, endpoint=None):
        params = {"extension": extension}
        if endpoint and endpoint != extension:
            params["endpoint"] = endpoint
        return self.get("/pbx_telephony/outbound_cid", params, self.cfg.route_timeout)

    def call_event(self, payload):
        return self.post_json("/pbx_telephony/call_event", payload, self.cfg.event_timeout)

    def queues(self):
        return self.get("/pbx_telephony/queues", {}, self.cfg.event_timeout)
