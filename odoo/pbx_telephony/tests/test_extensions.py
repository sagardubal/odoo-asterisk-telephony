# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


class FakePbx:
    """Stands in for the connector's /pbx/extensions (pbxadmin.py)."""

    def __init__(self, extensions=None):
        self.ext = {e["number"]: dict(e) for e in (extensions or [])}
        self.requests = []
        self.fail = {}  # number -> error
        self.down = False
        self.old = False  # a connector from before no cid_number

    def list(self, number=None):
        if self.down:
            raise UserError("The PBX connector is unreachable (ConnectionError).")
        rows = [dict(e) for n, e in sorted(self.ext.items()) if not number or n == number]
        for r in rows:
            if r.get("disabled"):
                r["secret"] = ""
        return rows

    def apply(self, actions):
        if self.down:
            raise UserError("The PBX connector is unreachable (ConnectionError).")
        self.requests.append(actions)
        out = []
        for a in actions:
            num = a["number"]
            if num in self.fail:
                out.append({"number": num, "action": a["action"], "ok": False, "error": self.fail[num]})
                continue
            if a["action"] == "create":
                if num in self.ext:
                    out.append({"number": num, "ok": False, "error": "extension already exists on FreePBX"})
                    continue
                self.ext[num] = {"number": num, "name": a["name"], "tech": "pjsip",
                                 "webrtc": a["kind"] == "webrtc", "max_contacts": a["max_contacts"],
                                 "secret": a["secret"], "disabled": False}
            elif a["action"] == "update":
                # setdefault: a live copy may have its own pending extensions
                self.ext.setdefault(num, {"number": num}).update(name=a["name"],
                                                                 max_contacts=a["max_contacts"])
            elif a["action"] in ("set_password", "enable"):
                self.ext[num].update(secret=a["secret"], disabled=False)
            elif a["action"] == "disable":
                self.ext[num].update(disabled=True)
            elif a["action"] == "delete":
                self.ext.pop(num)
            out.append({"number": num, "action": a["action"], "ok": True, "error": ""})
            if "cid_number" in a and not self.old:
                self.ext[num]["cid_number"] = a["cid_number"]
                out[-1]["cid_number"] = a["cid_number"]
        return out


PBX_ROWS = [
    {"number": "139", "name": "Kim", "tech": "pjsip", "webrtc": False, "max_contacts": 3,
     "secret": "pbxsecret139xyz", "disabled": False},
    {"number": "99136", "name": "Alice Example (Odoo)", "tech": "pjsip", "webrtc": True,
     "max_contacts": 1, "secret": "pbxsecret99136x", "disabled": False},
    {"number": "117", "name": "Grace & Erin & Fiona", "tech": "pjsip", "webrtc": False,
     "max_contacts": 3, "secret": "pbxsecret117xyz", "disabled": False},
    {"number": "171", "name": "Bob", "tech": "pjsip", "webrtc": False, "max_contacts": 3,
     "secret": "pbxsecret171xyz", "disabled": False},
]


@tagged("post_install", "-at_install", "pbx_telephony")
class TestExtensions(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Ext = cls.env["pbx.telephony.extension"]
        # a live copy may hold real extensions with these numbers
        cls.Ext.with_context(active_test=False).search(
            [("number", "in", ["139", "99136", "117", "171", "177", "99177", "178", "99139", "201",
                               "301", "302", "401", "377"])]).unlink()
        # ... and users holding them (a live copy: Alice on 139 / 99136)
        numbers = ["139", "99136", "117", "171", "177", "99177", "178", "99139", "377"]
        users = cls.env["res.users"].with_context(active_test=False)
        users.search([("pbx_extension", "in", numbers)]).write({"pbx_extension": False})
        users.search([("voip_username", "in", numbers)]).write({"voip_username": False})
        cls.cat_sales = cls.env.ref("pbx_telephony.ext_category_sales")
        cls.kim = new_test_user(cls.env, "t_bansi_k", groups="base.group_user", name="Kim Sample")
        cls.kim2 = new_test_user(cls.env, "t_bansi_d", groups="base.group_user", name="Kim Davis")
        cls.bob = new_test_user(cls.env, "t_bob", groups="base.group_user", name="Bob Example")
        cls.alice = new_test_user(cls.env, "t_nidhi_m", groups="base.group_user", name="Alice Example")
        cls.alice.voip_username = "99136"
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://pbx.test:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")

    @contextmanager
    def pbx(self, rows=None):
        fake = FakePbx(rows if rows is not None else PBX_ROWS)
        Api = type(self.env["pbx.telephony.pbx.api"])
        with patch.object(Api, "_pbx_list_extensions", lambda s, number=None: fake.list(number)), \
                patch.object(Api, "_pbx_apply", lambda s, actions: fake.apply(actions)):
            yield fake

    def audit_text(self):
        rows = self.env["pbx.telephony.audit"].sudo().search([])
        return " ".join(str(v) for r in rows for v in (r.summary, r.old_value, r.new_value,
                                                         r.pbx_message))

    # ------------------------------------------------------------------
    def test_crud_push_and_tracking(self):
        with self.pbx([]) as fake:
            ext = self.Ext.create({"number": "177", "name": "Carol Example", "kind": "desk",
                                   "category_id": self.cat_sales.id, "person_name": "Carol Example"})
            self.assertEqual(ext.pbx_state, "draft")
            ext.action_pbx_push()
            self.assertEqual(ext.pbx_state, "synced")
            self.assertTrue(ext.on_pbx)
            secret = ext.sudo().secret
            self.assertEqual(len(secret), 20)
            self.assertTrue(secret.isalnum())
            self.assertEqual(fake.ext["177"]["secret"], secret)
            self.assertEqual(fake.requests[-1][0]["kind"], "pjsip")
            # rename -> pending -> one update action
            ext.write({"name": "Carol R Example", "max_contacts": 2})
            self.assertEqual(ext.pbx_state, "pending")
            ext.action_pbx_push()
            self.assertEqual(fake.requests[-1], [{"action": "update", "number": "177",
                                                  "name": "Carol R Example", "max_contacts": 2}])
            self.assertEqual((ext.pbx_state, fake.ext["177"]["name"]), ("synced", "Carol R Example"))
            # disable / enable
            ext.pbx_enabled = False
            ext.action_pbx_push()
            self.assertTrue(fake.ext["177"]["disabled"])
            ext.pbx_enabled = True
            ext.action_pbx_push()
            self.assertEqual(fake.requests[-1][0]["action"], "enable")
            self.assertFalse(fake.ext["177"]["disabled"])
        # number / kind cannot change once on FreePBX
        with self.assertRaises(UserError):
            ext.number = "178"
        with self.assertRaises(UserError):
            ext.kind = "browser"
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.Ext.create({"number": "17a", "name": "X"})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.Ext.create({"number": "179", "name": 'Bad "name" <x>'})
        # change log: who/what, never a password
        log = self.env["pbx.telephony.audit"].search([("extension_id", "=", ext.id)])
        self.assertIn("name", log.mapped("field_name"))
        self.assertIn("Carol R Example", log.mapped("new_value"))
        self.assertNotIn(secret, self.audit_text())

    def test_push_errors(self):
        with self.pbx([]) as fake:
            fake.fail["177"] = "bad name"
            ext = self.Ext.create({"number": "177", "name": "Carol", "kind": "desk"})
            ext.action_pbx_push()
            self.assertEqual(ext.pbx_state, "error")
            self.assertIn("bad name", ext.pbx_error)
            fake.down = True
            ext.action_pbx_push()
            self.assertIn("unreachable", ext.pbx_error)
            fake.down = False
            fake.fail.clear()
            self.Ext._cron_pbx_push_pending()  # cron only retries what is on FreePBX
            self.assertEqual(ext.pbx_state, "error")
            ext.action_pbx_push()
            self.assertEqual(ext.pbx_state, "synced")

    def test_user_link_sets_primary_extension(self):
        ext = self.Ext.create({"number": "177", "name": "Bob", "kind": "desk", "user_id": self.bob.id})
        self.assertEqual(self.bob.pbx_extension, "177")
        browser = self.Ext.create({"number": "99177", "name": "Bob (Odoo)", "kind": "browser",
                                   "user_id": self.bob.id, "secret": "BrowserSecret12345"})
        self.assertEqual((self.bob.voip_username, self.bob.voip_password),
                         ("99177", "BrowserSecret12345"))
        ext.user_id = self.kim
        self.assertFalse(self.bob.pbx_extension)
        self.assertEqual(self.kim.pbx_extension, "177")
        browser.user_id = False
        self.assertFalse(self.bob.voip_username)
        # routing still finds the user by pbx_extension
        self.assertEqual(self.env["res.users"]._pbx_find_by_extension("177"), self.kim)

    def test_push_fills_browser_password_of_linked_user(self):
        # 2 Oct 2026: a browser extension created without a password got one
        # at push time, but the linked user's VOIP tab stayed without it
        with self.pbx([]) as fake:
            ext = self.Ext.create({"number": "99177", "name": "Bob (Odoo)", "kind": "browser",
                                   "user_id": self.bob.id})
            self.assertEqual(self.bob.voip_username, "99177")
            ext.action_pbx_push()
            secret = ext.sudo().secret
            self.assertTrue(secret)
            self.assertEqual(fake.ext["99177"]["secret"], secret)
            self.assertEqual(self.bob.sudo().voip_password, secret)

    def test_sync_button_from_list_header(self):
        # 2 Oct 2026: the list-header button passes the selected rows
        # (TypeError "takes 1 positional argument but 2 were given")
        from odoo.api import call_kw
        some = self.Ext.create({"number": "177", "name": "Selected Row", "kind": "desk"})
        with self.pbx():
            for ids in ([some.id], []):
                res = call_kw(self.Ext, "action_pbx_sync_from_pbx", [ids], {})
                self.assertEqual(res["tag"], "display_notification")

    def test_sync_and_drift(self):
        # seeded before the first sync (upgrade): Alice's browser login
        seeded = self.Ext._pbx_seed_from_users()
        self.assertIn("99136", seeded.mapped("number"))
        own = self.Ext.create({"number": "178", "name": "Only In Odoo", "kind": "desk"})
        with self.pbx() as fake:
            res = self.Ext.action_pbx_sync_from_pbx()
            self.assertEqual(res["tag"], "display_notification")
            self.assertEqual(fake.requests, [])  # a sync never pushes
        e139 = self.Ext.search([("number", "=", "139")])
        self.assertEqual((e139.name, e139.kind, e139.pbx_state), ("Kim", "desk", "synced"))
        self.assertEqual(e139.sudo().secret, "pbxsecret139xyz")
        self.assertTrue(e139.has_drift)  # was only on FreePBX
        n = self.Ext.search([("number", "=", "99136")])
        self.assertEqual(n, seeded.filtered(lambda e: e.number == "99136"))
        self.assertEqual((n.kind, n.user_id, n.has_drift), ("browser", self.alice, False))
        self.assertEqual(n.sudo().secret, "pbxsecret99136x")
        self.assertEqual(own.drift, "Not on FreePBX")
        # second sync: someone renamed 171 in the FreePBX GUI and changed its password
        k = self.Ext.search([("number", "=", "171")])
        k.with_context(pbx_from_pbx=True).write({"has_drift": False, "drift": False})
        rows = [dict(r) for r in PBX_ROWS]
        rows[3].update(name="Bob E", secret="changedOnPbx123")
        with self.pbx(rows) as fake:
            self.Ext.action_pbx_sync_from_pbx()
            self.assertEqual(fake.requests, [])
        self.assertIn("name on FreePBX: Bob E", k.drift)
        self.assertIn("password differs", k.drift)
        self.assertEqual(k.name, "Bob")  # Odoo is the master
        self.assertEqual(k.pbx_state, "synced")  # nothing pushed automatically
        k.action_pbx_take_pbx_values()
        self.assertEqual((k.name, k.has_drift), ("Bob E", False))
        self.assertNotIn("pbxsecret", self.audit_text())

    def test_mapping_suggestions(self):
        with self.pbx():
            self.Ext.action_pbx_sync_from_pbx()
        get = lambda n: self.Ext.search([("number", "=", n)])  # noqa: E731
        # names are compared among these users (a live copy has the real Kims)
        mine = self.kim | self.kim2 | self.bob | self.alice
        user, score, reason = get("171")._pbx_user_suggestion(mine)
        self.assertEqual((user, score), (self.bob, 80))
        user, score, reason = get("139")._pbx_user_suggestion(mine)  # two Kims
        self.assertFalse(user)
        self.assertIn("Ambiguous", reason)
        user, score, reason = get("117")._pbx_user_suggestion(mine)
        self.assertFalse(user)
        self.assertIn("Shared desk", reason)
        self.kim.pbx_extension = "139"  # an explicit PBX Extension wins
        user, score, _r = get("139")._pbx_user_suggestion(mine)
        self.assertEqual((user, score), (self.kim, 100))
        action = self.Ext.action_pbx_map_users()
        wizard = self.env[action["res_model"]].browse(action["res_id"])
        line = wizard.line_ids.filtered(lambda ln: ln.number == "171")
        self.assertFalse(wizard.line_ids.filtered(lambda ln: ln.number == "117").user_id)
        line.write({"user_id": self.bob.id, "confirm": True})
        wizard.action_apply()
        self.assertEqual(get("171").user_id, self.bob)
        self.assertEqual(self.bob.pbx_extension, "171")
        self.assertFalse(get("117").user_id)

    def test_add_user_wizard_odoo_user(self):
        Wizard = self.env["pbx.telephony.add_user.wizard"]
        with self.pbx(PBX_ROWS) as fake:
            wiz = Wizard.create({"mode": "odoo", "user_id": self.bob.id, "number": "139",
                                 "category_id": self.cat_sales.id})
            with self.assertRaisesRegex(UserError, "already exists on FreePBX"):
                wiz.action_create()
            wiz = Wizard.create({"mode": "odoo", "user_id": self.bob.id, "number": "177",
                                 "category_id": self.cat_sales.id, "create_browser": True,
                                 "add_devices": True})
            wiz._onchange_number()
            self.assertEqual(wiz.browser_number, "99177")
            wiz.action_create()
            self.assertEqual(wiz.state, "done")
            self.assertEqual(len(fake.requests), 1)  # one push, one FreePBX reload
            acts = {a["number"]: a for a in fake.requests[0]}
            self.assertEqual((acts["177"]["kind"], acts["99177"]["kind"]), ("pjsip", "webrtc"))
            self.assertEqual((acts["177"]["max_contacts"], acts["99177"]["max_contacts"]), (3, 1))
            self.assertNotEqual(acts["177"]["secret"], acts["99177"]["secret"])
        desk, browser = wiz.desk_extension_id, wiz.browser_extension_id
        self.assertEqual((desk.pbx_state, browser.pbx_state), ("synced", "synced"))
        self.assertEqual(self.bob.pbx_extension, "177")
        self.assertEqual(self.bob.voip_username, "99177")
        self.assertEqual(self.bob.voip_password, browser.sudo().secret)
        self.assertEqual(sorted(self.bob.pbx_device_ids.mapped("extension")), ["177", "99177"])
        self.assertEqual(desk.device_ids.mapped("extension"), ["177"])
        # number taken in Odoo now
        wiz2 = Wizard.create({"mode": "odoo", "user_id": self.kim.id, "number": "177",
                              "create_browser": False})
        with self.pbx([]), self.assertRaisesRegex(UserError, "already exists in Odoo"):
            wiz2.action_create()
        action = wiz.action_linphone_setup()
        self.assertEqual(action["res_model"], "pbx.telephony.provision.wizard")
        self.assertNotIn(acts["177"]["secret"], self.audit_text())

    def test_add_user_wizard_person(self):
        with self.pbx([]) as fake:
            wiz = self.env["pbx.telephony.add_user.wizard"].create({
                "mode": "person", "person_name": "Leo Driver", "person_email": "leo@example.com",
                "person_mobile": "9990012345", "number": "178", "create_browser": True,
                "desk_kind": "softphone"})
            wiz._onchange_mode()
            wiz.action_create()
            self.assertEqual([a["number"] for a in fake.requests[0]], ["178"])  # no browser phone
        ext = wiz.desk_extension_id
        self.assertEqual((ext.person_name, ext.kind, ext.user_id), ("Leo Driver", "softphone",
                                                                    self.env["res.users"]))
        self.assertFalse(wiz.browser_extension_id)

    def test_password_reset_and_show(self):
        with self.pbx([]) as fake:
            desk = self.Ext.create({"number": "177", "name": "Bob", "kind": "desk",
                                    "user_id": self.bob.id})
            browser = self.Ext.create({"number": "99177", "name": "Bob (Odoo)", "kind": "browser",
                                       "user_id": self.bob.id})
            (desk | browser)._pbx_push()
            old = browser.sudo().secret
            res = browser.action_pbx_reset_password()
            self.assertEqual(res["tag"], "display_notification")
            new = browser.sudo().secret
            self.assertNotEqual(old, new)
            self.assertEqual(fake.ext["99177"]["secret"], new)
            self.assertEqual(self.bob.voip_password, new)
            tok, _plain = self.env["pbx.telephony.provision.token"]._pbx_issue(desk)
            res = desk.action_pbx_reset_password()
            self.assertEqual(res["res_model"], "pbx.telephony.provision.wizard")  # new QR offered
            self.assertTrue(tok.revoked)
            self.assertEqual(fake.ext["177"]["secret"], desk.sudo().secret)
        shown = desk.action_pbx_show_password()
        self.assertIn(desk.sudo().secret, shown["params"]["message"])
        log = self.env["pbx.telephony.audit"].search([("action", "=", "password_view")])
        self.assertEqual(log.user_id, self.env.user)
        text = self.audit_text()
        for secret in (old, new, desk.sudo().secret):
            self.assertNotIn(secret, text)
        # managers only
        agent = new_test_user(self.env, "t_agent_pw", groups="base.group_user")
        with self.assertRaises(AccessError):
            desk.with_user(agent).action_pbx_show_password()

    def test_leaver(self):
        partner = self.env["res.partner"].create({"name": "Cust L", "mobile": "9000099999"})
        self.Affinity._pbx_touch("+919000099999", self.bob, fields.Datetime.now() - timedelta(days=1),
                                  "inbound", partner=partner, duration=60)
        with self.pbx([]) as fake:
            desk = self.Ext.create({"number": "177", "name": "Bob", "kind": "desk",
                                    "user_id": self.bob.id})
            browser = self.Ext.create({"number": "99177", "name": "Bob (Odoo)", "kind": "browser",
                                       "user_id": self.bob.id})
            (desk | browser)._pbx_push()
            self.bob.action_pbx_create_standard_devices()
            tok, _plain = self.env["pbx.telephony.provision.token"]._pbx_issue(desk)
            action = self.bob.action_pbx_leaver()
            wiz = self.env[action["res_model"]].with_context(action["context"]).create(
                {"portfolio": "transfer", "to_user_id": self.sales_user.id})
            self.assertEqual(wiz.extension_ids, desk | browser)
            wiz.action_confirm()
            self.assertTrue(fake.ext["177"]["disabled"] and fake.ext["99177"]["disabled"])
        self.assertTrue(tok.revoked)
        self.assertFalse(desk.pbx_enabled)
        self.assertTrue(desk.pbx_disabled)
        self.assertEqual(desk.pbx_state, "synced")
        self.assertFalse(self.bob.with_context(active_test=False).pbx_device_ids.filtered("active"))
        self.assertFalse(self.bob.pbx_extension or self.bob.voip_username
                         or self.bob.voip_password)
        self.assertFalse(desk.user_id)
        self.assertIn("left", desk.notes)
        aff = self.Affinity.search([("phone", "=", "+919000099999")])
        self.assertEqual(aff.user_id, self.sales_user)
        self.assertTrue(self.env["pbx.telephony.audit"].search([("action", "=", "leaver")]))
        # delete variant keeps nothing on FreePBX
        with self.pbx([dict(PBX_ROWS[3])]) as fake:
            self.Ext.action_pbx_sync_from_pbx()
            k = self.Ext.search([("number", "=", "171")])
            wiz = self.env["pbx.telephony.leaver.wizard"].create(
                {"extension_ids": [(6, 0, k.ids)], "pbx_action": "delete", "portfolio": "skip"})
            wiz.action_confirm()
            self.assertNotIn("171", fake.ext)
        self.assertFalse(k.on_pbx)

    def test_device_wizard(self):
        Wiz = self.env["pbx.telephony.device.wizard"]
        wiz = Wiz.create({"user_id": self.bob.id, "kind": "desk", "number": "177",
                          "primary": True, "use_for_c2c": True, "set_call_using_desk": True})
        wiz.action_add()
        dev = self.bob.pbx_device_ids
        self.assertEqual(dev.extension, "177")
        self.assertEqual(self.bob.pbx_primary_device_id, dev)
        self.assertEqual(self.bob.pbx_c2c_device_id, dev)
        self.assertEqual(self.bob.pbx_call_using, "desk")
        with self.assertRaisesRegex(UserError, "already belongs"):
            Wiz.create({"user_id": self.kim.id, "kind": "desk", "number": "177"}).action_add()
        with self.assertRaises(UserError):
            Wiz.create({"user_id": self.kim.id, "kind": "browser", "number": "99139",
                        "use_for_c2c": True}).action_add()
        wiz = Wiz.create({"user_id": self.bob.id, "kind": "analog", "number": "377"})
        wiz.action_add()
        self.assertEqual(self.bob.pbx_primary_device_id, dev)  # unchanged
        self.assertEqual(self.bob.pbx_call_using, "desk")
        # the device shows on its extension
        ext = self.Ext.create({"number": "377", "name": "Bob analog", "kind": "analog"})
        self.assertEqual(ext.device_ids.extension, "377")
        self.assertEqual(ext.pbx_state, "unmanaged")

    def test_missed_count_and_history(self):
        Call = self.env["voip.call"]
        now = fields.Datetime.now()
        mk = lambda **kw: Call.create(dict({  # noqa: E731
            "phone_number": "+919000012345", "type_call": "incoming", "state": "missed",
            "pbx_direction": "inbound", "pbx_disposition": "missed", "start_date": False,
            "end_date": now}, **kw))
        mine = mk(user_id=self.tele_user.id)
        team = mk(user_id=False, pbx_team_id=self.team_tele.id)
        mk(user_id=False, pbx_team_id=self.team_sales.id)  # not my team
        old = mk(user_id=self.tele_user.id)
        old.pbx_date = now - timedelta(days=10)
        as_tele = Call.with_user(self.tele_user)
        self.assertEqual(as_tele.pbx_missed_count(), 2)
        action = as_tele.pbx_action_missed()
        self.assertEqual(as_tele.search(action["domain"]), mine | team)
        # calling back clears it
        out = Call.create({"phone_number": "+919000012345", "type_call": "outgoing",
                           "pbx_direction": "outbound", "user_id": self.tele_user.id,
                           "state": "terminated", "start_date": now + timedelta(minutes=1)})
        out._pbx_link_callbacks()
        self.assertEqual(as_tele.pbx_missed_count(), 0)
        # history filters (own calls)
        hist = as_tele.get_recent_calls("", 0, 50, pbx_filter="missed")
        self.assertEqual({c["id"] for c in hist}, {mine.id, old.id})
        self.assertTrue(all(c["pbxMissed"] for c in hist))
        self.assertEqual([c["id"] for c in as_tele.get_recent_calls("", 0, 50, pbx_filter="outgoing")],
                         [out.id])
        self.assertEqual(len(as_tele.get_recent_calls("", 0, 1)), 1)
        # call-waiting name lookup
        self.assertEqual(as_tele.pbx_caller_name("+919000012345")["name"], "Acme Traders")
        self.assertEqual(as_tele.pbx_caller_name("201")["name"], self.sales_user.name)

    def test_missed_only_rung_people(self):
        """a missed call shows to its owner and the people the PBX
        rang, not to the whole team of the number; the Odoo-phone copy of a
        call a colleague answered is a leg, not a missed call."""
        Call = self.env["voip.call"].sudo()
        now = fields.Datetime.now()
        base = {"type_call": "incoming", "pbx_direction": "inbound", "end_date": now}
        # ring group 301 + 302: tele2 answers, tele1's Odoo phone logs its copy
        copy1 = Call.create(dict(base, phone_number="+919000012345", user_id=self.tele_user.id,
                                 pbx_source="softphone", state="rejected", start_date=False))
        answered = Call.create(dict(base, phone_number="+919000012345", user_id=self.tele_user2.id,
                                    pbx_source="pbx", state="terminated", start_date=now,
                                    pbx_disposition="answered", pbx_party_numbers="301 302"))
        self.assertEqual(answered.pbx_party_user_ids, self.tele_user | self.tele_user2)
        self.assertTrue(copy1.pbx_is_leg)
        self.assertEqual(copy1.pbx_leg_of_id, answered)
        self.assertEqual(copy1.pbx_is_missed, 0)
        self.assertEqual(Call.with_user(self.tele_user).pbx_missed_count(), 0)
        # nobody answers; only 301 rang: tele2 (same team, not rung) does not see it
        missed = Call.create(dict(base, phone_number="+919876520006", user_id=False,
                                  pbx_team_id=self.team_tele.id, pbx_source="pbx",
                                  state="missed", start_date=False, pbx_disposition="missed",
                                  pbx_party_numbers="301"))
        self.env.flush_all()  # as the call event's commit does
        as_tele1 = self.env["voip.call"].with_user(self.tele_user)
        as_tele2 = self.env["voip.call"].with_user(self.tele_user2)
        self.assertEqual(as_tele1.search(as_tele1.pbx_action_missed()["domain"]), missed)
        self.assertEqual(as_tele2.pbx_missed_count(), 0)
        self.assertFalse(as_tele2.search([("id", "=", missed.id)]))  # record rule
        # Odoo phone History: tele1 sees the missed call, not its own copy
        hist = {c["id"] for c in as_tele1.get_recent_calls("", 0, 50)}
        self.assertIn(missed.id, hist)
        self.assertNotIn(copy1.id, hist)
        self.assertIn(missed.id, {c["id"] for c in as_tele1.get_recent_calls("", 0, 50, pbx_filter="missed")})
        self.assertNotIn(missed.id, {c["id"] for c in as_tele2.get_recent_calls("", 0, 50)})

    def test_missed_bus_notification(self):
        sent = []
        Users = type(self.env["res.users"])
        orig = Users._bus_send

        def spy(users, notification_type, message, /, **kw):
            sent.extend((u.id, notification_type) for u in users)
            return orig(users, notification_type, message, **kw)

        with patch.object(Users, "_bus_send", spy):
            self.Router.record_call_event({"uniqueid": "busm1", "direction": "inbound",
                                           "caller": "9000012345", "extension": "301", "answered": 0})
        self.assertIn((self.tele_user.id, "pbx_telephony/missed"), sent)
