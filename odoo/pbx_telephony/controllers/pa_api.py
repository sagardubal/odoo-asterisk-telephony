# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""API for the PA player agent on the Raspberry Pi.

Every request: ``Authorization: Bearer <device key>`` (PA > Players > New key).

GET  /pbx_pa/api/v1/config        schedules + audio list (+ config_version)
GET  /pbx_pa/api/v1/audio/<id>    the audio file (only audio this player uses)
POST /pbx_pa/api/v1/heartbeat     {version, playing, status, played: [...],
                                    durations: [...]} -> {commands, config_version}
"""

import base64
import json

from odoo import http
from odoo.http import request

MAX_BODY = 256 * 1024


def _json(data, status=200):
    return request.make_response(
        json.dumps(data), status=status,
        headers=[("Content-Type", "application/json"), ("Cache-Control", "no-store")],
    )


class PbxPaApi(http.Controller):
    def _device(self):
        auth = request.httprequest.headers.get("Authorization", "")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return request.env["pbx.pa.device"].sudo()._pbx_pa_from_key(key)

    @http.route("/pbx_pa/api/v1/config", type="http", auth="none", methods=["GET"],
                csrf=False, save_session=False)
    def config(self, **kw):
        device = self._device()
        if not device:
            return _json({"error": "unauthorized"}, 401)
        return _json(device._pbx_pa_config())

    @http.route("/pbx_pa/api/v1/audio/<int:audio_id>", type="http", auth="none",
                methods=["GET"], csrf=False, save_session=False)
    def audio(self, audio_id, **kw):
        device = self._device()
        if not device:
            return _json({"error": "unauthorized"}, 401)
        schedules = device._pbx_pa_schedules()
        allowed = set((schedules.item_ids | schedules.chime_id).ids)
        commands = request.env["pbx.pa.command"].sudo().search(
            [("device_id", "=", device.id), ("state", "in", ("pending", "sent"))])
        allowed |= set((commands.audio_ids | commands.chime_id).ids)
        audio = request.env["pbx.pa.audio"].sudo().browse(audio_id).exists()
        if not audio or audio.id not in allowed or audio.source != "file" or not audio.data:
            return _json({"error": "not_found"}, 404)
        raw = base64.b64decode(audio.data)
        return request.make_response(raw, headers=[
            ("Content-Type", "application/octet-stream"),
            ("Content-Length", str(len(raw))),
            ("X-Checksum-Sha256", audio.checksum or ""),
            ("Content-Disposition", 'attachment; filename="audio-%d"' % audio.id),
        ])

    @http.route("/pbx_pa/api/v1/heartbeat", type="http", auth="none", methods=["POST"],
                csrf=False, save_session=False, readonly=False)
    def heartbeat(self, **kw):
        device = self._device()
        if not device:
            return _json({"error": "unauthorized"}, 401)
        body = request.httprequest.get_data(cache=True)
        if len(body) > MAX_BODY:
            return _json({"error": "too_large"}, 413)
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return _json({"error": "bad_json"}, 400)
        return _json(device._pbx_pa_heartbeat(payload, ip=request.httprequest.remote_addr))
