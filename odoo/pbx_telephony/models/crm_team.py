# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, fields, models

# Routing priority: breaks ties between DIFFERENT owners of one customer.
# Sales wins over Tele.
KIND_DEFAULT_PRIORITY = {
    "sales": 100,
    "customer_care": 50,
    "accounts": 50,
    "tele_sales": 10,
    "tele_feedback": 10,
    "other": 0,
}

# Membership precedence: picks the effective team of ONE user who is a member
# of several teams. Tele wins over Sales (the opposite order, on purpose).
KIND_DEFAULT_PRECEDENCE = {
    "tele_sales": 100,
    "tele_feedback": 100,
    "sales": 50,
    "customer_care": 20,
    "accounts": 20,
    "other": 0,
}


class CrmTeam(models.Model):
    _inherit = "crm.team"

    pbx_team_kind = fields.Selection(
        [
            ("sales", "Sales"),
            ("tele_sales", "Tele Sales"),
            ("tele_feedback", "Tele Feedback"),
            ("customer_care", "Customer Care"),
            ("accounts", "Accounts"),
            ("other", "Other"),
        ],
        string="Telephony Team Type",
        default="other",
    )
    pbx_priority = fields.Integer(
        "Routing Priority",
        default=0,
        help="Tie-breaker for sticky routing. When several employees spoke to a "
        "caller inside the affinity window, the call goes to the one whose team "
        "has the HIGHEST priority; the most recent contact wins within the same "
        "priority. Default: Sales 100, Customer Care/Accounts 50, Tele 10.",
    )
    pbx_membership_precedence = fields.Integer(
        "Membership Precedence",
        default=0,
        help="For a user who belongs to several teams, the team with the HIGHEST "
        "precedence is their telephony team (queue, routing priority). Default: "
        "Tele 100, Sales 50, Customer Care/Accounts 20. Not to be confused with "
        "Routing Priority, which compares different employees.",
    )
    pbx_queue_extension = fields.Char(
        "Queue Extension",
        help="FreePBX queue / ring group number this team overflows to, e.g. 400.",
    )
    pbx_did_ids = fields.One2many("pbx.telephony.did", "team_id", string="DIDs")
    pbx_did_count = fields.Integer(compute="_compute_pbx_did_count")
    pbx_rr_last_user_id = fields.Many2one(
        "res.users",
        "Last API Round-Robin Agent",
        readonly=True,
        copy=False,
        ondelete="set null",
        help="Call API: the agent who got this team's last round-robin call. The "
        "next call goes to the next available member after them.",
    )

    @api.depends("pbx_did_ids")
    def _compute_pbx_did_count(self):
        for team in self:
            team.pbx_did_count = len(team.pbx_did_ids)

    @api.onchange("pbx_team_kind")
    def _onchange_pbx_team_kind(self):
        for team in self:
            if team.pbx_team_kind:
                if not team.pbx_priority:
                    team.pbx_priority = KIND_DEFAULT_PRIORITY.get(team.pbx_team_kind, 0)
                if not team.pbx_membership_precedence:
                    team.pbx_membership_precedence = KIND_DEFAULT_PRECEDENCE.get(
                        team.pbx_team_kind, 0
                    )

    @api.model_create_multi
    def create(self, vals_list):
        # Imports do not run onchanges: derive both orderings from the kind.
        for vals in vals_list:
            kind = vals.get("pbx_team_kind")
            if kind and not vals.get("pbx_priority"):
                vals["pbx_priority"] = KIND_DEFAULT_PRIORITY.get(kind, 0)
            if kind and not vals.get("pbx_membership_precedence"):
                vals["pbx_membership_precedence"] = KIND_DEFAULT_PRECEDENCE.get(kind, 0)
        return super().create(vals_list)

    def action_pbx_view_dids(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "pbx_telephony.pbx_telephony_did_action"
        )
        action["domain"] = [("team_id", "=", self.id)]
        action["context"] = {"default_team_id": self.id, "default_mode": "shared"}
        return action

    # ------------------------------------------------------------------
    # Call API: round robin among the team's members
    # ------------------------------------------------------------------
    def _pbx_rr_members(self):
        """Active internal members, in a fixed order (user id)."""
        self.ensure_one()
        members = self.sudo().crm_team_member_ids.filtered("active").user_id
        return members.filtered(lambda u: u.active and not u.share).sorted("id")

    def _pbx_rr_pick(self, did=None):
        """Next available agent after the last one picked, wrapping around.

        Available = "Takes API calls" on, a click-to-call device and a PBX
        extension, not on a call, and (if a line was asked for) allowed to
        present that DID. The team row is locked (FOR UPDATE) so two
        concurrent API requests cannot pick the same agent: the second one
        waits, then Odoo retries it on the serialization error and it sees
        the moved pointer. Returns an empty recordset when nobody is free.
        """
        self.ensure_one()
        self.env.flush_all()
        self.env.cr.execute("SELECT id FROM crm_team WHERE id = %s FOR UPDATE", (self.id,))
        self.invalidate_recordset(["pbx_rr_last_user_id"])
        team = self.sudo()
        members = team._pbx_rr_members()
        last_id = team.pbx_rr_last_user_id.id or 0
        # start after the last agent; if they left the team, after their id
        start = next((i for i, u in enumerate(members) if u.id > last_id), 0)
        for user in list(members[start:]) + list(members[:start]):
            if not user.pbx_api_available or not user._pbx_c2c_device():
                continue
            if not user._pbx_api_extension() or user._pbx_api_busy():
                continue
            if did and not user._pbx_api_can_use_did(did):
                continue
            team.pbx_rr_last_user_id = user
            return user
        return self.env["res.users"]
