# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo.tests import tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestReassignWizard(PbxTelephonyCase):
    def _wizard(self, **vals):
        vals.setdefault("from_user_id", self.sales_user.id)
        vals.setdefault("reason", "left the company")
        return self.env["pbx.telephony.reassign.wizard"].with_user(self.manager).create(vals)

    def test_transfer(self):
        other_phone = "+919876520006"
        self._touch(self.sales_user, days_ago=5)
        self._touch(self.sales_user, days_ago=5, phone=other_phone)
        existing = self._touch(self.care_user, days_ago=50)  # colleague already knows customer
        self.did_shared.pool_user_ids = [(4, self.sales_user.id)]
        self.sales_user.pbx_default_did_id = self.did_shared
        wiz = self._wizard(action="transfer", to_user_id=self.care_user.id)
        self.assertEqual(wiz.affinity_count, 2)
        self.assertEqual(wiz.did_count, 1)
        wiz.action_confirm()
        self.assertFalse(self.Affinity.search([("user_id", "=", self.sales_user.id)]))
        care = self.Affinity.search([("user_id", "=", self.care_user.id)])
        self.assertEqual(len(care), 2)
        self.assertIn(existing, care)
        self.assertEqual(existing.contact_count, 2)
        self.assertEqual(self.did_dedicated.user_id, self.care_user)
        self.assertIn(self.did_shared, self.care_user.pbx_did_pool_ids)
        self.assertFalse(self.sales_user.pbx_did_pool_ids)
        self.assertFalse(self.sales_user.pbx_default_did_id)
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.care_user.id)
        # unknown callers on the dedicated DID now ring the colleague
        res = self.Affinity.resolve_owner("9000000000", self.did_dedicated.number)
        self.assertEqual(res["owner_user_id"], self.care_user.id)

    def test_release(self):
        self._touch(self.sales_user, days_ago=5)
        wiz = self._wizard(action="release", release_team_id=self.team_care.id)
        wiz.action_confirm()
        self.assertFalse(self.Affinity.search([("user_id", "=", self.sales_user.id)]))
        self.assertTrue(
            self.Affinity.with_context(active_test=False).search(
                [("user_id", "=", self.sales_user.id), ("active", "=", False)]
            )
        )
        self.assertEqual(self.did_dedicated.mode, "shared")
        self.assertFalse(self.did_dedicated.user_id)
        self.assertEqual(self.did_dedicated.team_id, self.team_care)
        # released portfolio: known customer now routes by DID again
        res = self.Affinity.resolve_owner(self.phone, self.did_dedicated.number)
        self.assertEqual(res["reason"], "did_shared")
        self.assertEqual(res["extension"], "420")
        # and a new conversation re-creates ownership for the new person
        self._touch(self.tele_user, days_ago=0)
        res = self.Affinity.resolve_owner(self.phone, self.did_dedicated.number)
        self.assertEqual(res["owner_user_id"], self.tele_user.id)

    def test_transfer_requires_colleague(self):
        wiz = self._wizard(action="transfer")
        with self.assertRaises(Exception):
            wiz.action_confirm()
