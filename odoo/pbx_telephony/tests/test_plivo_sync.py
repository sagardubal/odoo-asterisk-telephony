# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import PbxTelephonyCase

GET = "odoo.addons.pbx_telephony.models.pbx_telephony_did.requests.get"


def _page(numbers, has_next):
    resp = MagicMock(status_code=200)
    resp.json.return_value = {
        "meta": {"limit": 20, "next": "/next" if has_next else None},
        "objects": [{"number": n, "alias": a} for n, a in numbers],
    }
    return resp


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPlivoSync(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.plivo_auth_id", "MAFAKEID")
        icp.set_param("pbx_telephony.plivo_auth_token", "fake-token")
        cls.Did = cls.env["pbx.telephony.did"]
        # did_shared (+919876520004) is a Plivo DID still on the account,
        # did_dedicated (+919876520010) has been released on Plivo.

    def test_sync_creates_missing_and_retires_removed(self):
        pages = [
            _page([("919876520004", "Tele line"), ("918000000001", "New A")], True),
            _page([("918000000002", None)], False),
        ]
        with patch(GET, side_effect=pages) as get:
            res = self.Did.with_user(self.manager)._pbx_sync_plivo()
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["offset"], 2)
        self.assertEqual(get.call_args_list[0].kwargs["auth"], ("MAFAKEID", "fake-token"))
        self.assertEqual(res, {"remote": 3, "created": 2, "retired": 1, "reactivated": 0})
        new = self.Did.search([("number", "=", "+918000000001")])
        self.assertEqual(
            (new.name, new.line_type, new.mode, new.state, new.user_id, new.team_id),
            ("New A", "plivo", "shared", "active", self.env["res.users"], self.env["crm.team"]),
        )
        # removed number: retired with reason, owner/mode untouched, not deleted
        self.assertEqual(self.did_dedicated.state, "retired")
        self.assertEqual(self.did_dedicated.mode, "dedicated")
        self.assertEqual(self.did_dedicated.user_id, self.sales_user)
        log = self.env["pbx.telephony.did.log"].search([("did_id", "=", self.did_dedicated.id)])
        self.assertEqual(log.reason, "Removed from Plivo account")
        # existing kept as is; GSM numbers never retired by the sync
        self.assertEqual(self.did_shared.state, "active")
        self.assertEqual(self.did_care.state, "active")
        # unknown caller on a teamless shared DID -> default queue
        route = self.Affinity.resolve_owner("9111111111", "+918000000001")
        self.assertEqual(route["extension"], "499")

    def test_second_run_is_idempotent(self):
        page = [("919876520004", "Tele line"), ("918000000001", "New A")]
        with patch(GET, side_effect=[_page(page, False), _page(page, False)]):
            self.Did._pbx_sync_plivo()
            res = self.Did._pbx_sync_plivo()
        self.assertEqual(res, {"remote": 2, "created": 0, "retired": 0, "reactivated": 0})

    def test_empty_or_failed_answer_retires_nothing(self):
        with patch(GET, return_value=_page([], False)):
            res = self.Did._pbx_sync_plivo()
        self.assertEqual(res["retired"], 0)
        self.assertEqual(self.did_dedicated.state, "active")
        bad = MagicMock(status_code=401)
        with patch(GET, return_value=bad), self.assertRaises(UserError):
            self.Did._pbx_sync_plivo()
        self.assertEqual(self.did_dedicated.state, "active")
        with patch(GET, return_value=bad), mute_logger(
            "odoo.addons.pbx_telephony.models.pbx_telephony_did"
        ):
            self.Did._cron_sync_plivo()  # never raises

    def test_missing_credentials(self):
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.plivo_auth_token", False)
        with patch(GET) as get, self.assertRaises(UserError):
            self.Did._pbx_sync_plivo()
        get.assert_not_called()

    def test_action_returns_notification(self):
        with patch(GET, return_value=_page([("919876520004", "")], False)):
            action = self.Did.with_user(self.manager).action_sync_plivo()
        self.assertEqual(action["tag"], "display_notification")

    def test_credentials_admin_only(self):
        # a telephony manager who is not a system admin never sees them
        fields = self.env["res.config.settings"].with_user(self.manager).fields_get()
        self.assertNotIn("pbx_telephony_plivo_auth_token", fields)
        self.assertNotIn("pbx_telephony_plivo_auth_id", fields)

    def test_reappearing_number_reactivated_only_if_sync_retired_it(self):
        # did_dedicated retired by the sync; did_shared retired by a manager
        with patch(GET, return_value=_page([("919876520004", "")], False)):
            self.Did._pbx_sync_plivo()
        self.assertEqual(self.did_dedicated.state, "retired")
        self.did_shared._pbx_set_state("retired", "spam complaints")
        both = [("919876520010", ""), ("919876520004", "")]
        with patch(GET, return_value=_page(both, False)):
            res = self.Did._pbx_sync_plivo()
        self.assertEqual(res["reactivated"], 1)
        self.assertEqual(self.did_dedicated.state, "active")
        self.assertEqual(self.did_shared.state, "retired")
        log = self.env["pbx.telephony.did.log"].search(
            [("did_id", "=", self.did_dedicated.id)], order="id desc", limit=1
        )
        self.assertEqual(log.reason, "Back on Plivo account")
