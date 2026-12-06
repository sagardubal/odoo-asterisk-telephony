# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import re

from odoo import _, fields, models
from odoo.exceptions import UserError


def tts_text(text):
    """The same clean-up the connector applies before text to speech."""
    text = re.sub(r"[^A-Za-z0-9 .,'?&-]", " ", str(text or ""))
    return re.sub(r"\s+", " ", text).strip()[:200]


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    pbx_telephony_window_days = fields.Integer(
        "Affinity Window (days)",
        config_parameter="pbx_telephony.window_days",
        default=180,
    )
    pbx_telephony_min_talk_seconds = fields.Integer(
        "Minimum Talk Time (s)",
        config_parameter="pbx_telephony.min_talk_seconds",
        default=20,
    )
    pbx_telephony_affinity_answered_only = fields.Boolean(
        "Only answered calls set the owner",
        config_parameter="pbx_telephony.affinity_answered_only",
    )
    pbx_telephony_ring_seconds = fields.Integer(
        "Owner Ring Time (s)",
        config_parameter="pbx_telephony.ring_seconds",
        default=20,
    )
    pbx_telephony_primary_ring_seconds = fields.Integer(
        "Primary Device Ring Time (s)",
        config_parameter="pbx_telephony.primary_ring_seconds",
        default=10,
    )
    pbx_telephony_default_queue = fields.Char(
        "Default Queue Extension",
        config_parameter="pbx_telephony.default_queue",
    )
    pbx_telephony_allowed_ips = fields.Char(
        "PBX IP Allow-list",
        config_parameter="pbx_telephony.allowed_ips",
        help="Exact IPs or CIDR ranges, comma separated. Empty = any IP (token still required).",
    )

    pbx_telephony_analysis_url = fields.Char(
        "Analysis Endpoint URL",
        config_parameter="pbx_telephony.analysis_url",
        groups="base.group_system",
    )
    pbx_telephony_analysis_api_key = fields.Char(
        "Analysis API key",
        config_parameter="pbx_telephony.analysis_api_key",
        groups="base.group_system",
    )

    # After-hours message on general numbers
    pbx_telephony_after_hours_enabled = fields.Boolean(
        "After-hours message on general numbers",
        config_parameter="pbx_telephony.after_hours_enabled",
        help="Outside business hours, a call to a shared number from an unknown caller hears this "
             "message and can leave a voicemail. Known callers still ring their owner.",
    )
    pbx_telephony_after_hours_text = fields.Char(
        "After-hours message",
        config_parameter="pbx_telephony.after_hours_text",
        default="Thank you for calling. Our office is closed now. "
                "Please leave your name and number after the tone, and we will call you back.",
    )
    pbx_telephony_after_hours_sound = fields.Char(
        "Voice file on the PBX",
        config_parameter="pbx_telephony.after_hours_sound",
        readonly=True,
    )

    pbx_telephony_plivo_auth_id = fields.Char(
        "Plivo Auth ID",
        config_parameter="pbx_telephony.plivo_auth_id",
        groups="base.group_system",
    )
    pbx_telephony_plivo_auth_token = fields.Char(
        "Plivo Auth Token",
        config_parameter="pbx_telephony.plivo_auth_token",
        groups="base.group_system",
    )

    pbx_telephony_callback_hours = fields.Integer(
        "Call-back Window (h)",
        config_parameter="pbx_telephony.callback_hours",
        default=24,
    )
    pbx_telephony_business_calendar_id = fields.Many2one(
        "resource.calendar",
        "Business Hours",
        config_parameter="pbx_telephony.business_calendar_id",
        help="Calls outside these hours (or on its public holidays) are flagged "
        "after-hours. Empty = the company's working hours.",
    )
    pbx_telephony_connector_url = fields.Char(
        "PBX Connector URL",
        config_parameter="pbx_telephony.connector_url",
        groups="base.group_system",
        help="Recording server of the FreePBX connector, e.g. http://192.0.2.10:8765",
    )
    pbx_telephony_recording_secret = fields.Char(
        "Recording Signing Secret",
        config_parameter="pbx_telephony.recording_secret",
        groups="base.group_system",
        help="Signs recording URLs only. = [recordings] secret of the connector.",
    )
    pbx_telephony_connector_token = fields.Char(
        "Connector Token",
        config_parameter="pbx_telephony.connector_token",
        groups="base.group_system",
        help="Header for click-to-call, text to speech and PBX administration. "
        "= [recordings] admin_token of the connector. Must differ from the signing secret.",
    )

    pbx_telephony_sip_message_expiry_hours = fields.Integer(
        "SIP Message Expiry (h)",
        config_parameter="pbx_telephony.sip_message_expiry_hours",
        default=72,
    )

    pbx_telephony_dial_pjsip = fields.Char(
        "Dial template: extensions",
        config_parameter="pbx_telephony.dial_pjsip",
        default="Local/{ext}@ring-device/n",
        groups="base.group_system",
    )
    pbx_telephony_dial_analog = fields.Char(
        "Dial template: analog gateway",
        config_parameter="pbx_telephony.dial_analog",
        default="Local/{ext}@from-internal/n",
        groups="base.group_system",
    )
    pbx_telephony_c2c_dial_prefix = fields.Char(
        "Click-to-call dial prefix",
        config_parameter="pbx_telephony.c2c_dial_prefix",
        default="0",
        groups="base.group_system",
        help="Prefix + 10-digit number sent to FreePBX (outbound route prefix, e.g. 0 + number).",
    )

    # --- Linphone setup (QR) served by Odoo ---
    pbx_telephony_provision_host = fields.Char(
        "SIP server name", config_parameter="pbx_telephony.provision_host",
        default="pbx.example.com", groups="pbx_telephony.group_manager")
    pbx_telephony_provision_port = fields.Char(
        "SIP port", config_parameter="pbx_telephony.provision_port", default="5061",
        groups="pbx_telephony.group_manager")
    pbx_telephony_provision_transport = fields.Selection(
        [("tls", "TLS"), ("tcp", "TCP"), ("udp", "UDP")], "SIP transport",
        config_parameter="pbx_telephony.provision_transport", default="tls",
        groups="pbx_telephony.group_manager")
    pbx_telephony_provision_base_url = fields.Char(
        "Setup link address", config_parameter="pbx_telephony.provision_base_url",
        groups="pbx_telephony.group_manager",
        help="Public https address of Odoo that phones can reach, e.g. "
        "https://odoo.example.com. Empty = web.base.url.")
    pbx_telephony_provision_days = fields.Integer(
        "Link valid (days)", config_parameter="pbx_telephony.provision_days", default=7,
        groups="pbx_telephony.group_manager")
    pbx_telephony_provision_max_downloads = fields.Integer(
        "Downloads per link", config_parameter="pbx_telephony.provision_max_downloads",
        default=3, groups="pbx_telephony.group_manager")
    pbx_telephony_provision_rate_limit = fields.Integer(
        "Fetches per IP in 10 min", config_parameter="pbx_telephony.provision_rate_limit",
        default=30, groups="pbx_telephony.group_manager")
    pbx_telephony_ldap_server = fields.Char(
        "Directory server", config_parameter="pbx_telephony.ldap_server",
        default="ldaps://pbx.example.com:636", groups="pbx_telephony.group_manager")
    pbx_telephony_ldap_reader_password = fields.Char(
        "Directory reader password", config_parameter="pbx_telephony.ldap_reader_password",
        groups="pbx_telephony.group_manager",
        help="cn=directory-reader password (FreePBX /root/pbx-ldap-reader.txt). Empty = "
        "Linphone gets no company phone book. Use 'Fetch from PBX'.")

    # --- health alerts ---
    pbx_telephony_alerts_off = fields.Boolean(
        "Pause health alerts", config_parameter="pbx_telephony.alerts_off",
        groups="pbx_telephony.group_manager")
    pbx_telephony_alert_trunk_minutes = fields.Integer(
        "Trunk / GSM down for (min)", config_parameter="pbx_telephony.alert_trunk_minutes",
        default=5, groups="pbx_telephony.group_manager")
    pbx_telephony_alert_connector_minutes = fields.Integer(
        "Connector unreachable for (min)",
        config_parameter="pbx_telephony.alert_connector_minutes", default=10,
        groups="pbx_telephony.group_manager")
    pbx_telephony_alert_disk_pct = fields.Integer(
        "Disk free below (%)", config_parameter="pbx_telephony.alert_disk_pct", default=15,
        groups="pbx_telephony.group_manager")
    pbx_telephony_alert_disk_gb = fields.Integer(
        "Disk free below (GB)", config_parameter="pbx_telephony.alert_disk_gb", default=5,
        groups="pbx_telephony.group_manager")
    pbx_telephony_alert_failed_logins = fields.Integer(
        "Failed logins in 15 min above", config_parameter="pbx_telephony.alert_failed_logins",
        default=20, groups="pbx_telephony.group_manager")

    def action_pbx_fetch_ldap_password(self):
        """Ask the connector for the directory reader password and store it."""
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        password = self.env["pbx.telephony.pbx.api"]._pbx_ldap_reader_password()
        self.env["ir.config_parameter"].sudo().set_param(
            "pbx_telephony.ldap_reader_password", password)
        self.env["pbx.telephony.audit"]._pbx_log(
            "update", _("Directory reader password fetched from FreePBX"))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Telephony"), "type": "success",
                       "message": _("Directory reader password stored. Linphone setups now "
                                    "include the company phone book."),
                       "next": {"type": "ir.actions.client", "tag": "reload"}},
        }

    def action_pbx_regenerate_token(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "pbx_telephony.route_token", False
        )
        self.env["pbx.telephony.router"]._ensure_route_token()

    def action_pbx_render_after_hours(self):
        """Ask the PBX connector to voice the after-hours message with the engine configured on the
        PBX connector, and keep the sound name."""
        import requests

        self.ensure_one()
        self.set_values()  # use the text on screen
        icp = self.env["ir.config_parameter"].sudo()
        text = tts_text(icp.get_param("pbx_telephony.after_hours_text"))
        base = (icp.get_param("pbx_telephony.connector_url") or "").rstrip("/")
        secret = icp.get_param("pbx_telephony.connector_token") or ""
        if not text or not base or not secret:
            raise UserError(_("Type the message, and set up the PBX connector (URL and connector token)."))
        try:
            resp = requests.post(f"{base}/tts", json={"text": text}, timeout=30,
                                 headers={"X-PBX-Connector-Token": secret})
            sound = (resp.json() if resp.content else {}).get("sound") or ""
        except (requests.RequestException, ValueError):
            sound = ""
        if not sound:
            raise UserError(_("The PBX could not make the voice file (connector 1.10.0 or later needed)."))
        icp.set_param("pbx_telephony.after_hours_sound", sound)
        return {"type": "ir.actions.client", "tag": "display_notification", "params": {
            "type": "success", "title": _("After-hours message"),
            "message": _("Voice file ready on the PBX: %s", sound),
            "next": {"type": "ir.actions.client", "tag": "reload"}}}
