# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Call API v1 for client apps (docs/odoo/CALL-API.md).

POST /pbx_telephony/api/v1/calls                 click-to-call (agent or round robin)
GET  /pbx_telephony/api/v1/calls/<id>            one call placed with this key
GET  /pbx_telephony/api/v1/calls                 ?reference=&since=&limit= (max 100)
GET  /pbx_telephony/api/v1/calls/<id>/recording  the recording (audio/wav)
GET  /pbx_telephony/api/v1/lines                 caller IDs usable for outbound
GET  /pbx_telephony/api/v1/agents?team=          agents and their availability

Auth: ``Authorization: Bearer pbx_live_...`` (pbx.telephony.api_key; only
its hash is stored). No Odoo session; the work runs as superuser, scoped to
the key: its teams, and only the calls it placed. Errors are JSON
``{"error": code, "message": text}`` with a 4xx/5xx status.
"""

import json
import logging

import psycopg2
from werkzeug.exceptions import NotFound

from odoo import SUPERUSER_ID, api, http
from odoo.http import request

from ..models.pbx_telephony_api_key import PbxApiError
from .main import stream_recording

_logger = logging.getLogger(__name__)

BASE = "/pbx_telephony/api/v1"
# readonly=False: every request stamps the key's "last used" (GETs default to a
# read-only cursor in Odoo 18)
ROUTE = {"type": "http", "auth": "none", "csrf": False, "save_session": False, "readonly": False}


def _json(data, status=200, headers=None):
    return request.make_json_response(data, status=status, headers=headers)


def _error(err):
    headers = [("WWW-Authenticate", 'Bearer realm="pbx_telephony"')] if err.status == 401 else None
    return _json(err.to_json(), status=err.status, headers=headers)


class PbxTelephonyCallApi(http.Controller):
    def _env(self):
        return api.Environment(request.env.cr, SUPERUSER_ID, {})

    def _key(self, env):
        auth = request.httprequest.headers.get("Authorization") or ""
        scheme, __, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise PbxApiError(401, "unauthorized", "Missing Authorization: Bearer <key>")
        key = env["pbx.telephony.api_key"]._pbx_authenticate(token)
        if not key:
            raise PbxApiError(401, "unauthorized", "Invalid API key")
        if not key._pbx_ip_allowed(request.httprequest.remote_addr):
            raise PbxApiError(403, "forbidden_ip", "Requests from this address are not allowed")
        key._pbx_touch()
        return key

    def _serve(self, fn):
        """Authenticate, run ``fn(key)`` in a savepoint, answer JSON."""
        env = self._env()
        try:
            key = self._key(env)
            with env.cr.savepoint():
                result = fn(key)
        except PbxApiError as err:
            return _error(err)
        except psycopg2.OperationalError:
            raise  # e.g. the round-robin lock: Odoo retries the request
        except Exception:
            _logger.exception("pbx_telephony: Call API request failed")
            return _json({"error": "server_error", "message": "Internal error"}, status=500)
        if not isinstance(result, tuple):
            result = (result, 200)
        data, status = result
        return data if not isinstance(data, dict) else _json(data, status=status)

    # ------------------------------------------------------------------
    # the API reference, readable by the app developers without a
    # key (static page built from docs/odoo/CALL-API.md of the pbx-telephony repo)
    @http.route([BASE, f"{BASE}/", f"{BASE}/docs"], methods=["GET"], type="http", auth="none",
                csrf=False, save_session=False)
    def docs(self, **kw):
        return request.redirect("/pbx_telephony/static/api/call-api.html", local=True)

    @http.route(f"{BASE}/calls", methods=["POST"], **ROUTE)
    def create_call(self, **kw):
        def run(key):
            try:
                body = json.loads(request.httprequest.get_data() or b"{}")
            except ValueError:
                raise PbxApiError(400, "invalid_json", "The body is not valid JSON") from None
            return key._pbx_api_place_call(body), 202

        return self._serve(run)

    @http.route(f"{BASE}/calls", methods=["GET"], **ROUTE)
    def list_calls(self, **kw):
        params = dict(request.httprequest.args)
        return self._serve(lambda key: key._pbx_api_list_calls(params))

    @http.route(f"{BASE}/calls/<int:call_id>", methods=["GET"], **ROUTE)
    def get_call(self, call_id, **kw):
        return self._serve(lambda key: key._pbx_api_call(call_id)._pbx_api_json())

    @http.route(f"{BASE}/calls/<int:call_id>/recording", methods=["GET"], **ROUTE)
    def get_recording(self, call_id, **kw):
        def run(key):
            call = key._pbx_api_call(call_id)
            # private recordings are never served to the API (same answer as none)
            if not call._pbx_api_recording_available():
                raise PbxApiError(404, "no_recording", "This call has no recording")
            try:
                return stream_recording(key.env, call), 200
            except NotFound:
                raise PbxApiError(404, "no_recording", "This call has no recording") from None

        return self._serve(run)

    @http.route(f"{BASE}/lines", methods=["GET"], **ROUTE)
    def lines(self, **kw):
        return self._serve(lambda key: key._pbx_api_lines())

    @http.route(f"{BASE}/agents", methods=["GET"], **ROUTE)
    def agents(self, **kw):
        team = request.httprequest.args.get("team")
        return self._serve(lambda key: key._pbx_api_agents(team))
