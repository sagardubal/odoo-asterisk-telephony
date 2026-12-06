# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import json
from datetime import timedelta

from markupsafe import Markup

from odoo import fields
from odoo.tests import HttpCase, new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestSipMessaging(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Msg = cls.env["pbx.telephony.sip_message"]
        cls.desk1 = new_test_user(cls.env, "desk117a", groups="base.group_user")
        cls.desk2 = new_test_user(cls.env, "desk117b", groups="base.group_user")
        (cls.desk1 | cls.desk2).write({"pbx_extension": "117"})
        Group = cls.env["pbx.telephony.chat_group"]
        cls.sales_group = Group.create(
            {"name": "Sales", "number": "701",
             "user_ids": [(6, 0, (cls.sales_user | cls.tele_user | cls.tele_user2).ids)]}
        )
        cls.care_group = Group.create(
            {"name": "Care", "number": "702", "user_ids": [(6, 0, cls.care_user.ids)]}
        )
        cls._n = 0

    def _in(self, frm, to, text="hello", **kw):
        type(self)._n += 1
        payload = {"uid": f"t{self._n}", "from": frm, "to": to, "text": text}
        payload.update(kw)
        return self.Msg.process_inbound(payload)

    def _dm(self, a, b):
        return self.env["discuss.channel"].search(
            [("channel_type", "=", "chat"),
             ("channel_member_ids.partner_id", "=", a.partner_id.id),
             ("channel_member_ids.partner_id", "=", b.partner_id.id)]
        )

    def _outbox(self, **domain):
        dom = [("direction", "=", "out")] + [(k, "=", v) for k, v in domain.items()]
        return self.Msg.search(dom)

    # --- mapping -------------------------------------------------------
    def test_extension_mapping(self):
        Users = self.env["res.users"]
        self.assertEqual(Users._pbx_users_for_desk("301"), self.tele_user)
        self.assertEqual(Users._pbx_users_for_desk("117"), self.desk1 | self.desk2)
        browser = new_test_user(self.env, "browser150", groups="base.group_user")
        browser.voip_username = "991501"
        self.assertEqual(browser._pbx_desk_extension(), "150")
        self.assertEqual(Users._pbx_users_for_desk("150"), browser)
        self.assertFalse(Users._pbx_users_for_desk("999"))

    # --- phone -> Odoo -------------------------------------------------
    def test_direct_delivered_goes_to_dm_without_echo(self):
        res = self._in("201", "301", "Order ready?", delivered=["301"])
        self.assertTrue(res["ok"])
        dm = self._dm(self.sales_user, self.tele_user)
        self.assertEqual(len(dm), 1)
        msg = dm.message_ids[:1]
        self.assertIn("Order ready?", msg.body)
        self.assertEqual(msg.author_id, self.sales_user.partner_id)
        # already delivered on SIP: nothing queued, nothing echoed back
        self.assertFalse(self._outbox())
        self.assertEqual(res["queued"], 0)

    def test_direct_offline_is_queued(self):
        res = self._in("201", "302", "call me", undelivered=["302"])
        self.assertEqual(res["queued"], 1)
        row = self._outbox(to_ext="302")
        self.assertEqual((row.text, row.from_ext, row.state), ("call me", "201", "queued"))
        self.assertAlmostEqual(
            (row.expires_at - row.create_date).total_seconds(), 72 * 3600, delta=60
        )

    def test_idempotent_and_validation(self):
        payload = {"uid": "same", "from": "201", "to": "301", "text": "x"}
        self.assertTrue(self.Msg.process_inbound(payload)["ok"])
        self.assertTrue(self.Msg.process_inbound(payload)["duplicate"])
        self.assertEqual(self._in("999", "301")["error"], "unknown_sender")
        self.assertEqual(self._in("201", "999")["error"], "unknown_recipient")
        self.assertEqual(self._in("201", "301", "   ")["error"], "bad_payload")
        self.assertEqual(self._in("sip:x", "301")["error"], "bad_payload")

    def test_html_is_escaped_and_length_capped(self):
        self._in("201", "301", '<script>alert(1)</script><b>hi</b>\x07' + "y" * 3000)
        body = self._dm(self.sales_user, self.tele_user).message_ids[:1].body
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("\x07", body)
        log = self.Msg.search([("direction", "=", "in")], limit=1)
        self.assertEqual(len(log.text), 2000)

    def test_group_fan_out_and_membership(self):
        res = self._in("201", "701", "stock update", delivered=["301"], undelivered=["302", "201"])
        self.assertTrue(res["ok"])
        channel = self.sales_group.channel_id
        self.assertIn("stock update", channel.message_ids[:1].body)
        rows = self._outbox()
        self.assertEqual(rows.mapped("to_ext"), ["302"])  # never back to the sender
        self.assertEqual(rows.text, f"[Sales] {self.sales_user.name}: stock update")
        self.assertEqual(rows.from_ext, "701")
        # non-member is refused and nothing is posted
        before = len(channel.message_ids)
        res = self._in("401", "701", "let me in")
        self.assertEqual(res["error"], "not_member")
        self.assertEqual(len(channel.message_ids), before)
        self.assertEqual(
            self.Msg.search([("state", "=", "rejected")], limit=1).last_error, "not a member"
        )

    def test_shared_desk_is_store_less(self):
        """Messages to/from a shared desk are never posted or stored."""
        channels_before = self.env["discuss.channel"].search_count([])
        self.assertEqual(self._in("201", "117", "private", undelivered=["117"])["error"], "shared_desk")
        self.assertEqual(self._in("117", "201", "reply", delivered=["201"])["error"], "shared_desk")
        self.assertEqual(self.env["discuss.channel"].search_count([]), channels_before)
        self.assertFalse(self.Msg.search([("text", "in", ("private", "reply"))]))
        self.assertFalse(self._outbox())
        # a Discuss DM with someone who sits at a shared desk is not bridged
        dm = self.env["discuss.channel"].with_user(self.sales_user).channel_get(
            [self.desk1.partner_id.id]
        )
        dm = self.env["discuss.channel"].browse(dm.id)
        dm.with_user(self.sales_user).message_post(
            body="to the desk user", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        dm.with_user(self.desk1).message_post(
            body="from the desk user", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        self.assertFalse(self._outbox())

    def test_shared_desk_in_group_posts_as_desk(self):
        self.sales_group.user_ids = [(4, self.desk1.id)]
        res = self._in("117", "701", "desk update", undelivered=["301"])
        self.assertTrue(res["ok"])
        msg = self.sales_group.channel_id.message_ids[:1]
        self.assertIn("Desk 117: desk update", msg.body)
        self.assertEqual(msg.author_id, self.env.ref("base.partner_root"))
        self.assertEqual(self._outbox(to_ext="301").text, "[Sales] Desk 117: desk update")

    def test_users_without_desk_extension_stay_in_odoo(self):
        noext = new_test_user(self.env, "noext", groups="base.group_user")
        dm = self.env["discuss.channel"].with_user(noext).channel_get(
            [self.sales_user.partner_id.id]
        )
        self.env["discuss.channel"].browse(dm.id).with_user(noext).message_post(
            body="app only", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        self.sales_group.user_ids = [(4, noext.id)]
        self.sales_group.channel_id.with_user(noext).message_post(
            body="group from app", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        self.assertFalse(self._outbox())
        self.assertFalse(self.Msg.search([("from_ext", "in", ("", "0", False))]))

    # --- Odoo -> phone -------------------------------------------------
    def test_discuss_dm_to_phone(self):
        channel = self.env["discuss.channel"].with_user(self.tele_user).channel_get(
            [self.sales_user.partner_id.id]
        )
        channel = self.env["discuss.channel"].browse(channel.id)
        att = self.env["ir.attachment"].with_user(self.tele_user).create(
            {"name": "price.pdf", "raw": b"x"}
        )
        channel.with_user(self.tele_user).message_post(
            body=Markup("<p>Hello <b>Ralph</b></p>"), message_type="comment",
            subtype_xmlid="mail.mt_comment", attachment_ids=[att.id],
        )
        row = self._outbox(to_ext="201")
        self.assertEqual(row.text, f"{self.tele_user.name}: Hello *Ralph* (+1 attachment(s) in Odoo)")
        self.assertEqual(row.from_ext, "301")
        # opt-out
        self.sales_user.pbx_sip_chat = False
        channel.with_user(self.tele_user).message_post(
            body="again", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        self.assertEqual(len(self._outbox(to_ext="201")), 1)
        # notifications are never bridged
        channel.message_post(body="joined", message_type="notification")
        self.assertEqual(len(self._outbox()), 1)

    def test_discuss_group_to_phones(self):
        self.sales_group.channel_id.with_user(self.sales_user).message_post(
            body="meeting at 5", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        rows = self._outbox()
        self.assertEqual(sorted(rows.mapped("to_ext")), ["301", "302"])
        self.assertEqual(set(rows.mapped("text")), {f"[Sales] {self.sales_user.name}: meeting at 5"})
        self.assertEqual(set(rows.mapped("from_ext")), {"701"})

    def test_outbox_ack_retry_and_expiry(self):
        self._in("201", "302", "a", undelivered=["302"])
        self._in("201", "301", "b", undelivered=["301"])
        pending = self.Msg.outbox_pending()
        self.assertEqual({p["to"] for p in pending}, {"301", "302"})
        by_to = {p["to"]: p["id"] for p in pending}
        self.Msg.outbox_ack([
            {"id": by_to["301"], "result": "sent"},
            {"id": by_to["302"], "result": "offline", "error": "no contact"},
        ])
        sent = self._outbox(to_ext="301")
        waiting = self._outbox(to_ext="302")
        self.assertEqual(sent.state, "sent")
        self.assertEqual((waiting.state, waiting.attempts, waiting.last_error), ("queued", 1, "no contact"))
        self.assertGreater(waiting.next_try, fields.Datetime.now())
        self.assertFalse(self.Msg.outbox_pending())  # not due yet
        waiting.next_try = fields.Datetime.now() - timedelta(seconds=1)
        self.assertEqual(len(self.Msg.outbox_pending()), 1)
        waiting.expires_at = fields.Datetime.now() - timedelta(seconds=1)
        self.assertFalse(self.Msg.outbox_pending())
        self.assertEqual(waiting.state, "expired")
        # acks for finished rows are ignored
        self.assertEqual(self.Msg.outbox_ack([{"id": sent.id, "result": "offline"}])["acked"], 0)

    # --- groups ----------------------------------------------------------
    def test_group_number_rules_and_channel_sync(self):
        Group = self.env["pbx.telephony.chat_group"]
        for bad in ("650", "7000", "800", "abc"):
            with self.assertRaises(Exception), self.cr.savepoint():
                Group.create({"name": "x", "number": bad})
        self.care_user.pbx_extension = "705"
        with self.assertRaises(Exception), self.cr.savepoint():
            Group.create({"name": "clash", "number": "705"})
        channel = self.sales_group.channel_id
        self.assertEqual(channel.channel_type, "group")
        self.sales_group.user_ids = [(3, self.tele_user2.id)]
        self.assertNotIn(self.tele_user2.partner_id, channel.channel_member_ids.partner_id)
        self.assertFalse(self.sales_group._is_member_ext("302"))

    # --- directory -------------------------------------------------------
    def test_directory_export_privacy(self):
        self.tele_emp.write({"mobile_phone": "9000077777", "job_title": "Telecaller"})
        data = self.Router.export_directory()
        tele = next(p for p in data["people"] if p["ext"] == "301")
        self.assertEqual(tele["title"], "Telecaller")
        self.assertEqual(tele["department"], "Tele Sales")  # team when no department
        self.assertEqual(tele["mobile"], "")  # not published by default
        self.tele_user.pbx_directory_show_mobile = True
        tele = next(p for p in self.Router.export_directory()["people"] if p["ext"] == "301")
        self.assertEqual(tele["mobile"], "+919000077777")
        self.assertTrue(data["desks"]["117"]["shared"])
        self.assertIn({"number": "701", "name": "Sales", "members": ["201", "301", "302"]}, data["groups"])
        self.assertIn({"number": "800", "name": "Conference Room"}, data["conferences"])
        self.tele_user.active = False
        exts = [p["ext"] for p in self.Router.export_directory()["people"]]
        self.assertNotIn("301", exts)


@tagged("post_install", "-at_install", "pbx_telephony")
class TestSipEndpoints(HttpCase):
    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.route_token", "tk")
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.allowed_ips", "")
        self.a = new_test_user(self.env, "sipa", groups="base.group_user")
        self.b = new_test_user(self.env, "sipb", groups="base.group_user")
        self.a.pbx_extension, self.b.pbx_extension = "181", "182"

    def _post(self, path, data, token="tk"):
        return self.url_open(path, data=json.dumps(data),
                             headers={"Content-Type": "application/json", "X-PBX-Token": token})

    def test_bridge_endpoints(self):
        msg = {"uid": "e1", "from": "181", "to": "182", "text": "hi", "undelivered": ["182"]}
        self.assertEqual(self._post("/pbx_telephony/sip_message", msg, "bad").status_code, 403)
        res = self._post("/pbx_telephony/sip_message", msg)
        self.assertEqual(res.status_code, 200, res.text)
        out = self.url_open("/pbx_telephony/sip_outbox", headers={"X-PBX-Token": "tk"}).json()
        row = next(m for m in out["messages"] if m["to"] == "182")
        self.assertEqual(row["text"], "hi")
        ack = self._post("/pbx_telephony/sip_outbox/ack", {"results": [{"id": row["id"], "result": "sent"}]})
        self.assertEqual(ack.json()["acked"], 1)
        d = self.url_open("/pbx_telephony/directory", headers={"X-PBX-Token": "tk"}).json()
        self.assertIn("182", [p["ext"] for p in d["people"]])
        self.assertEqual(self.url_open("/pbx_telephony/directory").status_code, 403)


@tagged("post_install", "-at_install", "pbx_telephony")
class TestDeskPrecedence(PbxTelephonyCase):
    def test_explicit_extension_beats_voip_username(self):
        # an old softphone login "201" must not make desk 201 "shared"
        legacy = new_test_user(self.env, "legacy201", groups="base.group_user")
        legacy.voip_username = "201"
        Users = self.env["res.users"]
        self.assertEqual(Users._pbx_users_for_desk("201"), self.sales_user)
        data = self.Router.export_directory()
        self.assertFalse(data["desks"]["201"]["shared"])
        self.assertNotIn(f"u{legacy.id}", [p["uid"] for p in data["people"]])
        # without an explicit owner the username still counts
        self.sales_user.pbx_extension = False
        self.assertIn(legacy, Users._pbx_users_for_desk("201"))
