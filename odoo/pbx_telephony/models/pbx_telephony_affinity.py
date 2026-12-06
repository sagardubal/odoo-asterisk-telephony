# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, fields, models

from ..tools.phone import normalize_phone


class PbxTelephonyAffinity(models.Model):
    """Who last spoke to a customer number: the sticky-routing memory.

    One row per (phone, employee). Updated by answered calls longer than the
    configured minimum talk time, inbound or outbound. The router picks, among
    rows inside the affinity window, the employee whose team has the highest
    routing priority, then the most recent contact.
    """

    _name = "pbx.telephony.affinity"
    _description = "Customer-Employee Call Affinity"
    _order = "last_contact desc"
    _rec_name = "phone"

    phone = fields.Char(required=True, index=True, help="Customer number, E.164.")
    partner_id = fields.Many2one("res.partner", "Customer", index="btree_not_null")
    user_id = fields.Many2one(
        "res.users", "Employee", required=True, index=True, ondelete="cascade"
    )
    team_id = fields.Many2one(
        "crm.team",
        "Team",
        index=True,
        help="Employee's sales team when last updated; its routing priority "
        "breaks ties between employees.",
    )
    team_priority = fields.Integer(related="team_id.pbx_priority")
    last_contact = fields.Datetime(required=True, index=True)
    last_direction = fields.Selection(
        [("inbound", "Inbound"), ("outbound", "Outbound"), ("manual", "Set by manager")],
        required=True
    )
    last_call_id = fields.Many2one("voip.call", "Last Call", ondelete="set null")
    last_duration = fields.Integer("Last Talk Time (s)")
    contact_count = fields.Integer("Qualifying Calls", default=1)
    active = fields.Boolean(
        default=True, help="Archived = released (portfolio reassigned/released)."
    )

    _sql_constraints = [
        (
            "phone_user_uniq",
            "unique(phone, user_id)",
            "One affinity per customer number and employee.",
        ),
    ]

    def init(self):
        # Covering index for the router's hot query.
        self.env.cr.execute(
            """
            CREATE INDEX IF NOT EXISTS pbx_telephony_affinity_route_idx
                ON pbx_telephony_affinity (phone, last_contact DESC)
             WHERE active
            """
        )

    @api.model
    def _pbx_user_team(self, user):
        return user.sudo().pbx_team_id

    @api.model
    def _pbx_touch(
        self, phone, user, when, direction, partner=None, call=None, duration=0
    ):
        """Record a qualifying conversation. Idempotent per (phone, user).

        Returns the affinity record (sudo). Never moves last_contact backwards,
        so late/replayed events cannot steal ownership.
        """
        norm = normalize_phone(phone, self.env)
        if not norm or not user:
            return self.browse()
        Affinity = self.sudo().with_context(active_test=False)
        team = self._pbx_user_team(user)
        rec = Affinity.search([("phone", "=", norm), ("user_id", "=", user.id)], limit=1)
        vals = {
            "team_id": team.id or False,
            "active": True,
        }
        if partner:
            vals["partner_id"] = partner.id
        if not rec:
            vals.update(
                {
                    "phone": norm,
                    "user_id": user.id,
                    "last_contact": when,
                    "last_direction": direction,
                    "last_call_id": call.id if call else False,
                    "last_duration": duration or 0,
                    "contact_count": 1,
                }
            )
            return Affinity.create(vals)
        vals["contact_count"] = rec.contact_count + 1
        if not rec.last_contact or when >= rec.last_contact:
            vals.update(
                {
                    "last_contact": when,
                    "last_direction": direction,
                    "last_call_id": call.id if call else rec.last_call_id.id,
                    "last_duration": duration or 0,
                }
            )
        rec.write(vals)
        return rec

    @api.model
    def resolve_owner(self, phone, did=None):
        """Routing decision for ``phone`` calling ``did`` (see router)."""
        return self.env["pbx.telephony.router"].resolve(phone, did)
