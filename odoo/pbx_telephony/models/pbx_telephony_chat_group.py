# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""SIP chat groups (7xx numbers) and conference rooms (info records).

Number plan (reserved, see README): desks 1xx + 141, ring group 600,
analog desks 3xx (Matrix), team queues 4xx (team export), chat groups
700-799, conference 800, browser phones 99xxx / 99xxxx.
"""

import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

GROUP_NUMBER = re.compile(r"^7\d\d$")


class PbxTelephonyChatGroup(models.Model):
    _name = "pbx.telephony.chat_group"
    _description = "SIP Chat Group"
    _order = "number"

    name = fields.Char(required=True)
    number = fields.Char(
        "SIP Number",
        required=True,
        index=True,
        help="700-799. A SIP MESSAGE to this number goes to the Discuss channel "
        "and to every member's desk phone / Linphone.",
    )
    channel_id = fields.Many2one(
        "discuss.channel", "Discuss Channel", readonly=True, ondelete="restrict"
    )
    user_ids = fields.Many2many(
        "res.users",
        "pbx_telephony_chat_group_user_rel",
        "group_id",
        "user_id",
        string="Members",
        domain=[("share", "=", False)],
    )
    team_id = fields.Many2one("crm.team", help="Optional: the team this group mirrors.")
    active = fields.Boolean(default=True)
    notes = fields.Text()
    member_extensions = fields.Char(compute="_compute_member_extensions")

    _sql_constraints = [
        ("number_uniq", "unique(number)", "This chat group number is already used."),
    ]

    @api.depends("user_ids.pbx_extension", "user_ids.voip_username")
    def _compute_member_extensions(self):
        for group in self:
            group.member_extensions = ", ".join(
                sorted(filter(None, (u._pbx_desk_extension() for u in group.user_ids)))
            )

    @api.constrains("number")
    def _check_number(self):
        Users = self.env["res.users"].sudo().with_context(active_test=False)
        for group in self:
            if not GROUP_NUMBER.match(group.number or ""):
                raise ValidationError(_("Chat group numbers must be 700-799."))
            if Users.search_count(
                ["|", ("pbx_extension", "=", group.number), ("voip_username", "=", group.number)]
            ):
                raise ValidationError(_("%s is a user extension.", group.number))
            if self.env["crm.team"].sudo().search_count(
                [("pbx_queue_extension", "=", group.number)]
            ):
                raise ValidationError(_("%s is a team queue number.", group.number))
            if self.env["pbx.telephony.conference"].sudo().search_count(
                [("number", "=", group.number)]
            ):
                raise ValidationError(_("%s is a conference number.", group.number))

    @api.model_create_multi
    def create(self, vals_list):
        groups = super().create(vals_list)
        for group in groups:
            group._sync_channel()
        return groups

    def write(self, vals):
        res = super().write(vals)
        if {"name", "user_ids", "active"} & set(vals):
            self._sync_channel()
        return res

    def _sync_channel(self):
        """One private Discuss group channel per chat group, members in sync."""
        for group in self.sudo():
            channel = group.channel_id
            if not channel:
                channel = self.env["discuss.channel"].sudo().create(
                    {"name": group.name, "channel_type": "group"}
                )
                group.channel_id = channel
            channel.name = group.name
            channel.pbx_chat_group_id = group
            wanted = group.user_ids.partner_id if group.active else self.env["res.partner"]
            current = channel.channel_member_ids.partner_id
            if wanted - current:
                channel._add_members(partners=wanted - current, post_joined_message=False)
            for member in channel.channel_member_ids.filtered(
                lambda m: m.partner_id and m.partner_id not in wanted
            ):
                member.unlink()

    def _is_member_ext(self, ext):
        self.ensure_one()
        return any(u._pbx_desk_extension() == ext for u in self.user_ids)


class PbxTelephonyConference(models.Model):
    _name = "pbx.telephony.conference"
    _description = "Conference Room (FreePBX)"
    _order = "number"

    name = fields.Char(required=True)
    number = fields.Char(required=True)
    notes = fields.Text(help="PINs are managed in FreePBX and never stored here.")
    in_directory = fields.Boolean("Show in Phone Directory", default=True)
    active = fields.Boolean(default=True)

    _sql_constraints = [("number_uniq", "unique(number)", "Number already used.")]
