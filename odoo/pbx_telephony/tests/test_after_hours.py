# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""After-hours message."""

from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import PbxTelephonyCase



def resp(data=None, status=200):
    r = MagicMock(status_code=status)
    r.json.return_value = data or {}
    r.raise_for_status.return_value = None
    return r


@tagged("post_install", "-at_install", "pbx_telephony")
class TestAfterHours(PbxTelephonyCase):
    def setUp(self):
        super().setUp()
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.after_hours_enabled", "True")
        icp.set_param("pbx_telephony.after_hours_sound", "tts/0123456789abcdef")
        self.Router = self.env["pbx.telephony.router"]
        patcher = patch.object(type(self.Router), "_pbx_is_after_hours", return_value=True)
        self.closed = patcher.start()
        self.addCleanup(patcher.stop)

    def test_unknown_caller_on_shared_number_hears_message(self):
        res = self.Affinity.resolve_owner("9000000000", self.did_shared.number)
        self.assertEqual((res["target_type"], res["reason"], res["vm_sound"]),
                         ("voicemail", "after_hours", "tts/0123456789abcdef"))
        res = self.Affinity.resolve_owner("9000000000", "+911111111111")  # unknown number too
        self.assertEqual(res["reason"], "after_hours")

    def test_known_caller_and_dedicated_number_unchanged(self):
        self._touch(self.tele_user, days_ago=5)
        res = self.Affinity.resolve_owner("090000-12345", self.did_shared.number)
        self.assertEqual(res["reason"], "affinity")
        res = self.Affinity.resolve_owner("9000000000", self.did_dedicated.number)
        self.assertEqual(res["reason"], "did_dedicated")

    def test_office_hours_or_switched_off(self):
        self.closed.return_value = False
        self.assertEqual(self.Affinity.resolve_owner("9000000000", self.did_shared.number)["reason"],
                         "did_shared")
        self.closed.return_value = True
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.after_hours_enabled", False)
        self.assertEqual(self.Affinity.resolve_owner("9000000000", self.did_shared.number)["reason"],
                         "did_shared")

    def test_no_voice_file_no_message(self):
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.after_hours_sound", False)
        self.assertEqual(self.Affinity.resolve_owner("9000000000", self.did_shared.number)["reason"],
                         "did_shared")

    def test_render_button_stores_sound(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://pbx.test:8765")
        icp.set_param("pbx_telephony.recording_secret", "s3")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        settings = self.env["res.config.settings"].create(
            {"pbx_telephony_after_hours_text": "We are closed <now>. Please leave a message."})
        r = MagicMock(status_code=200, content=b"x")
        r.json.return_value = {"ok": True, "sound": "tts/aaaaaaaaaaaaaaaa"}
        with patch("requests.post", return_value=r) as post:
            settings.action_pbx_render_after_hours()
        self.assertEqual(post.call_args.kwargs["json"], {"text": "We are closed now . Please leave a message."})
        self.assertEqual(post.call_args.args[0], "http://pbx.test:8765/tts")
        self.assertEqual(icp.get_param("pbx_telephony.after_hours_sound"), "tts/aaaaaaaaaaaaaaaa")
