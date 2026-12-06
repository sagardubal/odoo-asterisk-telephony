# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""forwarding rules and caller tune per number (DID).
rules by priority (P1-P5) in pbx.telephony.did.ring.

A number with "Use forwarding rules" rings its people / teams / extensions
by PRIORITY: everyone on P1 together, then (nobody answered) P2, and so on
up to P5. The same table is edited from the number (Forwarding page) and
from the Phone User (Incoming numbers). A Phone User with "Call forwarding
active" is rung through [ring-person] on the PBX: their phones first,
their chosen mobile when none of the phones can be reached.

Odoo only stores the rules. The PBX job pbx-fwd-sync (connector) reads
``did_forwarding`` + ``ring_persons`` from /pbx_telephony/directory every
minute, puts them into the PBX (AstDB) and fetches custom tunes from
/pbx_telephony/did_tune.
"""

import base64
import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from .pbx_telephony_device import SAFE_DIAL

EXTENSION_RE = re.compile(r"^\d{2,8}$")
MAX_PRIORITY = 5
TUNE_MAX_BYTES = 8 * 1024 * 1024  # ~ several minutes of MP3
TUNE_MODES = [
    ("default", "Company jingle (PBX default)"),
    ("custom", "Own audio file"),
    ("none", "No tune (normal ringing)"),
]


class PbxTelephonyDidRing(models.Model):
    _name = "pbx.telephony.did.ring"
    _description = "Who rings on a number"
    _order = "did_id, priority, id"

    did_id = fields.Many2one("pbx.telephony.did", "Number", required=True, index=True,
                             ondelete="cascade")
    priority = fields.Integer(
        default=1, required=True,
        help="1 rings first. If nobody on 1 answers, 2 rings, and so on (up to 5).")
    person_id = fields.Many2one("pbx.telephony.person", "Phone User", index="btree_not_null",
                                ondelete="cascade")
    team_id = fields.Many2one("crm.team", "Team", ondelete="cascade",
                              help="Every member of the team rings.")
    extension = fields.Char(help="A desk extension without a Phone User, e.g. 123.")

    _sql_constraints = [
        ("person_uniq", "unique(did_id, person_id)", "This person is already on this number."),
    ]

    @api.constrains("priority", "person_id", "team_id", "extension")
    def _check_line(self):
        for line in self:
            if not 1 <= line.priority <= MAX_PRIORITY:
                raise ValidationError(_("Priority must be 1 to %s.", MAX_PRIORITY))
            if len([t for t in (line.person_id, line.team_id, line.extension) if t]) != 1:
                raise ValidationError(_(
                    "%s: each line rings exactly one Phone User, team or extension.",
                    line.did_id.display_name))
            if line.extension and not EXTENSION_RE.match(line.extension.strip()):
                raise ValidationError(_("Extension must be 2 to 8 digits, e.g. 123."))

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        # added from the Phone User: the number starts using its rules
        lines.did_id.filtered(lambda d: not d.fwd_enabled).write({"fwd_enabled": True})
        return lines

    def _pbx_label(self):
        self.ensure_one()
        return self.person_id.name or self.team_id.name or (self.extension or "").strip()


class PbxTelephonyDid(models.Model):
    _inherit = "pbx.telephony.did"

    fwd_enabled = fields.Boolean(
        "Use forwarding rules", tracking=True,
        help="On: every call to this number rings the lines below by priority. Off: the "
        "normal routing (owner / team) applies. Used on carrier lines and the Matrix SIM.")
    fwd_ring_ids = fields.One2many("pbx.telephony.did.ring", "did_id", "Who rings")
    fwd_ring_seconds = fields.Integer("Each priority rings for (seconds)", default=25)
    caller_tune_mode = fields.Selection(
        TUNE_MODES, "Caller tune", default="default", required=True, tracking=True,
        help="What the caller hears while the phones ring.")
    caller_tune = fields.Binary("Tune file", attachment=True,
                                help="MP3 or WAV. The PBX converts it for the phone line.")
    caller_tune_name = fields.Char("Tune file name")
    caller_tune_version = fields.Integer(readonly=True, default=0, copy=False,
                                         help="Goes up on every new file; the PBX re-fetches it.")
    fwd_summary = fields.Char("Forwarding", compute="_compute_fwd_summary")

    @api.depends("fwd_enabled", "fwd_ring_ids.priority", "fwd_ring_ids.person_id",
                 "fwd_ring_ids.team_id", "fwd_ring_ids.extension")
    def _compute_fwd_summary(self):
        for did in self:
            if not did.fwd_enabled:
                did.fwd_summary = False
                continue
            parts = []
            for prio, lines in did._pbx_priorities():
                parts.append(f"P{prio}: " + ", ".join(line._pbx_label() for line in lines))
            did.fwd_summary = "; ".join(parts) or "-"

    def _pbx_priorities(self):
        """[(priority, lines)] in ring order, empty priorities left out."""
        self.ensure_one()
        lines = self.fwd_ring_ids.sorted(lambda r: (r.priority, r.id))
        return [(p, lines.filtered(lambda r, p=p: r.priority == p))
                for p in sorted(set(lines.mapped("priority")))]

    @api.constrains("fwd_ring_seconds")
    def _check_fwd_seconds(self):
        for did in self:
            if not 5 <= (did.fwd_ring_seconds or 0) <= 180:
                raise ValidationError(_("Ring time must be between 5 and 180 seconds."))

    @api.constrains("fwd_enabled", "fwd_ring_ids")
    def _check_fwd_lines(self):
        for did in self:
            if did.fwd_enabled and not did.fwd_ring_ids:
                raise ValidationError(_(
                    "%s: forwarding is on but nobody is set to ring.", did.display_name))

    @api.constrains("caller_tune_mode", "caller_tune")
    def _check_caller_tune(self):
        for did in self:
            if did.caller_tune_mode == "custom" and not did.caller_tune:
                raise ValidationError(_("%s: upload the tune file, or choose another caller tune.",
                                        did.display_name))
            if did.caller_tune and len(base64.b64decode(did.caller_tune)) > TUNE_MAX_BYTES:
                raise ValidationError(_("The tune file is larger than 8 MB."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("caller_tune"):
                vals["caller_tune_version"] = 1
        return super().create(vals_list)

    def write(self, vals):
        res = super().write(vals)
        if "caller_tune" in vals:
            for did in self:
                super(PbxTelephonyDid, did).write({"caller_tune_version": did.caller_tune_version + 1})
        return res

    # ------------------------------------------------------------------
    # export to the PBX
    # ------------------------------------------------------------------
    def _pbx_line_targets(self, lines, templates):
        """'&'-joined Dial targets of one priority: each Phone User's ringing
        phones (or their [ring-person] leg when call forwarding is on),
        every ringing device of the team members, the extra extensions."""
        tpl = templates["pjsip"]
        targets = []
        for line in lines:
            if line.person_id:
                person = line.person_id
                if person._pbx_fwd_mobile_number():
                    targets.append(f"Local/{person.id}@ring-person/n")
                else:
                    targets += person._pbx_phone_targets(templates)
            elif line.team_id:
                targets += self._pbx_team_targets(line.team_id, tpl)
            elif line.extension:
                targets.append(tpl.replace("{ext}", line.extension.strip()))
        seen, out = set(), []
        for t in targets:
            if t and t not in seen and SAFE_DIAL.match(t):
                seen.add(t)
                out.append(t)
        return "&".join(out)

    def _pbx_team_targets(self, team, tpl):
        Device = self.env["pbx.telephony.device"].sudo()
        people = team.member_ids.filtered(lambda u: u.active and not u.share)
        if not people:
            return []
        first, second = self.env["pbx.telephony.router"]._ring_stages(people.ids)
        targets = first + second
        ringing = Device.search([("user_id", "in", people.ids), ("ring_inbound", "=", True)]).user_id
        for user in people - ringing:
            if user.pbx_extension:
                targets.append(tpl.replace("{ext}", user.pbx_extension))
        return targets

    @api.model
    def _pbx_forwarding_export(self):
        """``did_forwarding`` for the directory export: numbers with rules or a
        non-default caller tune. ``stages`` = one Dial string per priority."""
        dids = self.sudo().search(["|", ("fwd_enabled", "=", True),
                                   ("caller_tune_mode", "!=", "default")])
        templates = self.env["pbx.telephony.device"].sudo()._templates()
        rows = []
        for did in dids:
            digits = re.sub(r"\D", "", did.number or "")
            if len(digits) < 10:
                continue
            tune = did.caller_tune_mode
            if tune == "custom" and not did.caller_tune:
                tune = "default"
            stages = []
            if did.fwd_enabled:
                for _prio, lines in did._pbx_priorities():
                    targets = did._pbx_line_targets(lines, templates)
                    if targets:
                        stages.append({"targets": targets, "seconds": did.fwd_ring_seconds})
            rows.append({
                "id": did.id,
                "did": digits[-10:],
                "number": did.number,
                "label": did.name or "",
                "forward": bool(stages),
                "stages": stages,
                "tune": tune,
                "tune_version": did.caller_tune_version if tune == "custom" else 0,
            })
        return rows

    @api.model
    def _pbx_ring_persons_export(self):
        """``ring_persons``: the [ring-person] data of every Phone User on
        a forwarding number with call forwarding active (phones, mobile, the
        extension the mobile whisper names). Only these mobiles leave Odoo."""
        lines = self.env["pbx.telephony.did.ring"].sudo().search(
            [("person_id", "!=", False), ("did_id.fwd_enabled", "=", True)])
        templates = self.env["pbx.telephony.device"].sudo()._templates()
        rows = []
        for person in lines.person_id:
            mobile = person._pbx_fwd_mobile_number()
            if not mobile:
                continue
            nums = person._pbx_numbers()
            rows.append({
                "id": person.id,
                "devices": "&".join(person._pbx_phone_targets(templates)),
                "mobile": mobile,
                "ext": nums.get("voip") or nums.get("odoo") or nums.get("analog") or "",
            })
        return rows
