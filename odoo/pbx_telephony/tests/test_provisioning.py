# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import xml.etree.ElementTree as ET
from datetime import timedelta

from odoo import fields
from odoo.tests import HttpCase, new_test_user, tagged

NS = "{http://www.linphone.org/xsds/lpconfig.xsd}"


@tagged("post_install", "-at_install", "pbx_telephony")
class TestLinphoneProvisioning(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Ext = cls.env["pbx.telephony.extension"]
        Ext.with_context(active_test=False).search([("number", "in", ["177", "178"])]).unlink()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.ldap_reader_password", "Reader<&>Pw")
        icp.set_param("pbx_telephony.provision_rate_limit", "30")
        cls.env["pbx.telephony.provision.log"].sudo().search([]).unlink()
        cls.user = new_test_user(cls.env, "t_lp_user", groups="base.group_user",
                                 name="Carol 'CE' Example", email="carol@example.com")
        cls.ext = Ext.with_context(pbx_from_pbx=True).create({
            "number": "177", "name": "Carol Example", "kind": "desk", "user_id": cls.user.id,
            "secret": "S3cretPass&<x>1", "on_pbx": True, "pbx_state": "synced"})
        cls.Token = cls.env["pbx.telephony.provision.token"]

    def fetch(self, token, headers=None):
        return self.url_open(f"/pbx_telephony/lp/{token}", headers=headers or {"User-Agent": "Linphone/6.0"})

    def entries(self, xml_bytes):
        root = ET.fromstring(xml_bytes)
        self.assertEqual(root.tag, f"{NS}config")
        out = {}
        for sec in root.findall(f"{NS}section"):
            out[sec.get("name")] = {e.get("name"): e.text or "" for e in sec.findall(f"{NS}entry")}
            for e in sec.findall(f"{NS}entry"):
                self.assertEqual(e.get("overwrite"), "true")
        return out

    def test_token_lifecycle_and_xml(self):
        tok, plain = self.Token._pbx_issue(self.ext)
        self.assertNotIn(plain, tok.token_hash)
        self.assertEqual(len(tok.token_hash), 64)
        self.assertEqual(tok.state, "active")
        resp = self.fetch(plain)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no-store", resp.headers["Cache-Control"])
        self.assertTrue(resp.headers["Content-Type"].startswith("application/xml"))
        cfg = self.entries(resp.content)
        self.assertEqual(cfg["proxy_0"]["reg_proxy"], "<sip:pbx.example.com:5061;transport=tls>")
        self.assertEqual(cfg["proxy_0"]["reg_identity"], "\"Carol 'CE' Example\" <sip:177@pbx.example.com>")
        self.assertEqual(cfg["proxy_0"]["reg_expires"], "3600")
        self.assertEqual(cfg["proxy_0"]["quality_reporting_enabled"], "0")
        self.assertEqual(cfg["auth_info_0"]["passwd"], "S3cretPass&<x>1")  # escaped, round-trips
        self.assertEqual(cfg["auth_info_0"]["username"], "177")
        self.assertEqual(cfg["sip"]["default_proxy"], "0")
        self.assertEqual(cfg["video"]["capture"], "0")
        self.assertEqual([cfg[f"audio_codec_{i}"]["mime"] for i in range(3)], ["opus", "PCMA", "PCMU"])
        self.assertIn("ice", cfg["nat_policy_0"]["protocols"])
        ldap = cfg["ldap_0"]
        self.assertEqual(ldap["server"], "ldaps://pbx.example.com:636")
        self.assertEqual(ldap["bind_dn"], "cn=directory-reader,ou=system,dc=example,dc=com")
        self.assertEqual(ldap["password"], "Reader<&>Pw")
        self.assertEqual(ldap["filter"], "(&(objectClass=inetOrgPerson)(|(cn=*%s*)(telephoneNumber=%s*)))")
        self.assertEqual((ldap["name_attribute"], ldap["sip_attribute"], ldap["enable"]),
                         ("displayName", "telephoneNumber", "1"))
        self.assertEqual(cfg["misc"]["transient_provisioning"], "1")
        tok.invalidate_recordset()
        self.assertEqual(tok.downloads, 1)
        # download limit (3)
        self.assertEqual(self.fetch(plain).status_code, 200)
        self.assertEqual(self.fetch(plain).status_code, 200)
        r = self.fetch(plain)
        self.assertEqual((r.status_code, r.text), (404, "Not found"))
        tok.invalidate_recordset()
        self.assertEqual((tok.downloads, tok.state), (3, "used"))
        logs = self.env["pbx.telephony.provision.log"].search([("token_id", "=", tok.id)])
        self.assertEqual(sorted(logs.mapped("result")), ["denied", "ok", "ok", "ok"])
        self.assertEqual(set(logs.mapped("user_agent")), {"Linphone/6.0"})
        # nothing stored or logged holds the token or a password
        for log in logs:
            for value in (log.ip, log.user_agent, log.reason):
                self.assertNotIn(plain, str(value))
        audit = " ".join(self.env["pbx.telephony.audit"].search([]).mapped("summary"))
        self.assertNotIn(plain, audit)
        self.assertNotIn("S3cretPass", audit)

    def test_404s(self):
        tok, plain = self.Token._pbx_issue(self.ext)
        self.assertEqual(self.fetch("nope" * 6).status_code, 404)
        # expired
        tok.sudo().expires_at = fields.Datetime.now() - timedelta(minutes=1)
        self.assertEqual(self.fetch(plain).status_code, 404)
        # re-issuing revokes the older link
        tok2, plain2 = self.Token._pbx_issue(self.ext)
        tok3, plain3 = self.Token._pbx_issue(self.ext)
        self.assertTrue(tok2.revoked)
        self.assertEqual(self.fetch(plain2).status_code, 404)
        # disabled extension
        self.ext.with_context(pbx_from_pbx=True).pbx_enabled = False
        self.assertEqual(self.fetch(plain3).status_code, 404)
        self.ext.with_context(pbx_from_pbx=True).pbx_enabled = True
        self.assertEqual(self.fetch(plain3).status_code, 200)
        tok3.action_revoke()
        self.assertEqual(self.fetch(plain3).status_code, 404)
        reasons = self.env["pbx.telephony.provision.log"].search([]).mapped("reason")
        for reason in ("not_found", "expired", "revoked", "extension_disabled"):
            self.assertIn(reason, reasons)

    def test_rate_limit(self):
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.provision_rate_limit", "5")
        tok, plain = self.Token._pbx_issue(self.ext)
        codes = [self.fetch("bad-token-%s" % i).status_code for i in range(5)]
        self.assertEqual(codes, [404] * 5)
        self.assertEqual(self.fetch(plain).status_code, 429)  # even a good link
        tok.invalidate_recordset()
        self.assertEqual(tok.downloads, 0)
        self.assertIn("rate_limited", self.env["pbx.telephony.provision.log"].search([]).mapped("result"))

    def test_no_ldap_without_password(self):
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.ldap_reader_password", "")
        _tok, plain = self.Token._pbx_issue(self.ext)
        cfg = self.entries(self.fetch(plain).content)
        self.assertNotIn("ldap_0", cfg)

    def test_dialog_pdf_and_mail(self):
        action = self.ext.action_pbx_linphone_setup()
        wiz = self.env[action["res_model"]].browse(action["res_id"])
        self.assertTrue(wiz.url.endswith(f"/pbx_telephony/lp/{wiz.token}"))
        self.assertTrue(wiz.qr_image)
        self.assertEqual(wiz.email_to, "carol@example.com")
        html = self.env["ir.actions.report"]._render_qweb_html(
            "pbx_telephony.action_report_linphone_setup", wiz.ids)[0].decode()
        self.assertIn(wiz.url, html)
        self.assertIn("data:image/png;base64", html)
        self.assertIn("Fetch remote configuration", html)
        # ir.actions.report, or the company document-layout step on a fresh database
        self.assertIn(wiz.action_download_pdf()["type"], ("ir.actions.report", "ir.actions.act_window"))
        wiz.action_send()
        mail = self.env["mail.mail"].sudo().search([("email_to", "=", "carol@example.com")], limit=1)
        self.assertTrue(mail)
        self.assertEqual(len(mail.attachment_ids), 1)
        self.assertNotIn(wiz.token, mail.body_html or "")
        self.assertTrue(wiz.sent)
        token_rec = wiz.token_id
        wiz.action_close()
        self.assertFalse(wiz.token)
        # revoking the link deletes the PDF that carried it
        token_rec.action_revoke()
        self.assertFalse(self.env["ir.attachment"].sudo().search(
            [("res_model", "=", token_rec._name), ("res_id", "=", token_rec.id)]))

    def test_barcode_route_odoo18(self):
        """Odoo 18 community still serves /report/barcode (checked as asked);
        the setup dialog uses the same generator server-side so the secret
        link never appears in a URL."""
        self.authenticate("admin", "admin")
        r = self.url_open("/report/barcode/?barcode_type=QR&value=test&width=120&height=120")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Content-Type"], "image/png")
