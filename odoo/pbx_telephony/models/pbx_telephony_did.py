# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import logging

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools.phone import normalize_phone

_logger = logging.getLogger(__name__)

PLIVO_API = "https://api.plivo.com/v1/Account/{auth_id}/Number/"
PLIVO_PAGE = 20  # Plivo's maximum page size for this endpoint
PLIVO_REMOVED_REASON = "Removed from Plivo account"
PLIVO_BACK_REASON = "Back on Plivo account"


class PbxTelephonyDid(models.Model):
    """An inbound/outbound number (Plivo SIP DID or GSM SIM on the gateway)."""

    _name = "pbx.telephony.did"
    _description = "Telephony DID"
    _inherit = ["mail.thread"]
    _order = "mode, name, number"
    _rec_names_search = ["name", "number"]

    number = fields.Char(
        required=True,
        index=True,
        tracking=True,
        help="Stored in E.164 (+<country code>...). National formats are read with the default country code.",
    )
    name = fields.Char("Label", tracking=True, help="e.g. 'customer care'")
    line_type = fields.Selection(
        [("plivo", "Plivo SIP"), ("carrier", "SIP carrier"), ("gsm", "GSM SIM (gateway)"), ("other", "Other")],
        default="plivo",
        required=True,
        tracking=True,
    )
    # the carrier line this number arrives on (SIP Trunks)
    trunk_id = fields.Many2one("pbx.telephony.trunk", "SIP trunk", index="btree_not_null",
                               tracking=True, ondelete="restrict")
    gateway_port = fields.Char(help="GSM gateway port / SIM slot, e.g. 'Dinstar port 2'.")
    mode = fields.Selection(
        [("dedicated", "Dedicated (one employee)"), ("shared", "Shared (team queue)")],
        default="shared",
        required=True,
        tracking=True,
        help="Unknown callers: a dedicated DID rings its owner, a shared DID rings "
        "the team queue. Known callers always follow sticky routing first.",
    )
    user_id = fields.Many2one(
        "res.users", "Owner", tracking=True, index=True, domain=[("share", "=", False)]
    )
    team_id = fields.Many2one("crm.team", "Team", tracking=True, index=True)
    state = fields.Selection(
        [("active", "Active"), ("flagged", "Flagged"), ("retired", "Retired")],
        default="active",
        required=True,
        tracking=True,
        help="Flagged/retired numbers are never offered as outbound caller ID but "
        "still RECEIVE inbound calls (customers may call back on them).",
    )
    usage = fields.Selection(
        [
            ("service", "Service / transactional"),
            ("promotional", "Promotional (140-series)"),
        ],
        default="service",
        required=True,
        tracking=True,
        help="TRAI: promotional calls must use a 140-series number and only reach "
        "customers who have consented. This field records intent; it does not "
        "manage consent.",
    )
    pool_user_ids = fields.Many2many(
        "res.users",
        "pbx_telephony_did_pool_rel",
        "did_id",
        "user_id",
        string="Outbound Pool",
        domain=[("share", "=", False)],
        help="Employees allowed to present this number as caller ID.",
    )
    outbound_allowed = fields.Boolean(compute="_compute_outbound_allowed")
    notes = fields.Text()
    # off = left out of the printed Phone Directory (e.g. the GSM SIM)
    in_directory = fields.Boolean("Show in Phone Directory", default=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company", default=lambda self: self.env.company, index=True
    )
    log_ids = fields.One2many("pbx.telephony.did.log", "did_id", string="History")

    _sql_constraints = [
        ("number_uniq", "unique(number)", "This number already exists."),
    ]

    @api.depends("state", "active")
    def _compute_outbound_allowed(self):
        for did in self:
            did.outbound_allowed = did.active and did.state == "active"

    @api.depends("name", "number")
    def _compute_display_name(self):
        for did in self:
            did.display_name = (
                f"{did.name} ({did.number})" if did.name else (did.number or "")
            )

    # -- normalisation --------------------------------------------------
    @api.model
    def _pbx_normalize_vals(self, vals):
        if vals.get("number"):
            norm = normalize_phone(vals["number"], self.env)
            if not norm:
                raise ValidationError(
                    _("'%(number)s' is not a valid external number.", number=vals["number"])
                )
            vals["number"] = norm
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._pbx_normalize_vals(dict(v)) for v in vals_list])

    def write(self, vals):
        return super().write(self._pbx_normalize_vals(dict(vals)))

    @api.constrains("mode", "user_id", "team_id")
    def _check_mode_owner(self):
        for did in self:
            if did.mode == "dedicated" and not did.user_id:
                raise ValidationError(
                    _("Dedicated DID %s needs an owner (employee).", did.number)
                )
            # A shared DID without a team (e.g. fresh from the Plivo sync)
            # rings the default queue until a team is set.

    @api.constrains("usage", "number")
    def _check_promotional_series(self):
        for did in self:
            if (did.usage == "promotional" and did.number.startswith("+91")
                    and not did.number.startswith("+91140")):
                raise ValidationError(
                    _(
                        "Promotional DID %s must be a 140-series number (TRAI).",
                        did.number,
                    )
                )

    @api.model
    def _pbx_find(self, number):
        norm = normalize_phone(number, self.env)
        if not norm:
            return self.browse()
        return self.search([("number", "=", norm)], limit=1)

    # -- state changes (always with a reason, see did_state_wizard) -----
    def _pbx_set_state(self, new_state, reason):
        if not reason or not reason.strip():
            raise ValidationError(_("A reason is required."))
        event = {"active": "reactivate", "flagged": "flag", "retired": "retire"}[
            new_state
        ]
        Log = self.env["pbx.telephony.did.log"].sudo()
        for did in self:
            old = did.state
            if old == new_state:
                continue
            did.state = new_state
            Log.create(
                {
                    "did_id": did.id,
                    "event": event,
                    "reason": reason,
                    "old_state": old,
                    "new_state": new_state,
                }
            )
            did.message_post(
                body=_("%(event)s: %(reason)s", event=event.title(), reason=reason)
            )
            if new_state != "active":
                # Stop presenting it: clear it wherever it is the current caller ID.
                users = self.env["res.users"].sudo().search(
                    [
                        "|",
                        ("pbx_outbound_did_id", "=", did.id),
                        ("pbx_default_did_id", "=", did.id),
                    ]
                )
                for user in users:
                    if user.pbx_outbound_did_id == did:
                        user.pbx_outbound_did_id = False
                    if user.pbx_default_did_id == did:
                        user.pbx_default_did_id = False
        return True

    def _action_open_state_wizard(self, new_state):
        return {
            "type": "ir.actions.act_window",
            "res_model": "pbx.telephony.did.state.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_did_ids": self.ids,
                "default_new_state": new_state,
            },
        }

    def action_flag(self):
        return self._action_open_state_wizard("flagged")

    def action_retire(self):
        return self._action_open_state_wizard("retired")

    def action_reactivate(self):
        return self._action_open_state_wizard("active")

    # -- Plivo sync -----------------------------------------------------
    @api.model
    def _pbx_plivo_credentials(self):
        icp = self.env["ir.config_parameter"].sudo()
        auth_id = (icp.get_param("pbx_telephony.plivo_auth_id") or "").strip()
        token = (icp.get_param("pbx_telephony.plivo_auth_token") or "").strip()
        if not auth_id or not token:
            raise UserError(
                _("Set the Plivo Auth ID and Auth Token in Settings > Telephony first.")
            )
        return auth_id, token

    @api.model
    def _pbx_plivo_fetch_numbers(self):
        """All numbers rented on the Plivo account: {E.164: alias}."""
        auth_id, token = self._pbx_plivo_credentials()
        url = PLIVO_API.format(auth_id=auth_id)
        numbers = {}
        offset = 0
        for _page in range(500):  # hard stop: 10,000 numbers
            try:
                resp = requests.get(
                    url,
                    params={"limit": PLIVO_PAGE, "offset": offset},
                    auth=(auth_id, token),
                    timeout=20,
                )
            except requests.RequestException as e:
                raise UserError(
                    _("Could not reach Plivo: %s", type(e).__name__)
                ) from None
            if resp.status_code != 200:
                raise UserError(
                    _("Plivo refused the request (HTTP %s).", resp.status_code)
                )
            data = resp.json()
            objects = data.get("objects") or []
            for obj in objects:
                norm = normalize_phone("+" + str(obj.get("number") or "").lstrip("+"), self.env)
                if norm:
                    numbers[norm] = obj.get("alias") or ""
            meta = data.get("meta") or {}
            if not objects or not meta.get("next"):
                break
            offset += len(objects)
        return numbers

    @api.model
    def _pbx_sync_plivo(self):
        """Create missing Plivo DIDs, retire the ones gone from the account.

        Never deletes, never touches owner/mode/team of existing DIDs, never
        reactivates a retired DID by itself. GSM numbers are not affected.
        """
        remote = self._pbx_plivo_fetch_numbers()
        Did = self.sudo().with_context(active_test=False)
        existing = Did.search([("number", "in", list(remote))])
        known = set(existing.mapped("number"))
        # Back on the account: reactivate ONLY numbers the sync itself retired;
        # a manual retirement always stays.
        reactivated = Did.browse()
        Log = self.env["pbx.telephony.did.log"].sudo()
        for did in existing.filtered(lambda d: d.state == "retired" and d.line_type == "plivo"):
            last = Log.search(
                [("did_id", "=", did.id), ("event", "in", ("retire", "flag", "reactivate"))],
                order="date desc, id desc",
                limit=1,
            )
            if last.event == "retire" and last.reason == PLIVO_REMOVED_REASON:
                reactivated |= did
        reactivated._pbx_set_state("active", PLIVO_BACK_REASON)
        created = Did.browse()
        for number, alias in remote.items():
            if number in known:
                continue
            created |= Did.create(
                {
                    "number": number,
                    "name": alias or False,
                    "line_type": "plivo",
                    "mode": "shared",
                    "state": "active",
                    "notes": _("Created by Plivo sync."),
                }
            )
        retired = Did.browse()
        if remote:  # an empty answer is never taken as "all numbers gone"
            gone = Did.search(
                [
                    ("line_type", "=", "plivo"),
                    ("active", "=", True),
                    ("state", "!=", "retired"),
                    ("number", "not in", list(remote)),
                ]
            )
            gone._pbx_set_state("retired", PLIVO_REMOVED_REASON)
            retired = gone
        result = {
            "remote": len(remote),
            "created": len(created),
            "retired": len(retired),
            "reactivated": len(reactivated),
        }
        _logger.info("pbx_telephony: Plivo sync %s", result)
        return result

    def action_sync_plivo(self):
        res = self._pbx_sync_plivo()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Plivo sync"),
                "message": _(
                    "%(remote)s numbers on Plivo: %(created)s added, "
                    "%(retired)s retired, %(reactivated)s reactivated.",
                    **res,
                ),
                "type": "success" if res["remote"] else "warning",
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    @api.model
    def _cron_sync_plivo(self):
        try:
            self._pbx_sync_plivo()
        except UserError as e:
            _logger.warning("pbx_telephony: Plivo sync skipped: %s", e.args[0])
