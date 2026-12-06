# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestResolveOwner(PbxTelephonyCase):
    def test_did_normalised_and_unique(self):
        self.assertEqual(self.did_dedicated.number, "+919876520010")
        self.assertEqual(self.did_shared.number, "+919876520004")
        with self.assertRaises(Exception), self.cr.savepoint(), mute_logger("odoo.sql_db"):
            self.env["pbx.telephony.did"].create(
                {"number": "+919876520010", "mode": "shared", "team_id": self.team_tele.id}
            )

    def test_team_priority_defaults_from_kind(self):
        self.assertEqual(self.team_sales.pbx_priority, 100)
        self.assertEqual(self.team_tele.pbx_priority, 10)

    def test_unknown_caller_dedicated_did_rings_owner(self):
        res = self.Affinity.resolve_owner("9000000000", "+919876520010")
        self.assertEqual(res["target_type"], "user")
        self.assertEqual(res["extension"], "201")
        self.assertEqual(res["owner_user_id"], self.sales_user.id)
        self.assertEqual(res["fallback_queue"], "400")
        self.assertEqual(res["reason"], "did_dedicated")

    def test_unknown_caller_shared_did_rings_team(self):
        res = self.Affinity.resolve_owner("9000000000", "9876520004")
        self.assertEqual(res["target_type"], "team")
        self.assertEqual(res["extension"], "410")
        self.assertEqual(res["owner_user_id"], 0)
        self.assertEqual(res["reason"], "did_shared")

    def test_unknown_did_default_queue(self):
        res = self.Affinity.resolve_owner("9000000000", "+911111111111")
        self.assertEqual(res["target_type"], "team")
        self.assertEqual(res["extension"], "499")
        self.assertEqual(res["reason"], "default")
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.default_queue", "")
        res = self.Affinity.resolve_owner("9000000000", "+911111111111")
        self.assertEqual(res["target_type"], "voicemail")

    def test_known_caller_any_did_goes_to_last_spoke(self):
        self._touch(self.tele_user, days_ago=5)
        for did in ("+919876520010", "+919876500001", "+911111111111", ""):
            res = self.Affinity.resolve_owner("090000-12345", did)
            self.assertEqual(res["owner_user_id"], self.tele_user.id, did)
            self.assertEqual(res["extension"], "301")
            self.assertEqual(res["reason"], "affinity")

    def test_staff_caller_routes_like_new_caller(self):
        self._touch(self.tele_user, days_ago=5)
        self.env["hr.employee"].create({"name": "Staff Mobile", "private_phone": "90000 12345"})
        res = self.Affinity.resolve_owner("090000-12345", self.did_shared.number)
        self.assertEqual(res["reason"], "did_shared")
        self.assertEqual(res["owner_user_id"], 0)

    def test_most_recent_wins_within_same_priority(self):
        self._touch(self.tele_user, days_ago=30)
        self._touch(self.tele_user2, days_ago=3, direction="outbound")
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.tele_user2.id)

    def test_window_180_days(self):
        self._touch(self.tele_user, days_ago=181)
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["reason"], "did_shared")
        self._touch(self.tele_user, days_ago=179)
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.tele_user.id)
        # configurable
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.window_days", "30")
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["reason"], "did_shared")

    def test_sales_beats_more_recent_tele(self):
        self._touch(self.sales_user, days_ago=100)
        self._touch(self.tele_user, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.sales_user.id)
        self.assertEqual(res["fallback_queue"], "400")

    def test_sales_outside_window_does_not_beat_tele(self):
        self._touch(self.sales_user, days_ago=200)
        self._touch(self.tele_user, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.tele_user.id)

    def test_touch_never_moves_backwards(self):
        aff = self._touch(self.tele_user, days_ago=1)
        last = aff.last_contact
        self._touch(self.tele_user, days_ago=50)
        self.assertEqual(aff.last_contact, last)
        self.assertEqual(aff.contact_count, 2)

    def test_retired_did_still_routes_inbound(self):
        self.did_dedicated._pbx_set_state("retired", "number spam-labelled")
        self.assertFalse(self.did_dedicated.outbound_allowed)
        res = self.Affinity.resolve_owner("9000000000", self.did_dedicated.number)
        self.assertEqual(res["owner_user_id"], self.sales_user.id)
        log = self.env["pbx.telephony.did.log"].search([("did_id", "=", self.did_dedicated.id)])
        self.assertEqual(log.event, "retire")
        self.assertEqual(log.reason, "number spam-labelled")

    def test_state_change_requires_reason(self):
        with self.assertRaises(Exception):
            self.did_shared._pbx_set_state("flagged", "  ")

    def test_archived_owner_skipped(self):
        self._touch(self.sales_user, days_ago=2)
        self._touch(self.tele_user, days_ago=1)
        self.sales_user.active = False
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.tele_user.id)

    def test_forward_to_mobile(self):
        self._touch(self.tele_user, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["forward_mobile"], "")
        self.tele_emp.mobile_phone = "99929 00000"
        self.tele_user.pbx_forward_to_mobile = True
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["forward_mobile"], "+919992900000")
        self.assertEqual(res["ring_seconds"], 20)
        self.assertEqual(res["fallback_queue"], "410")

    def test_forward_toggle_rpc_as_employee(self):
        Users = self.env["res.users"].with_user(self.tele_user)
        with self.assertRaises(Exception):
            Users.pbx_set_forward_to_mobile(True)  # no personal mobile yet
        self.tele_user.with_user(self.tele_user).write({"pbx_forward_mobile": "9992900000"})
        self.assertEqual(self.tele_emp.mobile_phone, "+919992900000")
        state = Users.pbx_set_forward_to_mobile(True)
        self.assertTrue(state["forward_to_mobile"])
        self.assertTrue(self.tele_user.pbx_forward_to_mobile)

    def test_outbound_pool_switch_and_flag(self):
        user = self.tele_user
        self.did_shared.pool_user_ids = [(4, user.id)]
        self.did_care.pool_user_ids = [(4, user.id)]
        user.pbx_default_did_id = self.did_shared
        res = self.Router.outbound_caller_id("301")
        self.assertEqual(res["caller_id"], self.did_shared.number)
        Users = self.env["res.users"].with_user(user)
        with self.assertRaises(Exception):
            Users.pbx_switch_outbound_did(self.did_care.id, "")
        with self.assertRaises(Exception):
            Users.pbx_switch_outbound_did(self.did_dedicated.id, "not mine")
        Users.pbx_switch_outbound_did(self.did_care.id, "customer asked for care number", "9000012345")
        state = Users.pbx_telephony_get_state()
        self.assertEqual(state["current_did_id"], self.did_care.id)
        self.assertTrue(state["next_call_only"])
        log = self.env["pbx.telephony.did.log"].search([("event", "=", "switch")])
        self.assertEqual(log.user_id, user)
        self.assertEqual(log.from_did_id, self.did_shared)
        self.assertEqual(log.phone, self.phone)
        self.assertFalse(log.used_date)
        # peek does not consume
        res = self.Router.outbound_caller_id("301", consume=False)
        self.assertEqual(res["caller_id"], self.did_care.number)
        # the next call uses it ...
        res = self.Router.outbound_caller_id("301")
        self.assertEqual(res["caller_id"], self.did_care.number)
        self.assertEqual(res["reason"], "next_call")
        self.assertTrue(log.used_date)
        # ... and the one after is back on the default
        res = self.Router.outbound_caller_id("301")
        self.assertEqual(res["caller_id"], self.did_shared.number)
        self.assertEqual(res["reason"], "ok")
        self.assertFalse(Users.pbx_telephony_get_state()["next_call_only"])
        # an outbound call_event also consumes it (PBX did not ask first)
        Users.pbx_switch_outbound_did(self.did_care.id, "again", "9000012345")
        self.Router.record_call_event(
            {"event": "answered", "direction": "outbound", "caller": "9000012345",
             "extension": "301", "duration": "5", "uniqueid": "nc-1"}
        )
        self.assertFalse(user.pbx_outbound_did_id)
        self.assertEqual(
            self.env["pbx.telephony.did.log"].search_count(
                [("event", "=", "switch"), ("used_date", "!=", False)]
            ),
            2,
        )
        # flagged number is dropped from outbound, falls back to default
        Users.pbx_switch_outbound_did(self.did_care.id, "third time", "9000012345")
        self.did_care._pbx_set_state("flagged", "carrier complaint")
        self.assertEqual(self.Router.outbound_caller_id("301")["caller_id"], self.did_shared.number)
        with self.assertRaises(Exception):
            Users.pbx_switch_outbound_did(self.did_care.id, "try again")

    def test_resolve_safe_never_raises(self):
        from unittest.mock import patch

        with patch.object(
            type(self.Router), "resolve", side_effect=RuntimeError("boom")
        ), mute_logger("odoo.addons.pbx_telephony.models.pbx_telephony_router"):
            res = self.Router.resolve_safe(self.phone, self.did_shared.number)
        self.assertEqual(res["reason"], "error")
        self.assertEqual(res["extension"], "499")

    def test_record_rules(self):
        self._touch(self.tele_user, days_ago=1)
        self._touch(self.sales_user, days_ago=1)
        mine = self.Affinity.with_user(self.tele_user).search([])
        self.assertEqual(mine.user_id, self.tele_user)
        allrecs = self.Affinity.with_user(self.manager).search([("phone", "=", self.phone)])
        self.assertEqual(len(allrecs), 2)
        self.assertFalse(self.env["pbx.telephony.did"].with_user(self.tele_user).search([]))
        self.did_shared.pool_user_ids = [(4, self.tele_user.id)]
        self.assertEqual(
            self.env["pbx.telephony.did"].with_user(self.tele_user).search([]), self.did_shared
        )


@tagged("post_install", "-at_install", "pbx_telephony")
class TestMultiTeamUser(PbxTelephonyCase):
    def test_precedence_defaults(self):
        self.assertEqual(self.team_tele.pbx_membership_precedence, 100)
        self.assertEqual(self.team_sales.pbx_membership_precedence, 50)

    def test_user_in_sales_and_tele_gets_tele_team(self):
        # sales_user joined Sales first; adding Tele makes Tele their team.
        self.assertEqual(self.sales_user.pbx_team_id, self.team_sales)
        self.env["crm.team.member"].create(
            {"crm_team_id": self.team_tele.id, "user_id": self.sales_user.id}
        )
        self.assertEqual(self.sales_user.pbx_team_id, self.team_tele)
        self.assertEqual(len(self.sales_user.crm_team_member_ids), 2)
        # fallback queue now comes from the Tele team
        self._touch(self.sales_user, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["owner_user_id"], self.sales_user.id)
        self.assertEqual(res["fallback_queue"], "410")

    def test_sales_owner_still_beats_dual_member(self):
        dual = self._make_user("dual1", "305", self.team_sales)
        self.env["crm.team.member"].create(
            {"crm_team_id": self.team_tele.id, "user_id": dual.id}
        )
        self.assertEqual(dual.pbx_team_id, self.team_tele)
        # dual (effective team Tele, priority 10) spoke yesterday,
        # a pure Sales owner (priority 100) spoke 60 days ago -> Sales owner.
        self._touch(self.sales_user, days_ago=60)
        self._touch(dual, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(res["owner_user_id"], self.sales_user.id)

    def test_leaving_tele_team_recomputes(self):
        member = self.env["crm.team.member"].create(
            {"crm_team_id": self.team_tele.id, "user_id": self.sales_user.id}
        )
        self.assertEqual(self.sales_user.pbx_team_id, self.team_tele)
        member.action_archive()
        self.assertEqual(self.sales_user.pbx_team_id, self.team_sales)


@tagged("post_install", "-at_install", "pbx_telephony")
class TestForwardingMobile(PbxTelephonyCase):
    def test_forward_number_filter_india_rule(self):
        from ..tools.phone import forward_number

        self.assertEqual(forward_number("98765 20011", self.env), "+919876520011")
        for junk in ("N/A", "redmi 15c5g", "Real me narzo", "022 2345 6789", "", None, "1401234567"):
            self.assertEqual(forward_number(junk, self.env), "", junk)

    def test_junk_work_mobile_is_never_forwarded(self):
        self._touch(self.tele_user, days_ago=1)
        self.tele_user.pbx_forward_to_mobile = True
        for junk in ("N/A", "redmi 15c5g", "Real me narzo", "02223456789"):
            self.tele_emp.mobile_phone = junk
            res = self.Affinity.resolve_owner(self.phone, "")
            self.assertEqual(res["forward_mobile"], "", junk)
        self.tele_emp.mobile_phone = "98765 20011"
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["forward_mobile"], "+919876520011")
        self.tele_user.pbx_forward_to_mobile = False
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["forward_mobile"], "")

    def test_toggle_refused_with_junk_number(self):
        self.tele_emp.mobile_phone = "redmi 15c5g"
        with self.assertRaises(Exception):
            self.env["res.users"].with_user(self.tele_user).pbx_set_forward_to_mobile(True)

    def test_colleagues_cannot_read_forwarding_number(self):
        self.tele_emp.mobile_phone = "9000077777"
        as_colleague = self.tele_user.with_user(self.sales_user)
        self.assertFalse(as_colleague.pbx_forward_mobile)
        self.assertFalse(
            self.tele_user.with_user(self.sales_user).read(["pbx_forward_mobile"])[0][
                "pbx_forward_mobile"
            ]
        )
        self.assertEqual(
            self.tele_user.with_user(self.tele_user).pbx_forward_mobile, "9000077777"
        )
        self.assertEqual(
            self.tele_user.with_user(self.manager).pbx_forward_mobile, "9000077777"
        )
        with self.assertRaises(Exception):
            self.tele_user.with_user(self.sales_user).read(["pbx_forward_mobile_shared"])
        with self.assertRaises(Exception):
            self.tele_user.with_user(self.sales_user).write({"pbx_forward_mobile": "9000000001"})

    def test_shared_forwarding_number_flag(self):
        self.tele_emp.mobile_phone = "9000077777"
        self.tele2_emp.mobile_phone = "+91 90000 77777"
        self.sales_emp.mobile_phone = "9000088888"
        Users = self.env["res.users"].with_user(self.manager)
        shared = Users.search([("pbx_forward_mobile_shared", "=", True)])
        self.assertIn(self.tele_user, shared)
        self.assertIn(self.tele_user2, shared)
        self.assertNotIn(self.sales_user, shared)
        self.assertEqual(self.tele_user.with_user(self.manager).pbx_forward_mobile_shared_count, 2)
        self.assertFalse(self.sales_user.with_user(self.manager).pbx_forward_mobile_shared)


class TestForwardMobileOnUserForm(PbxTelephonyCase):
    def _user_admin(self):
        admin = self._make_user("uadmin", "260", self.team_sales)
        admin.groups_id = [(4, self.env.ref("base.group_erp_manager").id),
                           (4, self.env.ref("base.group_system").id),
                           (4, self.env.ref("base.group_partner_manager").id)]
        return admin

    def test_create_user_without_employee_from_the_form(self):
        # 29 Sep 2026: "False has no employee record…" / "cannot change another
        # user's mobile" when creating a user (e.g. a bot user) in Settings
        from odoo.tests import Form
        admin = self._user_admin()
        with Form(self.env["res.users"].with_user(admin)) as form:
            form.name = "Lead Bot"
            form.login = "lead.bot@example.com"
        user = form.save()
        self.assertFalse(user.employee_ids)
        with Form(user.with_user(admin)) as form:
            form.name = "Lead Bot"

    def test_setting_mobile_without_employee_explains(self):
        user = self.env["res.users"].create({"name": "No Employee", "login": "noemp"})
        with self.assertRaisesRegex(UserError, "No Employee has no employee record"):
            user.write({"pbx_forward_mobile": "9990012345"})
        user.write({"pbx_forward_mobile": False})  # clearing is a no-op

    def test_user_admin_may_set_mobile(self):
        self.tele_user.with_user(self._user_admin()).write({"pbx_forward_mobile": "9990012345"})
        self.assertEqual(self.tele_emp.mobile_phone, "+919990012345")
