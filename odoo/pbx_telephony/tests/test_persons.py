# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Phone Users: the person is the master of their phones."""

from contextlib import contextmanager
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase
from .test_extensions import FakePbx

NUMBERS = ["117", "136", "139", "177", "178", "192", "193", "277", "336", "339", "377",
           "991171", "991172", "99136", "991361", "99177", "99178", "99193", "401", "800",
           "151", "152"]


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPersons(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Person = cls.env["pbx.telephony.person"]
        cls.Ext = cls.env["pbx.telephony.extension"]
        cls.Device = cls.env["pbx.telephony.device"].with_context(active_test=False)
        # a live copy may hold real records with these numbers
        cls.Person.with_context(active_test=False).search([]).unlink()
        cls.Device.search([("extension", "in", NUMBERS)]).unlink()
        cls.Ext.with_context(active_test=False).search([("number", "in", NUMBERS)]).unlink()
        users = cls.env["res.users"].with_context(active_test=False)
        users.search([("pbx_extension", "in", NUMBERS)]).write({"pbx_extension": False})
        users.search([("voip_username", "in", NUMBERS)]).write({"voip_username": False})
        cls.cat_sales = cls.env.ref("pbx_telephony.ext_category_sales")
        mk = lambda login, name: new_test_user(cls.env, login, groups="base.group_user", name=name)  # noqa: E731
        cls.bob = mk("p_bob", "Bob Example")
        cls.dev = mk("p_grace", "Grace Sample")
        cls.erin = mk("p_erin", "Erin Sample")
        cls.alice = mk("p_alice", "Alice Example")
        cls.heidi = mk("p_heidi", "Heidi Sample")
        cls.frank = mk("p_frank", "Frank Sample")
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://pbx.test:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")

    @contextmanager
    def pbx(self, rows=None):
        fake = FakePbx(rows or [])
        Api = type(self.env["pbx.telephony.pbx.api"])
        with patch.object(Api, "_pbx_list_extensions", lambda s, number=None: fake.list(number)), \
                patch.object(Api, "_pbx_apply", lambda s, actions: fake.apply(actions)):
            yield fake

    def devices(self, user):
        return {(d.kind, d.extension): d.ring_inbound for d in user.pbx_device_ids}

    # ------------------------------------------------------------------
    def test_person_crud_extensions_devices_user(self):
        Router = self.env["pbx.telephony.router"]
        with self.pbx() as fake:
            person = self.Person.create({
                "user_id": self.bob.id, "category_id": self.cat_sales.id,
                "voip_number": "177", "odoo_number": "99177", "analog_number": "377",
                "linphone_same_as_voip": True, "primary_slot": "voip", "c2c_slot": "analog",
            })
            self.assertEqual(person.name, "Bob Example")
            # extensions created with the person's name, pushed in ONE request
            self.assertEqual(len(fake.requests), 1)
            self.assertEqual(sorted(fake.ext), ["177", "99177"])
            self.assertEqual(fake.ext["99177"]["name"], "Bob Example (Odoo)")
            self.assertTrue(fake.ext["99177"]["webrtc"])
            self.assertEqual((person.voip_ext_id.kind, person.voip_ext_id.pbx_state), ("desk", "synced"))
            self.assertEqual(person.analog_ext_id.kind, "analog")  # Matrix port: not on FreePBX
            self.assertEqual(person.analog_ext_id.pbx_state, "unmanaged")
            self.assertEqual(person.linphone_ext_id, person.voip_ext_id)
            self.assertEqual(person.voip_ext_id.user_id, self.bob)
            self.assertEqual(person.voip_ext_id.category_id, self.cat_sales)
            self.assertEqual(person.pbx_state, "synced")
            # user: PBX Extension, VOIP tab, devices, primary, click-to-call
            self.assertEqual(self.bob.pbx_extension, "177")
            self.assertEqual(self.bob.voip_username, "99177")
            self.assertEqual(self.bob.sudo().voip_password, fake.ext["99177"]["secret"])
            self.assertEqual(self.devices(self.bob), {("desk", "177"): True, ("browser", "99177"): True,
                                                          ("analog", "377"): True})
            self.assertEqual(self.bob.pbx_primary_device_id.extension, "177")
            self.assertEqual(self.bob.pbx_c2c_device_id.extension, "377")
            self.assertEqual(Router._ring_stages(self.bob.id),
                             (["Local/177@ring-device/n"],
                              ["Local/99177@ring-device/n", "Local/377@from-internal/n"]))
            # ring on incoming per ID
            person.ring_odoo = False
            self.assertFalse(self.bob.pbx_device_ids.filtered(lambda d: d.kind == "browser").ring_inbound)
            self.assertNotIn("99177", Router._ring_targets(self.bob.id))
            # a new VoIP number: new extension pushed, old device archived
            person.voip_number = "178"
            self.assertIn("178", fake.ext)
            self.assertEqual(self.bob.pbx_extension, "178")
            self.assertEqual(self.devices(self.bob)[("desk", "178")], True)
            self.assertNotIn(("desk", "177"), self.devices(self.bob))
            old = self.Ext.search([("number", "=", "177")])
            self.assertFalse(old.user_id)
            self.assertIn("177", person.message_ids[:1].body)
            # renaming the person renames its own extensions (pushed)
            person.user_id.name = "Bob E"
            person.write({"category_id": False})  # any save re-applies the person
            self.assertEqual(fake.ext["178"]["name"], "Bob E")
            # no Odoo phone any more: the VOIP tab is cleared
            person.write({"odoo_number": False, "primary_slot": False})
            self.assertFalse(self.bob.voip_username)
            self.assertFalse(self.bob.pbx_primary_device_id)
        # change log holds no password
        log = " ".join(self.env["pbx.telephony.audit"].search([]).mapped("summary"))
        self.assertNotIn(fake.ext["178"]["secret"], log)

    def test_shared_desk(self):
        with self.pbx([{"number": "117", "name": "Grace & Erin & Fiona", "tech": "pjsip",
                        "webrtc": False, "max_contacts": 3, "secret": "pbxsecret117xyz",
                        "disabled": False}]) as fake:
            self.Ext.action_pbx_sync_from_pbx()
            dev = self.Person.create({"user_id": self.dev.id, "voip_number": "117"})
            erin = self.Person.create({"user_id": self.erin.id, "voip_number": "117",
                                        "ring_voip": False})
            desk = self.Ext.search([("number", "=", "117")])
            self.assertEqual(desk.name, "Grace & Erin & Fiona")  # a shared desk keeps its name
            self.assertFalse(desk.user_id)
            self.assertEqual(dev.voip_shared_with, "Erin Sample")
            self.assertFalse(fake.requests)  # nothing new for FreePBX
            self.assertEqual(self.devices(self.dev), {("desk", "117"): True})
            self.assertEqual(self.devices(self.erin), {})  # shared and silent: no device
            self.assertEqual((self.dev.pbx_extension, self.erin.pbx_extension), ("117", "117"))
            # Erin switches ringing on: his own device on the same desk
            erin.ring_voip = True
            self.assertEqual(self.devices(self.erin), {("desk", "117"): True})
            # who called from 117 is unknown: device lookup gives nobody
            self.assertFalse(self.env["pbx.telephony.device"]._find_user("117"))
            with self.assertRaises(UserError):
                erin.with_context(pbx_slot="voip").action_pbx_reset_password()
            # an Odoo phone is never shared
            dev.odoo_number = "991171"
            with self.assertRaises(ValidationError), self.cr.savepoint():
                erin.odoo_number = "991171"
            # analog ports may be shared, but a desk number cannot become an analog port
            with self.assertRaises(ValidationError), self.cr.savepoint():
                erin.analog_number = "991171"

    def test_linphone_same_or_own(self):
        with self.pbx() as fake:
            person = self.Person.create({"user_id": self.alice.id, "voip_number": "139",
                                         "linphone_number": "277"})
            lin = person.linphone_ext_id
            self.assertEqual((lin.number, lin.kind, lin.name), ("277", "softphone", "Alice Example (Linphone)"))
            self.assertIn("277", fake.ext)
            self.assertEqual(self.devices(self.alice), {("desk", "139"): True, ("app", "277"): True})
            action = person.action_pbx_linphone_setup()
            wizard = self.env[action["res_model"]].browse(action["res_id"])
            self.assertEqual(wizard.extension_id, lin)
            # Linphone on the desk number instead
            person.write({"linphone_same_as_voip": True})
            self.assertEqual(person.linphone_ext_id, person.voip_ext_id)
            self.assertEqual(self.devices(self.alice), {("desk", "139"): True})
            self.assertEqual(person.linphone_display, "= VoIP 139")
            action = person.action_pbx_linphone_setup()
            self.assertEqual(self.env[action["res_model"]].browse(action["res_id"]).extension_id.number, "139")
            with self.assertRaises(ValidationError), self.cr.savepoint():
                person.write({"linphone_same_as_voip": False, "linphone_number": "139"})

    def test_person_without_odoo_login(self):
        with self.pbx() as fake:
            ivan = self.Person.create({"name": "Ivan", "voip_number": "192",
                                        "email": "ivan@example.com"})
            ext = ivan.voip_ext_id
            self.assertEqual((ext.person_name, ext.person_email, ext.user_id.id), ("Ivan", "ivan@example.com", False))
            self.assertEqual(fake.ext["192"]["name"], "Ivan")
            self.assertFalse(ivan.device_ids)
            with self.assertRaises(ValidationError), self.cr.savepoint():
                ivan.odoo_number = "99192"
            ivan.name = "Ivan Sample"
            self.assertEqual(fake.ext["192"]["name"], "Ivan Sample")

    def test_push_error_is_shown(self):
        with self.pbx() as fake:
            fake.fail["177"] = "device created but FreePBX did not create the user record"
            person = self.Person.create({"user_id": self.bob.id, "voip_number": "177"})
            self.assertEqual(person.voip_ext_id.pbx_state, "error")
            self.assertEqual(person.pbx_state, "error")
            self.assertIn("user record", person.pbx_error)
            fake.fail.clear()
            person.action_pbx_push()
            self.assertEqual(person.pbx_state, "synced")

    def test_connector_repair_note_in_change_log(self):
        with self.pbx() as fake:
            real = fake.apply

            def apply(actions):
                out = real(actions)
                for r in out:
                    r["note"] = "user record was missing after quick create; added"
                return out

            fake.apply = apply
            person = self.Person.create({"user_id": self.heidi.id, "odoo_number": "991361"})
            self.assertEqual(person.odoo_ext_id.pbx_state, "synced")
            log = self.env["pbx.telephony.audit"].search(
                [("extension_id", "=", person.odoo_ext_id.id), ("action", "=", "push")])
            self.assertIn("user record was missing", log[:1].pbx_message)

    def test_leaver_from_person(self):
        with self.pbx() as fake:
            person = self.Person.create({"user_id": self.bob.id, "voip_number": "177",
                                         "odoo_number": "99177"})
            action = person.action_pbx_leaver()
            wiz = self.env[action["res_model"]].with_context(action["context"]).create(
                {"portfolio": "skip"})
            self.assertEqual(wiz.person_id, person)
            self.assertEqual(set(wiz.extension_ids.mapped("number")), {"177", "99177"})
            wiz.action_confirm()
            self.assertFalse(person.active)
            self.assertTrue(fake.ext["177"]["disabled"])
            self.assertFalse(self.bob.pbx_device_ids)
            # the numbers can be given to someone else now
            self.Person.create({"user_id": self.dev.id, "voip_number": "177"})
            self.assertTrue(fake.ext["177"]["disabled"] is False)

    # ------------------------------------------------------------------
    # migration from an older-shaped database
    # ------------------------------------------------------------------
    def _seed_303(self):
        Ext = self.Ext.with_context(pbx_from_pbx=True, pbx_no_user_sync=True)
        Dev = self.env["pbx.telephony.device"]
        ext_rows = [
            ("117", "Grace & Erin & Fiona", "desk", False),
            ("139", "Kim", "desk", self.alice), ("99136", "Alice Example (Odoo)", "browser", self.alice),
            ("136", "Heidi", "desk", self.heidi), ("991361", "Heidi (Odoo)", "browser", self.heidi),
            ("192", "Ivan", "desk", False),
            ("193", "Frank Sample", "desk", self.frank), ("99193", "Frank Sample (Odoo)", "browser", self.frank),
            ("991171", "Grace (Odoo)", "browser", self.dev),
        ]
        for number, name, kind, user in ext_rows:
            Ext.create({"number": number, "name": name, "kind": kind, "user_id": user.id if user else False,
                        "on_pbx": True, "pbx_state": "synced", "pbx_name": name,
                        "max_contacts": 1 if kind == "browser" else 3})
        self.dev.write({"pbx_extension": "117", "voip_username": "991171"})
        self.erin.write({"pbx_extension": "117", "voip_username": "991172"})
        self.alice.write({"pbx_extension": "139", "voip_username": "99136", "pbx_call_using": "desk"})
        self.heidi.write({"pbx_extension": "136", "voip_username": "991361"})
        self.frank.write({"pbx_extension": "193", "voip_username": "99193"})
        Dev.create([
            {"user_id": self.dev.id, "kind": "desk", "extension": "117"},
            {"user_id": self.dev.id, "kind": "browser", "extension": "991171"},
            {"user_id": self.alice.id, "kind": "desk", "extension": "139"},
            {"user_id": self.alice.id, "kind": "browser", "extension": "99136"},
            {"user_id": self.alice.id, "kind": "analog", "extension": "339"},
            {"user_id": self.heidi.id, "kind": "desk", "extension": "136", "ring_inbound": False},
            {"user_id": self.heidi.id, "kind": "browser", "extension": "991361"},
            {"user_id": self.heidi.id, "kind": "analog", "extension": "336"},
        ])
        alice_devs = {d.kind: d for d in self.alice.pbx_device_ids}
        self.alice.write({"pbx_primary_device_id": alice_devs["browser"].id,
                          "pbx_c2c_device_id": alice_devs["analog"].id})
        self.env["crm.team.member"].create([{"crm_team_id": self.team_sales.id, "user_id": u.id}
                                            for u in (self.dev, self.erin, self.alice, self.heidi,
                                                      self.frank)])

    def _routing_snapshot(self, users):
        Router = self.env["pbx.telephony.router"]
        Users = self.env["res.users"]
        snap = {}
        for user in users:
            snap[user.login] = {
                "targets": Router._ring_targets(user.id),
                "stages": Router._ring_stages(user.id),
                "stage_answer": Router._stage_answer(*Router._ring_stages(user.id)),
                "primary": user.pbx_primary_device_id.id, "c2c": user.pbx_c2c_device_id.id,
                "ext": user.pbx_extension, "login": user.voip_username,
                "call_using": user.pbx_call_using,
            }
        snap["team"] = Router._team_answer({"x": 1}, self.team_sales.id, stages=2)
        snap["find"] = {n: Users._pbx_find_by_extension(n).login for n in
                        ("117", "139", "99136", "339", "136", "991361", "336", "193", "99193", "991171")}
        return snap

    def test_migration_from_303(self):
        self._seed_303()
        users = self.dev | self.erin | self.alice | self.heidi | self.frank
        before = self._routing_snapshot(users)
        devices_before = {(d.user_id.login, d.kind, d.extension, d.ring_inbound, d.active)
                          for d in self.Device.search([("user_id", "in", users.ids)])}
        with self.pbx() as fake:
            report = self.Person._pbx_build_from_existing()
            self.assertFalse(fake.requests, "the upgrade must not push anything")
        self.env.invalidate_all()
        self.assertEqual(self._routing_snapshot(users), before)
        # devices: exactly the same (only linked to their person and ID)
        after = {(d.user_id.login, d.kind, d.extension, d.ring_inbound, d.active)
                 for d in self.Device.search([("user_id", "in", users.ids)])}
        self.assertEqual(devices_before, after)
        alice_devs = self.alice.pbx_device_ids
        self.assertEqual(set(alice_devs.mapped("person_slot")), {"voip", "odoo", "analog"})
        by = {p.name: p for p in report["created"]}
        self.assertLessEqual({"Grace Sample", "Erin Sample", "Alice Example", "Heidi Sample", "Ivan",
                              "Frank Sample"}, set(by))
        ids = lambda p: (p.analog_number or "", p.voip_number or "", p.linphone_number or "",  # noqa: E731
                         p.odoo_number or "")
        self.assertEqual(ids(by["Grace Sample"]), ("", "117", "", "991171"))
        self.assertEqual(ids(by["Erin Sample"]), ("", "117", "", "991172"))
        self.assertEqual(ids(by["Alice Example"]), ("339", "139", "", "99136"))
        self.assertEqual(ids(by["Heidi Sample"]), ("336", "136", "", "991361"))
        self.assertEqual(ids(by["Ivan"]), ("", "192", "", ""))
        self.assertFalse(by["Ivan"].user_id)
        self.assertEqual(ids(by["Frank Sample"]), ("", "193", "", "99193"))
        # ring flags = what the devices did; no device = silent (Follow Me)
        self.assertTrue(by["Grace Sample"].ring_voip)
        self.assertFalse(by["Erin Sample"].ring_voip)
        self.assertFalse(by["Heidi Sample"].ring_voip)
        self.assertTrue(by["Heidi Sample"].ring_analog)
        self.assertFalse(by["Frank Sample"].ring_voip or by["Frank Sample"].ring_odoo)
        self.assertEqual((by["Alice Example"].primary_slot, by["Alice Example"].c2c_slot), ("odoo", "analog"))
        # the shared desk is nobody's, gets no new device and keeps its name
        desk = self.Ext.search([("number", "=", "117")])
        self.assertEqual(by["Grace Sample"].voip_ext_id, desk)
        self.assertEqual(by["Erin Sample"].voip_ext_id, desk)
        self.assertEqual(desk.name, "Grace & Erin & Fiona")
        self.assertFalse(self.Device.search([("user_id", "=", self.erin.id)]))
        # nothing renamed (139 is still "Kim" until someone saves Alice)
        self.assertEqual(self.Ext.search([("number", "=", "139")]).name, "Kim")
        # missing extension records made as drafts (Matrix ports unmanaged)
        self.assertEqual(self.Ext.search([("number", "=", "991172")]).pbx_state, "draft")
        self.assertEqual(self.Ext.search([("number", "=", "339")]).kind, "analog")
        # report: log lines, chatter note, change log
        self.assertTrue(any("Alice Example" in line for line in report["lines"]))
        self.assertIn("Created by the Phone Users upgrade", by["Alice Example"].message_ids.mapped("body")[-1]
                      if by["Alice Example"].message_ids else "")
        self.assertTrue(self.env["pbx.telephony.audit"].search([("summary", "like", "Phone Users:")]))
        # idempotent
        again = self.Person._pbx_build_from_existing()
        self.assertFalse(again["created"] or again["updated"])
        self.assertEqual(self.Person.search_count([("user_id", "=", self.alice.id)]), 1)
        self.assertEqual(self._routing_snapshot(users), before)
        # saving a migrated person later recomputes the same ringing
        with self.pbx(), patch.object(type(self.Ext), "_pbx_push", lambda s, raise_on_error=False: (0, [])):
            by["Alice Example"].write({"category_id": self.cat_sales.id})
            by["Frank Sample"].write({"category_id": self.cat_sales.id})
        self.env.invalidate_all()
        later = self._routing_snapshot(users)
        for login in ("p_alice", "p_frank", "p_grace", "p_erin", "p_heidi"):
            self.assertEqual(later[login]["targets"], before[login]["targets"], login)
            self.assertEqual(later[login]["stages"], before[login]["stages"], login)
            self.assertEqual(later[login]["primary"], before[login]["primary"], login)
            self.assertEqual(later[login]["c2c"], before[login]["c2c"], login)
        self.assertEqual(later["team"], before["team"])

    # ------------------------------------------------------------------
    def test_menus_agent_and_manager(self):
        agent = new_test_user(self.env, "p_agent", groups="base.group_user,pbx_telephony.group_user")
        Menu = self.env["ir.ui.menu"]

        def visible(user):
            menus = Menu.with_user(user).load_menus(False)
            return {m["xmlid"] for m in menus.values() if isinstance(m, dict) and m.get("xmlid")}

        ref = "pbx_telephony.menu_pbx_telephony_app"
        agent_menus = visible(agent)
        self.assertIn(ref, agent_menus)
        self.assertTrue({f"{ref}_sec_calls", f"{ref}_report", f"{ref}_missed", f"{ref}_sec_routing",
                         f"{ref}_affinity"} <= agent_menus)
        self.assertFalse({f"{ref}_sec_people", f"{ref}_sec_system", f"{ref}_persons",
                          f"{ref}_dashboard", f"{ref}_extensions"} & agent_menus)
        manager_menus = visible(self.manager)
        self.assertTrue({f"{ref}_sec_calls", f"{ref}_sec_people", f"{ref}_sec_routing",
                         f"{ref}_sec_system", f"{ref}_persons", f"{ref}_phone_board",
                         f"{ref}_extensions", f"{ref}_users", f"{ref}_devices"} <= manager_menus)
        self.assertNotIn(f"{ref}_settings", manager_menus)  # Settings: admins only
        admin_menus = visible(self.env.ref("base.user_admin"))
        self.assertIn(f"{ref}_persons", admin_menus)
        self.assertIn(f"{ref}_settings", admin_menus)
        self.assertIn("pbx_telephony.menu_pbx_pa_root", admin_menus)
        # no second Telephony tree under Settings (it pulled the
        # user into the Settings app)
        self.assertFalse(self.env.ref("pbx_telephony.menu_pbx_telephony_root", raise_if_not_found=False))
        # separate rights. Manager: configuration + Dashboard /
        # Phone Board, no PA. Dashboard user: dashboard + board only. PA user: PA only.
        self.assertIn(f"{ref}_dashboard", manager_menus)
        self.assertNotIn("pbx_telephony.menu_pbx_pa_root", manager_menus)
        viewer = new_test_user(self.env, "p_viewer",
                               groups="base.group_user,pbx_telephony.group_dashboard")
        viewer_menus = visible(viewer)
        self.assertTrue({f"{ref}_dashboard", f"{ref}_phone_board"} <= viewer_menus)
        self.assertFalse({f"{ref}_persons", f"{ref}_extensions", f"{ref}_sec_system",
                          "pbx_telephony.menu_pbx_pa_root"} & viewer_menus)
        pa_user = new_test_user(self.env, "p_pa", groups="base.group_user,pbx_telephony.group_pa")
        pa_menus = visible(pa_user)
        self.assertIn("pbx_telephony.menu_pbx_pa_root", pa_menus)
        self.assertFalse({f"{ref}_persons", f"{ref}_dashboard", f"{ref}_phone_board"} & pa_menus)
        self.env["pbx.pa.schedule"].with_user(pa_user).check_access("write")
        with self.assertRaises(AccessError):
            self.env["pbx.pa.schedule"].with_user(self.manager).check_access("read")
        # the dashboard shows every team's calls to the viewer, not only their own
        call = self.env["voip.call"].create({"phone_number": "+919800000777", "type_call": "incoming",
                                             "state": "missed", "user_id": self.manager.id})
        self.assertIn(call, self.env["voip.call"].with_user(viewer).search([("id", "=", call.id)]))
        with self.assertRaises(AccessError):
            call.with_user(viewer).write({"phone_number": "+919800000778"})
        self.assertTrue(self.env["pbx.telephony.report"].with_user(viewer).get_dashboard()["is_manager"])
        with self.assertRaises(AccessError):
            self.env["pbx.telephony.person"].with_user(viewer).check_access("write")
        # the Phone Users views load
        self.env["pbx.telephony.person"].with_user(self.manager).get_views(
            [(False, "list"), (False, "form"), (False, "search")])

    def test_directory_rpc_lists_every_freepbx_number(self):
        with self.pbx():
            self.Ext.create({"number": "117", "name": "Grace & Erin & Fiona", "kind": "desk"})
            self.Person.create({"user_id": self.dev.id, "voip_number": "117", "odoo_number": "991171"})
            self.Person.create({"user_id": self.erin.id, "voip_number": "117", "ring_voip": False})
            self.Person.create({"name": "Ivan", "voip_number": "192", "mobile": "+919990011111"})
        self.team_sales.pbx_queue_extension = "401"
        if not self.env["pbx.telephony.conference"].search([("number", "=", "800")]):
            self.env["pbx.telephony.conference"].create({"number": "800", "name": "Conference room"})
        agent = new_test_user(self.env, "p_agent2", groups="base.group_user")
        rows = self.env["res.partner"].with_user(agent).pbx_phone_directory()
        by_number = {r["number"]: r for r in rows}
        self.assertEqual(by_number["117"]["label"], "Shared desk")
        self.assertEqual(by_number["117"]["name"], "Grace & Erin & Fiona")
        self.assertIn("Erin Sample", by_number["117"]["people"])
        # Grace's Odoo phone presents the desk 117 and is not listed
        self.assertNotIn("991171", by_number)
        self.assertEqual(by_number["192"]["name"], "Ivan")
        self.assertEqual(by_number["401"]["label"], "Team")
        self.assertEqual(by_number["800"]["label"], "Conference")
        text = str(rows)
        self.assertNotIn("9990011111", text)  # never a mobile
        self.assertFalse(any("secret" in r for r in rows))
        # portal users get nothing
        portal = new_test_user(self.env, "p_portal", groups="base.group_portal")
        self.assertEqual(self.env["res.partner"].with_user(portal).pbx_phone_directory(), [])

    def test_redial_rpc(self):
        Call = self.env["voip.call"]
        agent = new_test_user(self.env, "p_redial", groups="base.group_user")
        other = new_test_user(self.env, "p_redial2", groups="base.group_user")
        self.assertEqual(Call.with_user(agent).pbx_redial_number(), {"number": "", "name": ""})
        Call.create({"phone_number": "+919990000001", "type_call": "outgoing", "user_id": agent.id})
        last = Call.create({"phone_number": "+919990000002", "type_call": "outgoing", "user_id": agent.id,
                            "partner_id": self.customer.id})
        Call.create({"phone_number": "+919990000003", "type_call": "incoming", "user_id": agent.id})
        Call.create({"phone_number": "+919990000004", "type_call": "outgoing", "user_id": other.id})
        self.env.cr.execute("UPDATE voip_call SET create_date = now() - interval '1 hour' WHERE id != %s",
                            [last.id])
        self.env.invalidate_all()
        res = Call.with_user(agent).pbx_redial_number()
        self.assertEqual(res, {"number": "+919990000002", "name": "Acme Traders"})

    # ------------------------------------------------------------------
    # phone book (LDAP) with everyone, disable on removal
    # ------------------------------------------------------------------
    def test_ldap_directory_lists_fxs_analog_with_linphone(self):
        """an analog phone on the FXS gateways stays in the phone
        book (first) when the person also gets a Linphone number."""
        with self.pbx():
            self.Person.create({"name": "Judy Sample", "analog_type": "fxs", "analog_number": "106",
                                "linphone_number": "98106"})
            self.Person.create({"name": "Matrix Only", "analog_type": "matrix", "analog_number": "336",
                                "linphone_number": "98336"})
        by_name = {p["name"]: p for p in self.env["pbx.telephony.router"].export_directory()["people"]}
        self.assertEqual(by_name["Judy Sample"]["phones"], ["106", "98106"])
        self.assertEqual(by_name["Judy Sample"]["ext"], "106")
        # a Matrix analog port (3xx) is still not listed next to a Linphone number
        self.assertEqual(by_name["Matrix Only"]["phones"], ["98336"])

    def test_ldap_directory_everyone_once(self):
        with self.pbx():
            self.Ext.create({"number": "117", "name": "Grace & Erin & Fiona", "kind": "desk"})
            self.Ext.create({"number": "151", "name": "Judy & Kim", "kind": "desk"})
            self.Ext.create({"number": "136", "name": "Heidi & Ben", "kind": "desk"})
            self.Person.create({"user_id": self.dev.id, "voip_number": "117"})
            self.Person.create({"user_id": self.erin.id, "voip_number": "117", "ring_voip": False})
            self.Person.create({"name": "Fiona", "voip_number": "117"})
            self.Person.create({"user_id": self.alice.id, "voip_number": "139", "linphone_number": "277"})
            self.Person.create({"name": "Ivan Sample", "voip_number": "192", "mobile": "+919990011111",
                                "email": "ivan@example.com", "category_id": self.cat_sales.id})
            # one person on a desk named for two: the person's own entry wins
            self.Person.create({"user_id": self.heidi.id, "voip_number": "136"})
            # a leaver (archived Phone User) whose fields were not cleared
            leaver = self.Person.create({"user_id": self.bob.id, "voip_number": "177"})
            leaver.with_context(pbx_no_push=True).active = False
            self.bob.sudo().pbx_extension = "177"
            # an inactive Odoo user
            self.Person.create({"user_id": self.frank.id, "voip_number": "193"})
        self.frank.active = False
        data = self.env["pbx.telephony.router"].export_directory()
        people = {p["uid"]: p for p in data["people"]}
        by_name = {p["name"]: p for p in data["people"]}
        # every number once
        numbers = [n for p in data["people"] for n in p["phones"]]
        self.assertEqual(len(numbers), len(set(numbers)), numbers)
        for p in data["people"]:  # the deployed connector reads uid / name / ext
            self.assertEqual(p["ext"], p["phones"][0])
            self.assertTrue(p["uid"] and p["name"])
        # Odoo user: desk + own Linphone
        self.assertEqual(people[f"u{self.alice.id}"]["phones"], ["139", "277"])
        # without an Odoo login: name and numbers, never the mobile / e-mail
        ivan = by_name["Ivan Sample"]
        self.assertEqual((ivan["kind"], ivan["phones"], ivan["mobile"], ivan["mail"]),
                         ("person", ["192"], "", ""))
        self.assertEqual(ivan["department"], self.cat_sales.name)
        self.assertNotIn("9990011111", str(data))
        self.assertNotIn("ivan@example.com", str(data))
        # shared desk: one entry named after the desk, not one per person
        desk = people["d117"]
        self.assertEqual((desk["kind"], desk["name"], desk["phones"]),
                         ("desk", "Grace & Erin & Fiona", ["117"]))
        self.assertIn("Fiona", desk["description"])
        self.assertIn("Erin Sample", desk["description"])
        self.assertNotIn(f"u{self.dev.id}", people)  # only on the shared desk
        self.assertNotIn(f"u{self.erin.id}", people)
        # a desk nobody uses as an ID is in the book too
        self.assertEqual(people["d151"]["name"], "Judy & Kim")
        # own entry wins over the desk name
        self.assertEqual(people[f"u{self.heidi.id}"]["phones"], ["136"])
        self.assertNotIn("d136", people)
        # leavers and inactive users are not
        self.assertNotIn(f"u{self.bob.id}", people)
        self.assertNotIn("d177", people)
        self.assertNotIn("177", numbers)
        self.assertNotIn(f"u{self.frank.id}", people)
        self.assertNotIn("193", numbers)
        # a disabled desk is not
        self.Ext.search([("number", "=", "151")]).with_context(pbx_from_pbx=True).pbx_enabled = False
        self.assertNotIn("d151", [p["uid"] for p in self.env["pbx.telephony.router"]
                                  .export_directory()["people"]])
        # SIP chat map unchanged: built from the Odoo users
        self.assertEqual(sorted(data["desks"]["117"]["users"]), sorted((self.dev | self.erin).ids))
        self.assertTrue(data["desks"]["117"]["shared"])

    def test_removed_number_is_disabled_on_freepbx(self):
        Audit = self.env["pbx.telephony.audit"]
        with self.pbx() as fake:
            person = self.Person.create({"user_id": self.bob.id, "voip_number": "177",
                                         "odoo_number": "99177", "analog_number": "377"})
            self.assertFalse(fake.ext["177"]["disabled"])
            n = len(fake.requests)
            # VoIP number replaced: 178 created and 177 disabled in ONE request
            # (and the Odoo phone presents 178)
            person.voip_number = "178"
            self.assertEqual(len(fake.requests), n + 1)
            self.assertEqual({(a["action"], a["number"]) for a in fake.requests[-1]},
                             {("create", "178"), ("disable", "177"), ("update", "99177")})
            old = self.Ext.search([("number", "=", "177")])
            self.assertTrue(fake.ext["177"]["disabled"])
            self.assertEqual((old.pbx_enabled, old.pbx_disabled, old.pbx_state), (False, True, "synced"))
            self.assertTrue(old.active)  # never deleted
            self.assertIn("177", fake.ext)
            self.assertTrue(Audit.search([("extension_id", "=", old.id),
                                          ("summary", "ilike", "no longer used by Phone User")]))
            self.assertIn("disabled on FreePBX", person.message_ids[:1].body)
            # Odoo phone changed: the old browser extension is disabled
            person.odoo_number = "99178"
            self.assertTrue(fake.ext["99177"]["disabled"])
            self.assertFalse(fake.ext["99178"]["disabled"])
            self.assertEqual(self.bob.voip_username, "99178")
            # Matrix analog port: no FreePBX extension, nothing to disable
            n = len(fake.requests)
            person.analog_number = False
            self.assertEqual(len(fake.requests), n)
            self.assertIn("nothing to disable", person.message_ids[:1].body)
            # reversible: the number given to someone again is enabled
            self.Person.create({"user_id": self.alice.id, "voip_number": "177"})
            self.assertFalse(fake.ext["177"]["disabled"])
            self.assertTrue(old.pbx_enabled)

    def test_removed_shared_desk_stays_enabled(self):
        with self.pbx() as fake:
            dev = self.Person.create({"user_id": self.dev.id, "voip_number": "117"})
            erin = self.Person.create({"user_id": self.erin.id, "voip_number": "117"})
            desk = dev.voip_ext_id
            erin.voip_number = "152"
            self.assertTrue(desk.pbx_enabled)
            self.assertFalse(fake.ext["117"]["disabled"])
            self.assertIn("still used by Grace Sample", erin.message_ids[:1].body)
            # an Odoo user (no Phone User) still on the number keeps it too
            self.frank.sudo().pbx_extension = "117"
            dev.voip_number = False
            self.assertTrue(desk.pbx_enabled)
            self.assertFalse(fake.ext["117"]["disabled"])
            self.assertIn("Frank Sample", dev.message_ids[:1].body)
            # nobody left: disabled
            self.frank.sudo().pbx_extension = False
            erin.voip_number = "117"
            erin.voip_number = False
            self.assertFalse(desk.pbx_enabled)
            self.assertTrue(fake.ext["117"]["disabled"])
