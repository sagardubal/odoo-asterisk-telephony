# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""listen in to a live call from the Phone Board."""

from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestBoardListen(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.boss = new_test_user(cls.env, "listen_boss", name="Listen Boss",
                                 groups="base.group_user,pbx_telephony.group_dashboard")
        cls.env["pbx.telephony.person"].with_context(pbx_no_push=True, pbx_no_sync=True).create(
            {"user_id": cls.boss.id, "odoo_number": "99771", "voip_number": "771"})
        cls.Ext = cls.env["pbx.telephony.extension"]

    def _call(self, mode="listen", device="99771"):
        calls = []
        Api = type(self.env["pbx.telephony.pbx.api"])

        def fake(s, method, path, payload=None, params=None, timeout=15):
            calls.append((method, path, payload))
            return {"ok": True}

        with patch.object(Api, "_pbx_call", fake):
            self.Ext.with_user(self.boss).pbx_phone_board_listen("PJSIP/211-0000a1b2", mode, device)
        return calls

    def test_needs_the_right(self):
        with self.assertRaises(AccessError):
            self._call()
        data = self.Ext.with_user(self.boss).pbx_phone_board()
        self.assertFalse(data["can_listen"])
        self.assertEqual([d["number"] for d in data["listen_devices"]], ["99771", "771"])

    def test_listen_rings_own_phone_and_logs(self):
        self.boss.groups_id = [(4, self.env.ref("pbx_telephony.group_listen").id)]
        calls = self._call("whisper")
        self.assertEqual(calls, [("POST", "/pbx/spy", {"channel": "PJSIP/211-0000a1b2", "listener": "99771",
                                                        "mode": "whisper", "label": "211"})])
        log = self.env["pbx.telephony.audit"].sudo().search([("action", "=", "listen")], limit=1)
        self.assertEqual(log.user_id, self.boss)
        self.assertIn("Whispered", log.summary)
        self.assertIn("99771", log.summary)
        with self.assertRaises(UserError):
            self._call(device="100")  # not one of my phones
        with self.assertRaises(UserError):
            self._call(mode="record")
