# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""SIP trunks; the password stays with Settings administrators."""

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestTrunk(PbxTelephonyCase):
    def test_carrier_record_ready_and_dids_link(self):
        carrier = self.env.ref("pbx_telephony.trunk_carrier")
        self.assertEqual((carrier.provider, carrier.state, carrier.pbx_trunk_name), ("carrier", "draft", "Carrier"))
        self.did_shared.trunk_id = carrier
        self.assertEqual(carrier.did_count, 1)

    def test_password_for_settings_admins_only(self):
        carrier = self.env.ref("pbx_telephony.trunk_carrier")
        carrier.sudo().write({"auth_type": "register", "username": "pbx", "password": "s3cret-x"})
        mgr = new_test_user(self.env, "trunk_mgr", groups="base.group_user,pbx_telephony.group_manager")
        # a telephony manager sees the trunk but not the password
        self.assertEqual(carrier.with_user(mgr).username, "pbx")
        with self.assertRaises(AccessError):
            carrier.with_user(mgr).read(["password"])
        admin = new_test_user(self.env, "trunk_admin", groups="base.group_user,base.group_system")
        self.assertEqual(carrier.with_user(admin).password, "s3cret-x")
        # never in the chatter
        bodies = " ".join(carrier.message_ids.mapped(lambda m: str(m.body) + str(m.tracking_value_ids.mapped("new_value_char"))))
        self.assertNotIn("s3cret-x", bodies)
