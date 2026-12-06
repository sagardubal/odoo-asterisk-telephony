# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Call analysis API links.

Both URLs carry a one-off secret made when the call was sent for analysis
(only its SHA-256 is stored) and stop working after 48 hours:

  GET  /pbx_telephony/analysis/<token>/recording   the call's audio
  POST /pbx_telephony/analysis/<token>/result      JSON result from the API
"""

import json
import logging

from werkzeug.exceptions import NotFound

from odoo import SUPERUSER_ID, api, http
from odoo.http import Response, request

from .main import stream_recording

_logger = logging.getLogger(__name__)


class PbxCallAnalysis(http.Controller):
    def _call(self, token):
        env = api.Environment(request.env.cr, SUPERUSER_ID, {})
        return env["voip.call"]._pbx_analysis_call(token)

    @http.route("/pbx_telephony/analysis/<string:token>/recording", type="http", auth="none",
                methods=["GET"], csrf=False, save_session=False)
    def recording(self, token, **kw):
        call = self._call(token)
        if not call or not call.pbx_has_recording:
            raise NotFound()
        _logger.info("pbx_telephony: analysis API fetched the recording of call %s", call.id)
        return stream_recording(call.env, call)

    @http.route("/pbx_telephony/analysis/<string:token>/result", type="http", auth="none",
                methods=["POST"], csrf=False, save_session=False)
    def result(self, token, **kw):
        call = self._call(token)
        if not call:
            return Response(json.dumps({"ok": False, "error": "unknown or expired link"}),
                            status=404, content_type="application/json")
        try:
            data = json.loads(request.httprequest.get_data(as_text=True) or "{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return Response(json.dumps({"ok": False, "error": "bad json"}), status=400,
                            content_type="application/json")
        call._pbx_store_analysis(data)
        _logger.info("pbx_telephony: analysis result stored for call %s", call.id)
        return Response(json.dumps({"ok": True, "call_id": call.id}), status=200,
                        content_type="application/json")
