# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""where a person's calls ring (phone menu), sent to the PBX."""

from contextlib import contextmanager
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase
from .test_extensions import FakePbx

NUMBERS = ["761", "762", "98761", "99761"]


@tagged("post_install", "-at_install", "pbx_telephony")
class TestRingMode(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Person = cls.env["pbx.telephony.person"]
        cls.env["pbx.telephony.extension"].with_context(active_test=False).search(
            [("number", "in", NUMBERS)]).unlink()
        cls.user = new_test_user(cls.env, "ring_dave", groups="base.group_user", name="Ring Dave")
        cls.emp = cls.env["hr.employee"].create(
            {"name": "Ring Dave", "user_id": cls.user.id, "mobile_phone": "+91 98765 20012"})

    def setUp(self):
        super().setUp()
        self.fake = FakePbx([])  # one fake PBX per test: numbers persist across pushes

    @contextmanager
    def pbx(self):
        fake = self.fake
        calls = []
        Api = type(self.env["pbx.telephony.pbx.api"])

        def fake_call(s, method, path, payload=None, params=None, timeout=15):
            calls.append((method, path, payload))
            if path == "/pbx/ringmode":
                return {"ok": True, "results": [{"ok": True, "number": i["number"]}
                                                for i in payload["items"]]}
            return {"ok": True}

        with patch.object(Api, "_pbx_list_extensions", lambda s, number=None: fake.list(number)), \
                patch.object(Api, "_pbx_apply", lambda s, actions: fake.apply(actions)), \
                patch.object(Api, "_pbx_call", fake_call):
            yield calls

    def _person(self):
        with self.pbx():
            return self.Person.create({"user_id": self.user.id, "voip_number": "761",
                                       "odoo_number": "99761", "linphone_number": "98761"})

    def test_keys_devices_mobile(self):
        person = self._person()
        self.assertEqual(person.ring_mode, "office")
        self.assertEqual(person._pbx_ring_keys(), ["761"])
        self.assertEqual(person._pbx_ring_devices(),
                         "Local/99761@ring-device/n&Local/98761@ring-device/n")
        self.assertEqual(person._pbx_ring_mobile(), "919876520012")

    def test_set_mode_pushes_and_number_change_moves_it(self):
        person = self._person()
        with self.pbx() as calls:
            person.ring_mode = "away"
        ring = [c for c in calls if c[1] == "/pbx/ringmode"]
        self.assertEqual(len(ring), 1)
        self.assertEqual(ring[0][2]["items"], [{
            "number": "761", "mode": "away", "mobile": "919876520012",
            "devices": "Local/99761@ring-device/n&Local/98761@ring-device/n"}])
        with self.pbx() as calls:
            person.voip_number = "762"
        items = next(c[2]["items"] for c in calls if c[1] == "/pbx/ringmode")
        self.assertEqual([(i["number"], i["mode"]) for i in items], [("761", "office"), ("762", "away")])
        # back at office: nothing more to re-send on a number change
        with self.pbx() as calls:
            person.ring_mode = "office"
            person.odoo_number = False
        self.assertEqual(len([c for c in calls if c[1] == "/pbx/ringmode"]), 1)

    def test_mobile_modes_need_a_mobile(self):
        person = self._person()
        self.emp.mobile_phone = "N/A"
        with self.pbx(), self.assertRaises(UserError):
            person.ring_mode = "mobile"
        # away still works with Odoo / app devices only (no mobile leg)
        with self.pbx() as calls:
            person.ring_mode = "away"
        items = next(c[2]["items"] for c in calls if c[1] == "/pbx/ringmode")
        self.assertEqual(items[0]["mobile"], "")

    def test_phone_menu_rpc(self):
        self._person()
        Users = self.env["res.users"].with_user(self.user)
        state = Users.pbx_telephony_get_state()
        self.assertEqual(state["ring_mode"], "office")
        self.assertEqual([m[0] for m in state["ring_modes"]], ["office", "away", "mobile", "dnd"])
        self.assertEqual(state["ring_mobile"], "+91 98 xxx 012")
        with self.pbx():
            state = Users.pbx_set_ring_mode("dnd")
        self.assertEqual(state["ring_mode"], "dnd")
        with self.assertRaises(UserError):
            Users.pbx_set_ring_mode("holiday")

    def test_router_sends_away_owner_through_the_pbx(self):
        person = self._person()
        Router = self.env["pbx.telephony.router"]
        row = {"user_id": self.user.id, "extension": "761", "forward": True,
               "mobile": "+919876520012", "owner_name": "Ring Dave"}
        res = Router._user_target(row, "affinity", stages=2)
        self.assertNotIn("from-internal", res["ring_targets"])
        with self.pbx():
            person.ring_mode = "away"
        res = Router._user_target(row, "affinity", stages=2)
        self.assertEqual(res["ring_targets"], "Local/761@from-internal/n")
        self.assertEqual(res["forward_mobile"], "")
        self.assertEqual(res["ring_targets2"], "")
        self.assertGreaterEqual(res["ring_seconds"], 60)
        self.assertEqual(res["reason"], "affinity+away")
