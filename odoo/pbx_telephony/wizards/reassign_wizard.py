# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class PbxTelephonyReassignWizard(models.TransientModel):
    """Employee leaves / changes role: move or release their portfolio."""

    _name = "pbx.telephony.reassign.wizard"
    _description = "Reassign Telephony Portfolio"

    from_user_id = fields.Many2one("res.users", "Employee", required=True)
    action = fields.Selection(
        [
            ("transfer", "Transfer to a colleague"),
            ("release", "Release (back to DID / team routing)"),
        ],
        required=True,
        default="transfer",
    )
    to_user_id = fields.Many2one(
        "res.users", "Colleague", domain=[("share", "=", False)]
    )
    release_team_id = fields.Many2one(
        "crm.team",
        "Team for Released DIDs",
        help="Dedicated DIDs become SHARED DIDs of this team on release.",
    )
    include_customers = fields.Boolean("Customer relationships", default=True)
    include_dids = fields.Boolean("Dedicated DIDs", default=True)
    include_pool = fields.Boolean("Caller-ID pool", default=True)
    reason = fields.Char(required=True, default=lambda self: _("Employee left"))
    affinity_count = fields.Integer(compute="_compute_counts")
    did_count = fields.Integer(compute="_compute_counts")

    @api.depends("from_user_id")
    def _compute_counts(self):
        Aff = self.env["pbx.telephony.affinity"].sudo()
        Did = self.env["pbx.telephony.did"].sudo()
        for wiz in self:
            wiz.affinity_count = Aff.search_count(
                [("user_id", "=", wiz.from_user_id.id)]
            )
            wiz.did_count = Did.search_count(
                [("user_id", "=", wiz.from_user_id.id), ("mode", "=", "dedicated")]
            )

    @api.onchange("from_user_id")
    def _onchange_from_user_id(self):
        if self.from_user_id and not self.release_team_id:
            self.release_team_id = self.from_user_id.pbx_team_id

    def action_confirm(self):
        self.ensure_one()
        src = self.from_user_id
        if self.action == "transfer":
            if not self.to_user_id:
                raise UserError(_("Choose the colleague to transfer to."))
            if self.to_user_id == src:
                raise UserError(_("Choose a different colleague."))
        if self.include_customers:
            self._move_affinities()
        if self.include_dids:
            self._move_dids()
        if self.include_pool:
            self._move_pool()
        return {"type": "ir.actions.act_window_close"}

    def _move_affinities(self):
        Aff = self.env["pbx.telephony.affinity"].sudo().with_context(active_test=False)
        src_affs = Aff.search([("user_id", "=", self.from_user_id.id)])
        if self.action == "release":
            src_affs.write({"active": False})
            return
        dst = self.to_user_id
        dst_team = dst.pbx_team_id
        existing = {
            a.phone: a for a in Aff.search([("user_id", "=", dst.id), ("phone", "in", src_affs.mapped("phone"))])
        }
        for aff in src_affs:
            mine = existing.get(aff.phone)
            if mine:
                # Colleague already knows this customer: keep the newest contact.
                vals = {
                    "active": True,
                    "contact_count": mine.contact_count + aff.contact_count,
                    "team_id": dst_team.id or False,
                }
                if aff.last_contact > mine.last_contact:
                    vals.update(
                        last_contact=aff.last_contact,
                        last_direction=aff.last_direction,
                        last_call_id=aff.last_call_id.id,
                    )
                mine.write(vals)
                aff.unlink()
            else:
                aff.write({"user_id": dst.id, "team_id": dst_team.id or False})

    def _move_dids(self):
        Did = self.env["pbx.telephony.did"].sudo()
        dids = Did.search(
            [("user_id", "=", self.from_user_id.id), ("mode", "=", "dedicated")]
        )
        Log = self.env["pbx.telephony.did.log"].sudo()
        for did in dids:
            if self.action == "transfer":
                did.user_id = self.to_user_id
            else:
                team = self.release_team_id or did.team_id
                if not team:
                    raise UserError(
                        _("Choose a team for released DID %s.", did.display_name)
                    )
                did.write({"mode": "shared", "user_id": False, "team_id": team.id})
            Log.create(
                {"event": "reassign", "did_id": did.id, "reason": self.reason}
            )
            did.message_post(body=_("Portfolio %(action)s: %(reason)s", action=self.action, reason=self.reason))

    def _move_pool(self):
        src = self.from_user_id.sudo()
        pool = src.pbx_did_pool_ids
        src.with_context(pbx_reason=self.reason).write(
            {
                "pbx_default_did_id": False,
                "pbx_outbound_did_id": False,
                "pbx_forward_to_mobile": False,
                "pbx_did_pool_ids": [(5,)],
            }
        )
        if self.action == "transfer" and pool:
            self.to_user_id.sudo().write(
                {"pbx_did_pool_ids": [(4, did.id) for did in pool]}
            )
