# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Linphone remote provisioning, served by Odoo.

A manager clicks "Linphone setup" on a desk/softphone extension. Odoo makes
a random token, keeps only its SHA-256, and shows a QR code of
``https://<odoo>/pbx_telephony/lp/<token>``. Linphone (desktop: Assistant >
Fetch remote configuration; mobile: Assistant > Scan QR code / Fetch remote
configuration) downloads its account, codecs and the company directory
(LDAP) from that URL.

A link works at most ``max_downloads`` times (3) until it expires (7
days), and stops at once when revoked; issuing a new one revokes the older
links of that extension. Each fetch is logged (extension, IP, user agent,
result) without the token or any password, and an IP may fetch at most 30
times in 10 minutes (counted from the same log).

Key names follow liblinphone (linphone-sdk 5.x, used by Linphone desktop
5.x/6.x, Android and iOS); sources in README "Linphone QR setup".
"""

import hashlib
import secrets
import xml.etree.ElementTree as ET
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

LPCONFIG_NS = "http://www.linphone.org/xsds/lpconfig.xsd"
DEFAULTS = {
    "provision_host": "pbx.example.com",
    "provision_port": "5061",
    "provision_transport": "tls",
    "provision_days": "7",
    "provision_max_downloads": "3",
    "provision_rate_limit": "30",
    "ldap_server": "ldaps://pbx.example.com:636",
    "ldap_base": "dc=example,dc=com",
    "ldap_bind_dn": "cn=directory-reader,ou=system,dc=example,dc=com",
    "ldap_filter": "(&(objectClass=inetOrgPerson)(|(cn=*%s*)(telephoneNumber=%s*)))",
    # 0: the ldaps:// URL already means TLS; liblinphone's use_tls=1 is StartTLS
    # on top (see README "Linphone QR setup", LDAP caveat)
    "ldap_use_tls": "0",
    "ldap_use_sal": "0",
}
RATE_WINDOW_MINUTES = 10


def token_hash(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


class PbxTelephonyProvisionToken(models.Model):
    _name = "pbx.telephony.provision.token"
    _description = "Linphone Setup Link"
    _order = "create_date desc, id desc"
    _rec_name = "extension_id"

    extension_id = fields.Many2one("pbx.telephony.extension", required=True, index=True,
                                   ondelete="cascade", readonly=True)
    token_hash = fields.Char(required=True, index=True, readonly=True, copy=False)
    expires_at = fields.Datetime("Expires", required=True, readonly=True)
    max_downloads = fields.Integer(default=3, readonly=True)
    downloads = fields.Integer(readonly=True, copy=False)
    revoked = fields.Boolean(readonly=True, copy=False, index=True)
    revoked_at = fields.Datetime(readonly=True, copy=False)
    revoke_reason = fields.Char(readonly=True, copy=False)
    last_download_at = fields.Datetime(readonly=True, copy=False)
    last_download_ip = fields.Char(readonly=True, copy=False)
    state = fields.Selection(
        [("active", "Active"), ("used", "Used up"), ("expired", "Expired"), ("revoked", "Revoked")],
        compute="_compute_state")

    _sql_constraints = [("hash_uniq", "unique(token_hash)", "Duplicate token.")]

    @api.depends("revoked", "downloads", "max_downloads", "expires_at")
    def _compute_state(self):
        now = fields.Datetime.now()
        for tok in self:
            if tok.revoked:
                tok.state = "revoked"
            elif tok.expires_at and tok.expires_at < now:
                tok.state = "expired"
            elif tok.downloads >= tok.max_downloads:
                tok.state = "used"
            else:
                tok.state = "active"

    @api.model
    def _pbx_param(self, key):
        value = self.env["ir.config_parameter"].sudo().get_param(f"pbx_telephony.{key}")
        return value if value not in (None, False, "") else DEFAULTS.get(key, "")

    @api.model
    def _pbx_issue(self, extension):
        """New link for ``extension``; older ones are revoked. Returns
        (token record, the plain token: shown once, never stored)."""
        extension.ensure_one()
        older = self.sudo().search([("extension_id", "=", extension.id), ("revoked", "=", False)])
        older._pbx_revoke(_("new link issued"))
        plain = secrets.token_urlsafe(24)
        days = int(self._pbx_param("provision_days") or 7)
        tok = self.sudo().create({
            "extension_id": extension.id,
            "token_hash": token_hash(plain),
            "expires_at": fields.Datetime.now() + timedelta(days=days),
            "max_downloads": int(self._pbx_param("provision_max_downloads") or 3),
        })
        self.env["pbx.telephony.audit"]._pbx_log(
            "provision", _("Linphone setup link issued (valid %(days)s days, %(n)s downloads)",
                           days=days, n=tok.max_downloads), extension=extension)
        return tok, plain

    def _pbx_revoke(self, reason=""):
        live = self.filtered(lambda t: not t.revoked)
        if live:
            live.sudo().write({"revoked": True, "revoked_at": fields.Datetime.now(),
                               "revoke_reason": reason or False})
            # PDFs sent with these links are no longer useful: drop them
            self.env["ir.attachment"].sudo().search(
                [("res_model", "=", self._name), ("res_id", "in", live.ids)]).unlink()
        return True

    def action_revoke(self):
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        for tok in self.filtered(lambda t: not t.revoked):
            tok._pbx_revoke(_("revoked by %s", self.env.user.name))
            self.env["pbx.telephony.audit"]._pbx_log(
                "provision", _("Linphone setup link revoked"), extension=tok.extension_id)
        return True

    @api.model
    def _pbx_url(self, plain):
        base = (self._pbx_param("provision_base_url")
                or self.env["ir.config_parameter"].sudo().get_param("web.base.url") or "").rstrip("/")
        return f"{base}/pbx_telephony/lp/{plain}"

    # ------------------------------------------------------------------
    # the public fetch (controllers/provision.py), always as superuser
    # ------------------------------------------------------------------
    @api.model
    def _pbx_rate_limited(self, ip):
        limit = int(self._pbx_param("provision_rate_limit") or 30)
        since = fields.Datetime.now() - timedelta(minutes=RATE_WINDOW_MINUTES)
        count = self.env["pbx.telephony.provision.log"].sudo().search_count(
            [("ip", "=", ip or ""), ("date", ">=", since)])
        return count >= limit, count

    @api.model
    def _pbx_redeem(self, plain, ip, user_agent):
        """Count one download if the link is valid. Returns the extension or
        an empty recordset. The token row is locked (FOR UPDATE) so two
        parallel fetches cannot both take the last download."""
        Log = self.env["pbx.telephony.provision.log"].sudo()
        ext = self.env["pbx.telephony.extension"]
        if not plain or len(plain) > 100:
            Log._pbx_add(ip, user_agent, "denied", "not_found")
            return ext
        self.env.cr.execute(
            "SELECT id FROM pbx_telephony_provision_token WHERE token_hash = %s FOR UPDATE",
            [token_hash(plain)])
        row = self.env.cr.fetchone()
        tok = self.sudo().browse(row[0]) if row else self.sudo().browse()
        if not tok:
            Log._pbx_add(ip, user_agent, "denied", "not_found")
            return ext
        tok.invalidate_recordset()
        if tok.state != "active" or not tok.extension_id.active or not tok.extension_id.pbx_enabled:
            reason = tok.state if tok.state != "active" else "extension_disabled"
            Log._pbx_add(ip, user_agent, "denied", reason, tok)
            return ext
        tok.write({"downloads": tok.downloads + 1, "last_download_at": fields.Datetime.now(),
                   "last_download_ip": ip or False})
        Log._pbx_add(ip, user_agent, "ok", "ok", tok)
        return tok.extension_id

    @api.model
    def _pbx_linphone_xml(self, extension):
        """The remote-provisioning file for ``extension`` (bytes, UTF-8).
        ElementTree escapes every value."""
        ext = extension.sudo()
        param = self._pbx_param
        host = param("provision_host")
        port = param("provision_port")
        transport = (param("provision_transport") or "tls").lower()
        number = ext.number
        display = ext.assigned_to or ext.name
        ET.register_namespace("", LPCONFIG_NS)
        root = ET.Element(f"{{{LPCONFIG_NS}}}config")

        def section(name, entries):
            sec = ET.SubElement(root, f"{{{LPCONFIG_NS}}}section", {"name": name})
            for key, value in entries:
                entry = ET.SubElement(sec, f"{{{LPCONFIG_NS}}}entry",
                                      {"name": key, "overwrite": "true"})
                entry.text = str(value)

        proxy = f"<sip:{host}:{port};transport={transport}>"
        identity_name = display.replace('"', "'")
        section("sip", [
            ("default_proxy", 0),
            ("sip_port", -1), ("sip_tcp_port", -1), ("sip_tls_port", -1),
            ("verify_server_certs", 1), ("verify_server_cn", 1),
            # desk extensions on FreePBX have media_encryption=no
            ("media_encryption", "none"), ("media_encryption_mandatory", 0),
        ])
        section("nat_policy_0", [("ref", "pbx_nat"), ("stun_server", ""), ("protocols", "ice")])
        section("proxy_0", [
            ("reg_proxy", proxy),
            ("reg_route", proxy),
            ("reg_identity", f'"{identity_name}" <sip:{number}@{host}>'),
            ("reg_expires", 3600),
            ("reg_sendregister", 1),
            ("publish", 0),
            ("nat_policy_ref", "pbx_nat"),
            ("avpf", 0),
            ("dial_escape_plus", 0),
            ("quality_reporting_enabled", 0),
            ("push_notification_allowed", 0),
        ])
        section("auth_info_0", [
            ("username", number), ("userid", number), ("passwd", ext.secret or ""),
            ("domain", host), ("algorithm", "MD5"),
        ])
        for i, (mime, rate, channels) in enumerate(
                [("opus", 48000, 2), ("PCMA", 8000, 1), ("PCMU", 8000, 1)]):
            section(f"audio_codec_{i}", [("mime", mime), ("rate", rate),
                                         ("channels", channels), ("enabled", 1)])
        section("video", [("capture", 0), ("display", 0), ("automatically_initiate", 0),
                          ("automatically_accept", 0)])
        ldap_password = param("ldap_reader_password")
        if ldap_password:
            section("ldap_0", [
                ("enable", 1),
                ("server", param("ldap_server")),
                ("use_tls", param("ldap_use_tls")),
                ("use_sal", param("ldap_use_sal")),
                ("verify_server_certificates", 1),
                ("auth_method", 1),
                ("bind_dn", param("ldap_bind_dn")),
                ("password", ldap_password),
                ("base_object", param("ldap_base")),
                ("filter", param("ldap_filter")),
                ("name_attribute", "displayName"),
                ("sip_attribute", "telephoneNumber"),
                ("sip_domain", host),
                ("max_results", 50),
                ("min_chars", 2),
                ("delay", 500),
                ("timeout", 5),
            ])
        # apply once; do not fetch the (by then used-up) link at every start
        section("misc", [("transient_provisioning", 1), ("add_missing_audio_codecs", 0)])
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)


class PbxTelephonyProvisionLog(models.Model):
    """Every fetch of a Linphone setup link. No token, no password."""

    _name = "pbx.telephony.provision.log"
    _description = "Linphone Setup Fetch"
    _order = "date desc, id desc"

    date = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True, index=True)
    token_id = fields.Many2one("pbx.telephony.provision.token", readonly=True, ondelete="set null")
    extension_id = fields.Many2one("pbx.telephony.extension", readonly=True, ondelete="set null")
    ip = fields.Char("IP Address", readonly=True, index=True)
    user_agent = fields.Char(readonly=True)
    result = fields.Selection([("ok", "Served"), ("denied", "Denied"), ("rate_limited", "Rate limited")],
                              readonly=True, required=True)
    reason = fields.Selection(
        [("ok", "OK"), ("not_found", "Unknown link"), ("expired", "Expired"),
         ("used", "Download limit reached"), ("revoked", "Revoked"),
         ("extension_disabled", "Extension disabled"), ("rate_limited", "Too many requests")],
        readonly=True)

    @api.model
    def _pbx_add(self, ip, user_agent, result, reason, token=None):
        return self.sudo().create({
            "ip": (ip or "")[:64],
            "user_agent": (user_agent or "")[:200],
            "result": result,
            "reason": reason,
            "token_id": token.id if token else False,
            "extension_id": token.extension_id.id if token else False,
        })

    @api.autovacuum
    def _gc_old_logs(self):
        self.sudo().search([("date", "<", fields.Datetime.now() - timedelta(days=180))]).unlink()


class PbxTelephonyProvisionWizard(models.TransientModel):
    """The Linphone setup dialog: QR, link, expiry, PDF, e-mail.

    The plain token lives only in this transient row while the dialog is
    open (the PDF and the e-mail are rendered from it); Close wipes it and
    the cleanup cron wipes rows older than 30 minutes.
    """

    _name = "pbx.telephony.provision.wizard"
    _description = "Linphone Setup"

    extension_id = fields.Many2one("pbx.telephony.extension", required=True, readonly=True)
    token_id = fields.Many2one("pbx.telephony.provision.token", "Link", readonly=True)
    token = fields.Char("Link secret", readonly=True)
    url = fields.Char("Setup link", compute="_compute_url")
    qr_image = fields.Binary("QR code", compute="_compute_url")
    expires_at = fields.Datetime(related="token_id.expires_at")
    max_downloads = fields.Integer(related="token_id.max_downloads")
    email_to = fields.Char("Send to", compute="_compute_email_to", readonly=False, store=True)
    person = fields.Char(related="extension_id.assigned_to")
    sent = fields.Boolean(readonly=True)

    @api.depends("token")
    def _compute_url(self):
        Token = self.env["pbx.telephony.provision.token"]
        for wiz in self:
            if not wiz.token:
                wiz.url = False
                wiz.qr_image = False
                continue
            wiz.url = Token._pbx_url(wiz.token)
            wiz.qr_image = wiz._pbx_qr_png(wiz.url, 300)

    def _pbx_qr_png(self, value, size):
        """PNG of a QR code for ``value`` (base64). Drawn with the ``qrcode``
        library (an Odoo requirement, used by two-factor login): reportlab's
        renderer needs the T1 fonts, which production does not have
        ("setFont('Times-Roman',10) missing the T1 files")."""
        import base64
        import io

        # the link is a secret and must not appear in a URL (access logs), so
        # the image is generated here, never through /report/barcode
        try:
            import qrcode

            qr = qrcode.QRCode(border=2, box_size=max(4, size // 40),
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(value)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue())
        except ImportError:
            pass
        # without ``qrcode``: reportlab's QR as SVG (no fonts needed, unlike PNG)
        from reportlab.graphics import renderSVG
        from reportlab.graphics.barcode import qr as rl_qr
        from reportlab.graphics.shapes import Drawing

        widget = rl_qr.QrCodeWidget(value)
        x1, y1, x2, y2 = widget.getBounds()
        drawing = Drawing(size, size, transform=[size / (x2 - x1), 0, 0, size / (y2 - y1), 0, 0])
        drawing.add(widget)
        return base64.b64encode(renderSVG.drawToString(drawing).encode())

    @api.depends("extension_id")
    def _compute_email_to(self):
        for wiz in self:
            ext = wiz.extension_id
            wiz.email_to = (ext.user_id.email if ext.user_id else ext.person_email) or False

    @api.model
    def _pbx_open(self, extension):
        tok, plain = self.env["pbx.telephony.provision.token"]._pbx_issue(extension)
        wiz = self.create({"extension_id": extension.id, "token_id": tok.id, "token": plain})
        return {
            "type": "ir.actions.act_window",
            "name": _("Linphone setup for %s", extension.display_name),
            "res_model": self._name,
            "res_id": wiz.id,
            "view_mode": "form",
            "target": "new",
        }

    def _pbx_check(self):
        self.ensure_one()
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        if not self.token:
            raise UserError(_("This dialog was closed; issue a new link with Linphone setup."))

    def action_download_pdf(self):
        self._pbx_check()
        return self.env.ref("pbx_telephony.action_report_linphone_setup").report_action(self)

    def action_send(self):
        self._pbx_check()
        if not self.email_to:
            raise UserError(_("No e-mail address: enter one in 'Send to'."))
        pdf, _fmt = self.env["ir.actions.report"].sudo()._render_qweb_pdf(
            "pbx_telephony.action_report_linphone_setup", res_ids=self.ids)
        att = self.env["ir.attachment"].sudo().create({
            "name": f"Linphone setup {self.extension_id.number}.pdf",
            "raw": pdf,
            "mimetype": "application/pdf",
            # deleted when the link is revoked or expires (cleanup cron)
            "res_model": "pbx.telephony.provision.token",
            "res_id": self.token_id.id,
        })
        template = self.env.ref("pbx_telephony.mail_template_linphone_setup")
        template.sudo().send_mail(
            self.extension_id.id,
            email_values={"email_to": self.email_to, "recipient_ids": [],
                          "attachment_ids": [(4, att.id)]},
        )
        self.sent = True
        self.env["pbx.telephony.audit"]._pbx_log(
            "provision", _("Linphone setup sent by e-mail to %s", self.email_to),
            extension=self.extension_id)
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new",
                "name": _("Linphone setup for %s", self.extension_id.display_name)}

    def action_close(self):
        self.write({"token": False})
        return {"type": "ir.actions.act_window_close"}

    @api.model
    def _cron_pbx_provision_cleanup(self):
        """Wipe tokens left in open dialogs; drop PDFs of dead links."""
        old = self.sudo().search([("token", "!=", False),
                                  ("create_date", "<", fields.Datetime.now() - timedelta(minutes=30))])
        old.write({"token": False})
        Token = self.env["pbx.telephony.provision.token"].sudo()
        dead = Token.search(["|", ("revoked", "=", True),
                             ("expires_at", "<", fields.Datetime.now())])
        self.env["ir.attachment"].sudo().search(
            [("res_model", "=", Token._name), ("res_id", "in", dead.ids)]).unlink()
