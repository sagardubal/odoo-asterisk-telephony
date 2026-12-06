# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Token-authenticated endpoints for FreePBX (no Odoo session).

GET/POST /pbx_telephony/route?did=..&caller=..[&stages=2] -> routing decision
GET/POST /pbx_telephony/outbound_cid?extension=..      -> caller ID to present
POST     /pbx_telephony/call_event                     -> answered / missed call

Token: header ``X-PBX-Token`` only (a ``token`` query parameter is not
accepted: URLs end up in logs); the value is the
system parameter ``pbx_telephony.route_token``. Add ``format=kv`` to get
``key=value`` lines instead of JSON (easier in Asterisk dialplan).

/route NEVER fails: any error returns the default queue with HTTP 200.
"""

import hashlib
import hmac
import base64
import json
import logging
import time
from urllib.parse import urlencode

import requests
from werkzeug.exceptions import Forbidden, NotFound
from werkzeug.wrappers import Response

from odoo import SUPERUSER_ID, api, http
from odoo.exceptions import AccessError, MissingError
from odoo.http import request

from ..tools.net import ip_in, parse_entries

_logger = logging.getLogger(__name__)

FAILSAFE = {
    "target_type": "voicemail",
    "extension": "",
    "fallback_queue": "",
    "forward_mobile": "",
    "ring_seconds": 20,
    "owner_user_id": 0,
    "owner_name": "",
    "ring_targets": "",
    "team_id": 0,
    "reason": "error",
}


def _params():
    params = dict(request.httprequest.args)
    params.update(request.httprequest.form)
    if request.httprequest.mimetype == "application/json":
        try:
            body = json.loads(request.httprequest.get_data() or b"{}")
            if isinstance(body, dict):
                params.update(body)
        except ValueError:
            pass
    return params


def _respond(data, params, status=200):
    if params.get("format") == "kv":
        body = "\n".join(f"{k}={'' if v is None else v}" for k, v in data.items())
        return request.make_response(
            body, headers=[("Content-Type", "text/plain")], status=status
        )
    return request.make_json_response(data, status=status)


class PbxTelephonyController(http.Controller):
    def _env(self):
        return api.Environment(request.env.cr, SUPERUSER_ID, {})

    def _authorized(self, env, params):
        router = env["pbx.telephony.router"]
        token = request.httprequest.headers.get("X-PBX-Token")
        if not router._check_token(token):
            return False
        allowed = parse_entries(router._get_setting("allowed_ips"))
        if allowed and not ip_in(request.httprequest.remote_addr, allowed):
            return False
        return True

    @http.route(
        "/pbx_telephony/route",
        type="http",
        auth="none",
        methods=["GET", "POST"],
        csrf=False,
        save_session=False,
        readonly=True,
    )
    def route(self, **kw):
        params = {}
        try:
            params = _params()
            env = self._env()
            if not self._authorized(env, params):
                return _respond({"error": "forbidden"}, params, status=403)
            try:
                # 2 = the connector rings primary, then secondary devices
                stages = 2 if int(params.get("stages") or 1) >= 2 else 1
            except (TypeError, ValueError):
                stages = 1
            data = env["pbx.telephony.router"].resolve_safe(
                params.get("caller"), params.get("did"), stages
            )
        except Exception:
            _logger.exception("pbx_telephony: /route failed")
            data = dict(FAILSAFE)
        return _respond(data, params)

    @http.route(
        "/pbx_telephony/outbound_cid",
        type="http",
        auth="none",
        methods=["GET", "POST"],
        csrf=False,
        save_session=False,
        readonly=False,  # consumes the one-shot "next call" DID
    )
    def outbound_cid(self, **kw):
        params = _params()
        env = self._env()
        if not self._authorized(env, params):
            return _respond({"error": "forbidden"}, params, status=403)
        try:
            with env.cr.savepoint():
                data = env["pbx.telephony.router"].outbound_caller_id(
                    params.get("extension"),
                    consume=str(params.get("consume", "1")) not in ("0", "false"),
                    endpoint=params.get("endpoint"),
                )
        except Exception:
            _logger.exception("pbx_telephony: /outbound_cid failed")
            data = {"caller_id": "", "user_id": 0, "did_id": 0, "reason": "error"}
        return _respond(data, params)

    @http.route(
        "/pbx_telephony/call_event",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        save_session=False,
        readonly=False,
    )
    def call_event(self, **kw):
        params = _params()
        env = self._env()
        if not self._authorized(env, params):
            return _respond({"error": "forbidden"}, params, status=403)
        try:
            with env.cr.savepoint():
                data = env["pbx.telephony.router"].record_call_event(params)
        except Exception as e:
            _logger.exception("pbx_telephony: /call_event failed")
            return _respond({"ok": False, "error": type(e).__name__}, params, status=500)
        return _respond(data, params, status=200 if data.get("ok") else 400)

    # ------------------------------------------------------------------
    # SIP MESSAGE bridge + directory (token, connector only)
    # ------------------------------------------------------------------
    def _token_json(self, fn, readonly=False):
        params = _params()
        env = self._env()
        if not self._authorized(env, params):
            return _respond({"error": "forbidden"}, params, status=403)
        try:
            with env.cr.savepoint():
                data = fn(env, params)
        except Exception as e:
            _logger.exception("pbx_telephony: connector endpoint failed")
            return _respond({"ok": False, "error": type(e).__name__}, params, status=500)
        status = 200 if data.get("ok", True) or data.get("error") in (
            "not_member", "unknown_sender", "unknown_recipient") else 400
        return request.make_json_response(data, status=status)

    @http.route("/pbx_telephony/sip_message", type="http", auth="none",
                methods=["POST"], csrf=False, save_session=False, readonly=False)
    def sip_message(self, **kw):
        return self._token_json(
            lambda env, p: env["pbx.telephony.sip_message"].process_inbound(p)
        )

    @http.route("/pbx_telephony/sip_outbox", type="http", auth="none",
                methods=["GET"], csrf=False, save_session=False, readonly=False)
    def sip_outbox(self, **kw):
        return self._token_json(
            lambda env, p: {"ok": True, "messages": env["pbx.telephony.sip_message"]
                            .outbox_pending(min(int(p.get("limit") or 100), 500))}
        )

    @http.route("/pbx_telephony/sip_outbox/ack", type="http", auth="none",
                methods=["POST"], csrf=False, save_session=False, readonly=False)
    def sip_outbox_ack(self, **kw):
        return self._token_json(
            lambda env, p: env["pbx.telephony.sip_message"].outbox_ack(p.get("results"))
        )

    @http.route("/pbx_telephony/c2c_status", type="http", auth="none",
                methods=["POST"], csrf=False, save_session=False, readonly=False)
    def c2c_status(self, **kw):
        return self._token_json(
            lambda env, p: env["res.users"]._pbx_c2c_status(p)
        )

    @http.route("/pbx_telephony/directory", type="http", auth="none",
                methods=["GET"], csrf=False, save_session=False)
    def directory(self, **kw):
        return self._token_json(
            lambda env, p: env["pbx.telephony.router"].export_directory()
        )

    # a number's own caller tune file, for pbx-fwd-sync (token)
    @http.route("/pbx_telephony/did_tune", type="http", auth="none",
                methods=["GET"], csrf=False, save_session=False)
    def did_tune(self, **kw):
        params = _params()
        env = self._env()
        if not self._authorized(env, params):
            return _respond({"error": "forbidden"}, params, status=403)
        try:
            did_id = int(params.get("id") or 0)
        except (TypeError, ValueError):
            did_id = 0
        did = env["pbx.telephony.did"].sudo().browse(did_id).exists()
        if not did or not did.caller_tune:
            return _respond({"error": "not found"}, params, status=404)
        data = base64.b64decode(did.caller_tune)
        return request.make_response(data, headers=[
            ("Content-Type", "application/octet-stream"),
            ("X-PBX-Tune-Version", str(did.caller_tune_version)),
        ])

    # ------------------------------------------------------------------
    # queues export for FreePBX (token)
    # ------------------------------------------------------------------
    @http.route(
        "/pbx_telephony/queues",
        type="http",
        auth="none",
        methods=["GET"],
        csrf=False,
        save_session=False,
    )
    def queues(self, **kw):
        params = _params()
        env = self._env()
        if not self._authorized(env, params):
            return _respond({"error": "forbidden"}, params, status=403)
        return request.make_json_response(env["pbx.telephony.router"].export_queues())

    # ------------------------------------------------------------------
    # recording playback: logged-in users, access-checked, streamed from
    # the PBX connector with a short-lived signed URL (never exposed).
    # ------------------------------------------------------------------
    @http.route(
        "/pbx_telephony/recording/<int:call_id>",
        type="http",
        auth="user",
        methods=["GET"],
    )
    def recording(self, call_id, **kw):
        call = request.env["voip.call"].browse(call_id)
        try:
            call.check_access("read")  # record rules: agents only their own
            call = call.exists()
        except (AccessError, MissingError):
            raise NotFound() from None
        if not call:
            raise NotFound()
        # private recordings: only "play private recordings"
        # members; no detail in the answer, nothing asked from the connector
        if call.sudo().pbx_recording_private and not call._pbx_may_play_private():
            raise Forbidden()
        return stream_recording(request.env, call)


def stream_recording(env, call):
    """Stream ``call``'s recording from the connector (Range passed through).
    The caller has already checked that the requester may hear it."""
    rel_path = call.sudo().pbx_recording_file
    url = sign_recording_url(env, rel_path)
    if not rel_path or not url:
        raise NotFound()
    headers = {}
    if request.httprequest.headers.get("Range"):
        headers["Range"] = request.httprequest.headers["Range"]
    try:
        upstream = requests.get(url, headers=headers, stream=True, timeout=(3, 30))
    except requests.RequestException:
        _logger.warning("pbx_telephony: recording connector unreachable")
        return Response("Recording server unreachable", status=502)
    if upstream.status_code not in (200, 206):
        upstream.close()
        return Response("Recording not available", status=404)
    out_headers = [
        ("Content-Type", upstream.headers.get("Content-Type", "audio/wav")),
        ("Content-Disposition", f'inline; filename="call-{call.id}.wav"'),
        ("Cache-Control", "private, no-store"),
        ("Accept-Ranges", "bytes"),
    ]
    for h in ("Content-Length", "Content-Range"):
        if upstream.headers.get(h):
            out_headers.append((h, upstream.headers[h]))
    return Response(
        upstream.iter_content(64 * 1024),
        status=upstream.status_code,
        headers=out_headers,
        direct_passthrough=True,
    )


def sign_recording_url(env, rel_path, ttl=120):
    """Short-lived HMAC-signed URL to the connector's recording server."""
    icp = env["ir.config_parameter"].sudo()
    base = (icp.get_param("pbx_telephony.connector_url") or "").rstrip("/")
    secret = icp.get_param("pbx_telephony.recording_secret") or ""  # signing key only
    if not base or not secret or not rel_path:
        return ""
    exp = int(time.time()) + ttl
    sig = hmac.new(
        secret.encode(), f"{rel_path}\n{exp}".encode(), hashlib.sha256
    ).hexdigest()
    return f"{base}/recording?" + urlencode({"file": rel_path, "exp": exp, "sig": sig})
