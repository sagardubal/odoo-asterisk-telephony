# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""forwarding by priority, call forwarding to mobile, outgoing numbers,
caller tune per number."""

import base64
import json

from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestDidForwarding(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Person = cls.env["pbx.telephony.person"].with_context(pbx_no_sync=True)
        Person.with_context(active_test=False).search(
            ["|", ("voip_number", "in", ["8871", "8872"]), ("analog_number", "=", "8873")]).unlink()
        # a desk + an analog (Matrix) phone; a person without a login
        cls.anna = Person.create({"user_id": cls.sales_user.id, "voip_number": "8871",
                                  "analog_number": "8873"})
        cls.guard = Person.create({"name": "Gate", "voip_number": "8872", "mobile": "99900 11111"})
        cls.Ring = cls.env["pbx.telephony.did.ring"]

    def _export(self, did):
        rows = [r for r in self.env["pbx.telephony.did"]._pbx_forwarding_export() if r["id"] == did.id]
        return rows[0] if rows else None

    def test_off_and_default_tune_not_exported(self):
        self.assertIsNone(self._export(self.did_shared))

    def test_priorities_people_team_extensions(self):
        self.did_shared.write({"fwd_enabled": True, "fwd_ring_seconds": 20, "fwd_ring_ids": [
            (0, 0, {"priority": 1, "person_id": self.anna.id}),
            (0, 0, {"priority": 1, "extension": "123"}),
            (0, 0, {"priority": 3, "team_id": self.team_tele.id}),
        ]})
        row = self._export(self.did_shared)
        self.assertEqual(row["did"], "9876520004")
        self.assertTrue(row["forward"])
        p1, p2 = row["stages"]  # priority 3 is the 2nd stage: empty priorities are skipped
        self.assertEqual(p1["targets"], "Local/8873@from-internal/n&Local/8871@ring-device/n"
                         "&Local/123@ring-device/n")
        self.assertIn("Local/301@ring-device/n", p2["targets"])  # team members
        self.assertIn("Local/302@ring-device/n", p2["targets"])
        self.assertEqual((p1["seconds"], p2["seconds"]), (20, 20))
        self.assertEqual(self.did_shared.fwd_summary,
                         f"P1: {self.anna.name}, 123; P3: Tele Sales")

    def test_person_side_adds_number_and_turns_rules_on(self):
        self.guard.write({"incoming_ring_ids": [(0, 0, {"did_id": self.did_care.id, "priority": 2})]})
        self.assertTrue(self.did_care.fwd_enabled)
        self.assertEqual(self.did_care.fwd_ring_ids.person_id, self.guard)
        self.assertEqual(self._export(self.did_care)["stages"][0]["targets"],
                         "Local/8872@ring-device/n")
        with self.assertRaises(Exception):  # same person twice on one number
            with self.env.cr.savepoint():
                self.Ring.create({"did_id": self.did_care.id, "person_id": self.guard.id})

    def test_line_checks(self):
        for vals in ({"priority": 6, "extension": "123"}, {"extension": "12a"},
                     {"extension": "123", "team_id": self.team_tele.id}, {}):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.Ring.create(dict(vals, did_id=self.did_shared.id))
        with self.assertRaises(ValidationError):
            self.did_shared.write({"fwd_enabled": True})  # nobody to ring
        with self.assertRaises(ValidationError):
            self.did_shared.write({"fwd_ring_seconds": 2})

    def test_call_forwarding_to_mobile(self):
        self.Ring.create({"did_id": self.did_shared.id, "person_id": self.anna.id})
        self.Ring.create({"did_id": self.did_shared.id, "person_id": self.guard.id})
        with self.assertRaises(ValidationError):  # no work mobile on the employee
            self.anna.fwd_mobile = True
        self.sales_emp.write({"mobile_phone": "098765 20016", "private_phone": "+91 98765 20017"})
        self.anna.write({"fwd_mobile": True, "fwd_mobile_line": "personal"})
        self.guard.fwd_mobile = True  # no login: the form's Mobile
        self.assertEqual(self.anna.fwd_mobile_display, "+91 98 xxx 017")
        targets = self._export(self.did_shared)["stages"][0]["targets"]
        self.assertEqual(targets, f"Local/{self.anna.id}@ring-person/n"
                         f"&Local/{self.guard.id}@ring-person/n")
        persons = {r["id"]: r for r in self.env["pbx.telephony.did"]._pbx_ring_persons_export()}
        self.assertEqual(persons[self.anna.id], {
            "id": self.anna.id, "mobile": "919876520017", "ext": "8871",
            "devices": "Local/8873@from-internal/n&Local/8871@ring-device/n"})
        self.assertEqual(persons[self.guard.id]["mobile"], "919990011111")
        self.anna.fwd_mobile_line = "work"
        self.assertEqual(self.anna._pbx_fwd_mobile_number(), "919876520016")
        # rules off: the mobile no longer leaves Odoo
        self.did_shared.fwd_enabled = False
        self.assertFalse(self.env["pbx.telephony.did"]._pbx_ring_persons_export())

    def test_outgoing_numbers_are_the_users_pool(self):
        self.anna.write({"outgoing_did_ids": [(6, 0, [self.did_shared.id, self.did_care.id])],
                         "outgoing_default_did_id": self.did_care.id})
        self.assertEqual(self.sales_user.pbx_did_pool_ids, self.did_shared | self.did_care)
        self.assertEqual(self.sales_user.pbx_default_did_id, self.did_care)
        self.assertIn(self.sales_user, self.did_shared.pool_user_ids)
        with self.assertRaises(ValidationError):
            self.guard.outgoing_did_ids = [(6, 0, [self.did_shared.id])]

    def test_custom_tune_version_and_none(self):
        with self.assertRaises(ValidationError):
            self.did_care.write({"caller_tune_mode": "custom"})
        self.did_care.write({"caller_tune_mode": "custom", "caller_tune_name": "t.mp3",
                             "caller_tune": base64.b64encode(b"ID3fake")})
        row = self._export(self.did_care)
        self.assertEqual((row["tune"], row["tune_version"], row["forward"]), ("custom", 1, False))
        self.did_care.write({"caller_tune": base64.b64encode(b"ID3other")})
        self.assertEqual(self._export(self.did_care)["tune_version"], 2)
        self.did_care.write({"caller_tune_mode": "none"})
        self.assertEqual(self._export(self.did_care)["tune"], "none")

    def test_directory_export_has_forwarding(self):
        self.did_care.write({"caller_tune_mode": "none"})
        data = self.env["pbx.telephony.router"].export_directory()
        self.assertTrue(any(r["id"] == self.did_care.id for r in data["did_forwarding"]))
        self.assertIn("ring_persons", data)


@tagged("post_install", "-at_install", "pbx_telephony")
class TestDidTuneEndpoint(HttpCase):
    def setUp(self):
        super().setUp()
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.route_token", "tune-token")
        icp.set_param("pbx_telephony.allowed_ips", "")
        self.did = self.env["pbx.telephony.did"].create({
            "number": "9876520018", "name": "Tune test", "caller_tune_mode": "custom",
            "caller_tune_name": "jingle.mp3", "caller_tune": base64.b64encode(b"ID3-tune-bytes")})

    def test_token_and_bytes(self):
        r = self.url_open(f"/pbx_telephony/did_tune?id={self.did.id}")
        self.assertEqual(r.status_code, 403)
        r = self.url_open(f"/pbx_telephony/did_tune?id={self.did.id}",
                          headers={"X-PBX-Token": "tune-token"})
        self.assertEqual((r.status_code, r.content), (200, b"ID3-tune-bytes"))
        self.assertEqual(r.headers.get("X-PBX-Tune-Version"), "1")
        r = self.url_open("/pbx_telephony/did_tune?id=0", headers={"X-PBX-Token": "tune-token"})
        self.assertEqual(r.status_code, 404)
        self.assertIn("error", json.loads(r.content))
