# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta

from odoo import fields
from odoo.tests import new_test_user
from odoo.tests.common import TransactionCase


INDIA_FORWARD_RULE = r"^\+91[6-9]\d{9}$"


def configure_india(env):
    """The tests use Indian numbers: country code 91, forwarding to Indian mobiles only."""
    icp = env["ir.config_parameter"].sudo()
    icp.set_param("pbx_telephony.default_country_code", "91")
    icp.set_param("pbx_telephony.forward_number_regex", INDIA_FORWARD_RULE)
    env.company.sudo().country_id = env.ref("base.in")


class PbxTelephonyCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        icp = cls.env["ir.config_parameter"].sudo()
        configure_india(cls.env)
        icp.set_param("pbx_telephony.window_days", "180")
        icp.set_param("pbx_telephony.min_talk_seconds", "20")
        icp.set_param("pbx_telephony.ring_seconds", "20")
        icp.set_param("pbx_telephony.default_queue", "499")
        icp.set_param("pbx_telephony.route_token", "test-token")
        icp.set_param("pbx_telephony.allowed_ips", "")
        # CRM setting "Multi Teams": otherwise joining a team archives the
        # user's other memberships.
        icp.set_param("sales_team.membership_multi", True)
        # Tests may run on a copy of a live database (Alice on 139 / 99136,
        # the shared desk 117 ...): free the numbers the tests use first.
        numbers = ["117", "119", "136", "139", "150", "201", "301", "302", "401", "339", "777",
                   "99136", "991361", "991171", "991172"]
        users = cls.env["res.users"].with_context(active_test=False)
        users.search([("pbx_extension", "in", numbers)]).write({"pbx_extension": False})
        users.search([("voip_username", "in", numbers)]).write({"voip_username": False})
        cls.env["pbx.telephony.device"].with_context(active_test=False).search(
            [("extension", "in", numbers)]).unlink()
        Team = cls.env["crm.team"]
        cls.team_sales = Team.create(
            {"name": "Sales West", "pbx_team_kind": "sales", "pbx_queue_extension": "400"}
        )
        cls.team_tele = Team.create(
            {"name": "Tele Sales", "pbx_team_kind": "tele_sales", "pbx_queue_extension": "410"}
        )
        cls.team_care = Team.create(
            {"name": "Customer Care", "pbx_team_kind": "customer_care", "pbx_queue_extension": "420"}
        )
        cls.sales_user = cls._make_user("sales1", "201", cls.team_sales)
        cls.tele_user = cls._make_user("tele1", "301", cls.team_tele)
        cls.tele_user2 = cls._make_user("tele2", "302", cls.team_tele)
        cls.care_user = cls._make_user("care1", "401", cls.team_care)
        Emp = cls.env["hr.employee"]
        cls.tele_emp = Emp.create({"name": "Tele One", "user_id": cls.tele_user.id})
        cls.tele2_emp = Emp.create({"name": "Tele Two", "user_id": cls.tele_user2.id})
        cls.sales_emp = Emp.create({"name": "Sales One", "user_id": cls.sales_user.id})
        cls.manager = new_test_user(
            cls.env, "telmgr", groups="base.group_user,pbx_telephony.group_manager"
        )
        Did = cls.env["pbx.telephony.did"]
        cls.did_dedicated = Did.create(
            {"number": "09876520010", "name": "Sales1 direct", "mode": "dedicated",
             "user_id": cls.sales_user.id, "team_id": cls.team_sales.id}
        )
        cls.did_shared = Did.create(
            {"number": "+91 98765 20004", "name": "Tele line", "mode": "shared",
             "team_id": cls.team_tele.id}
        )
        cls.did_care = Did.create(
            {"number": "9876500001", "name": "Customer care", "line_type": "gsm",
             "mode": "shared", "team_id": cls.team_care.id}
        )
        cls.customer = cls.env["res.partner"].create(
            {"name": "Acme Traders", "mobile": "90000 12345"}
        )
        cls.phone = "+919000012345"
        # Tests may run on a copy of a live database: start from a clean slate
        # for the numbers used here.
        cls.env["pbx.telephony.affinity"].with_context(active_test=False).search(
            [("phone", "in", [cls.phone, "+919876520006"])]
        ).unlink()
        # ... and for the device numbers the tests use (a live database has
        # Alice's real 139 / 339 / 99136 devices)
        cls.env["pbx.telephony.device"].with_context(active_test=False).search(
            [("extension", "in", ["119", "136", "139", "150", "339", "777", "99136"])]
        ).unlink()
        cls.Affinity = cls.env["pbx.telephony.affinity"]
        cls.Router = cls.env["pbx.telephony.router"]

    @classmethod
    def _make_user(cls, login, ext, team):
        user = new_test_user(cls.env, login, groups="base.group_user")
        user.write({"pbx_extension": ext})
        cls.env["crm.team.member"].create({"crm_team_id": team.id, "user_id": user.id})
        return user

    def _touch(self, user, days_ago, direction="inbound", phone=None):
        when = fields.Datetime.now() - timedelta(days=days_ago)
        return self.Affinity._pbx_touch(
            phone or self.phone, user, when, direction, partner=self.customer, duration=60
        )


def public_recordings(env, users):
    """Private recordings are on by default; tests of the play
    paths that predate them make these users Phone Users with it off."""
    Person = env["pbx.telephony.person"].sudo().with_context(pbx_no_sync=True,
                                                              active_test=False)
    for user in users:
        person = Person.search([("user_id", "=", user.id)], limit=1)
        if person:
            person.private_recordings = False
        else:
            Person.create({"user_id": user.id, "private_recordings": False})
