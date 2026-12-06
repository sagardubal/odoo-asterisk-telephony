# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""SIP trunks.

A record of each carrier line the PBX uses (Plivo, a SIP carrier, ...): the provider's
SIP server, how the PBX logs in, codecs and number format, and the DIDs that
come in on it. It is the reference for configuring FreePBX; nothing here is
pushed to the PBX automatically.

The password is readable only by Settings administrators (like the Plivo API
token in Settings) and is never tracked in the chatter.
"""

from odoo import api, fields, models


class PbxTelephonyTrunk(models.Model):
    _name = "pbx.telephony.trunk"
    _description = "SIP Trunk"
    _inherit = ["mail.thread"]
    _order = "sequence, name"

    name = fields.Char(required=True, tracking=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    provider = fields.Selection(
        [("carrier", "Generic SIP carrier"), ("plivo", "Plivo"),
         ("airtel", "Airtel"), ("other", "Other")],
        required=True, default="other", tracking=True)
    state = fields.Selection(
        [("draft", "Details received"), ("testing", "Testing"), ("live", "Live"),
         ("off", "Switched off")],
        default="draft", required=True, tracking=True)
    pbx_trunk_name = fields.Char(
        "FreePBX trunk name", tracking=True,
        help="The trunk's name in FreePBX (e.g. 'Carrier'); outbound caller IDs and "
             "call reports use it to know which line a call took.")

    # provider side
    sbc_host = fields.Char("SIP server (SBC)", tracking=True,
                           help="The provider's SIP server: IP address or host name.")
    sbc_port = fields.Integer("SIP port", default=5060, tracking=True)
    transport = fields.Selection([("udp", "UDP"), ("tcp", "TCP"), ("tls", "TLS")],
                                 default="udp", required=True, tracking=True)
    media_ips = fields.Char("Media (RTP) IPs", tracking=True,
                            help="Provider's media addresses, if different from the SIP server.")
    outbound_proxy = fields.Char(tracking=True)
    auth_type = fields.Selection(
        [("ip", "IP-based (provider trusts our static IP)"),
         ("register", "Username / password (registration)")],
        default="ip", required=True, tracking=True)
    username = fields.Char("SIP username", tracking=True)
    auth_username = fields.Char("Auth username", tracking=True,
                                help="Only if different from the SIP username.")
    password = fields.Char("SIP password", groups="base.group_system", copy=False,
                           help="Visible only to Settings administrators; never tracked.")
    realm = fields.Char("Realm / domain", tracking=True)
    from_domain = fields.Char("From domain", tracking=True)

    # our side
    our_public_ip = fields.Char("Our public IP", default=False, tracking=True,
                                help="The static IP the provider whitelists (the PBX's internet address).")
    connection = fields.Text("How it connects",
                             help="e.g. 'over the ISP internet, static IP' or 'own carrier link into the router'.")

    # calls
    codecs = fields.Char(default="alaw,ulaw", tracking=True)
    dtmf_mode = fields.Selection(
        [("rfc4733", "RFC 2833 / 4733"), ("inband", "In-band"), ("info", "SIP INFO")],
        string="DTMF", default="rfc4733", required=True, tracking=True)
    number_format = fields.Selection(
        [("plus", "+<country code><number>"), ("e164", "<country code><number>"),
         ("zero", "0<number>"), ("ten", "<number>")],
        string="Number format", default="e164", tracking=True,
        help="How the provider expects the called number and caller ID.")
    channels = fields.Integer("Concurrent calls", tracking=True)
    pilot_number = fields.Char("Pilot number", tracking=True)
    did_ids = fields.One2many("pbx.telephony.did", "trunk_id", string="DIDs on this trunk")
    did_count = fields.Integer(compute="_compute_did_count")
    notes = fields.Html()

    _sql_constraints = [
        ("pbx_trunk_name_uniq", "unique(pbx_trunk_name)", "Another trunk already has this FreePBX name."),
    ]

    @api.depends("did_ids")
    def _compute_did_count(self):
        for trunk in self:
            trunk.did_count = len(trunk.did_ids)
