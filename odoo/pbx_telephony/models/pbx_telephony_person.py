# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Phone Users: one record per person, the master of their phones.

Decision: the person is the master.
A Phone User is an Odoo user OR someone without an Odoo login (name,
e-mail, mobile), with a category and four IDs:

- **Analog phone**: today a Matrix analog port (3xx, rung through
  ``Local/{n}@from-internal/n``, not a FreePBX extension); after the
  Dinstar FXS migration a FreePBX extension ("analog on FreePBX (FXS)").
- **VoIP phone**: the desk / IP phone, a FreePBX PJSIP extension. May be a
  SHARED desk (e.g. 117) used by several people.
- **Linphone**: a softphone extension, either the same number as the VoIP
  phone (one extension, several registrations) or its own.
- **Odoo phone**: the WebRTC browser extension (99xxx), one per person.

Each ID points to a ``pbx.telephony.extension`` (the technical layer:
push / sync / password / QR logic stays there). Saving a person:

1. finds or creates the extensions of the four IDs (new ones get a
   generated password) and names them after the person (a shared desk
   keeps its own name and gets no single owner);
2. keeps the person's phone devices (``pbx.telephony.device``) in line
   with the IDs, so routing keeps working per user: one device per ID,
   "Ring on incoming" per ID. A shared desk becomes a device only for the
   people who ring on it. Devices the person did not create ("other
   devices") are never touched;
3. fills the Odoo user's PBX Extension (VoIP, else own Linphone, else FXS),
   VOIP tab (Odoo phone), primary and click-to-call device;
4. pushes new and changed extensions to FreePBX in one request (errors
   end up as "Push failed" on the extension, never block the save).

The install builds the Phone Users from the existing data
without changing routing (``_pbx_build_from_existing``).
"""

import logging
import re

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools.phone import forward_number
from .pbx_telephony_extension import NAME_RX, PBX_KINDS, _norm_name, new_secret
from .pbx_telephony_pbx_api import PbxPbxError

_logger = logging.getLogger(__name__)

SLOTS = [("analog", "Analog phone"), ("voip", "VoIP phone"), ("linphone", "Linphone"),
         ("odoo", "Odoo phone")]
SLOT_LABELS = dict(SLOTS)
# where a person's calls ring. Set by the
# person in the phone menu; the connector applies it on FreePBX
# (call forward to [away] / DND) for every desk number of the person.
RING_MODES = [
    ("office", "At office"),
    ("away", "Away: Odoo / app first, then mobile"),
    ("mobile", "Away: mobile only"),
    ("dnd", "Do not disturb"),
]
ANALOG_TYPES = [("matrix", "Analog via Matrix"), ("fxs", "Analog on FreePBX (FXS)")]
NUM_RX = re.compile(r"^\d{2,8}$")
# slot -> phone device kind
DEVICE_KIND = {"voip": "desk", "linphone": "app", "odoo": "browser"}
# order of new devices (ring strings list them in this order)
DEVICE_SEQUENCE = {"voip": 10, "linphone": 11, "odoo": 12, "analog": 13}
# slot -> extension kinds accepted when an EXISTING extension is linked
EXT_KINDS_OK = {
    "voip": ("desk", "softphone"),
    "linphone": ("softphone", "desk"),
    "odoo": ("browser",),
    "matrix": ("analog",),
    "fxs": ("fxs", "desk"),
}
# fields whose change re-applies the person to extensions/devices/user
SYNC_FIELDS = (
    "name", "user_id", "email", "mobile", "category_id", "active",
    "analog_type", "analog_number", "voip_number", "linphone_number", "linphone_same_as_voip",
    "odoo_number", "ring_analog", "ring_voip", "ring_linphone", "ring_odoo",
    "primary_slot", "c2c_slot", "fxs_port_id",
)
# fields whose change can change which calls are private
# a change of these recomputes the person's calls (private recording and,
# the call's department)
PRIVACY_FIELDS = (
    "private_recordings", "user_id", "analog_number", "voip_number", "linphone_number",
    "linphone_same_as_voip", "odoo_number", "department_id",
)
# a change of these re-sends a person's (non-office) ring mode to the PBX
RING_FIELDS = ("analog_number", "voip_number", "linphone_number", "linphone_same_as_voip",
               "odoo_number", "mobile", "user_id")
STATUS = [("online", "Online"), ("offline", "Offline"), ("unknown", "Unknown"), ("none", "-")]


class PbxTelephonyPerson(models.Model):
    _name = "pbx.telephony.person"
    _description = "Phone User"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "name, id"
    _rec_names_search = ["name", "analog_number", "voip_number", "linphone_number", "odoo_number"]

    name = fields.Char(required=True, tracking=True, compute="_compute_name", store=True,
                       readonly=False, precompute=True)
    user_id = fields.Many2one("res.users", "Odoo User", tracking=True, index="btree_not_null",
                              domain=[("share", "=", False)],
                              help="Empty = a person without an Odoo login.")
    email = fields.Char(tracking=True)
    mobile = fields.Char(tracking=True)
    category_id = fields.Many2one("pbx.telephony.extension.category", "Category", tracking=True,
                                  index=True)
    # the HR department of the user's employee; typed by hand for
    # people without a login. Lists group by it; the number directory PDF
    # picks departments.
    department_id = fields.Many2one(
        "hr.department", "Department", tracking=True, index=True,
        compute="_compute_department", store=True, readonly=False, precompute=True)
    active = fields.Boolean(default=True, tracking=True)
    notes = fields.Text()
    ring_mode = fields.Selection(
        RING_MODES, "Where my calls ring", default="office", required=True, tracking=True,
        help="At office: desk, Odoo and app ring as usual. Away: the desk phone stays quiet, the "
        "Odoo phone and Linphone ring for 20 s if online, then the mobile. Mobile only: straight "
        "to the mobile. Do not disturb: callers go to voicemail. Applies to every call to the "
        "person's numbers (colleagues and customers).")
    private_recordings = fields.Boolean(
        "Private recordings", default=False, tracking=True,
        help="Only members of 'play private recordings' can play them. A call is private when "
        "any of its parties (agent or one of our extensions) is a Phone User with this on.")

    # the four IDs (typed by hand) and the extension each one points to
    # the gateway port an FXS analog phone hangs on
    fxs_port_id = fields.Many2one(
        "pbx.telephony.gateway.port", "Analog port", tracking=True, ondelete="set null",
        index="btree_not_null", copy=False,
        help="The analog gateway port this person's analog phone is plugged into. Saving "
        "puts the analog number on that port (the gateway is set up through the PBX connector).")
    fxs_port_state = fields.Selection(related="fxs_port_id.push_state", string="Port status")
    fxs_port_error = fields.Char(related="fxs_port_id.push_error", string="Port problem")
    analog_type = fields.Selection(ANALOG_TYPES, "Analog type", default="matrix", required=True,
                                   tracking=True)
    analog_number = fields.Char("Analog phone", tracking=True,
                                help="Matrix analog port (3xx) or, after the FXS migration, the "
                                "FreePBX extension of the FXS port.")
    voip_number = fields.Char("VoIP phone", tracking=True,
                              help="Desk / IP phone extension (PJSIP). May be a shared desk used "
                              "by several people, e.g. 117.")
    linphone_same_as_voip = fields.Boolean("Linphone = VoIP phone", tracking=True,
                                           help="Linphone registers on the VoIP phone's number.")
    linphone_number = fields.Char("Linphone", tracking=True,
                                  help="Its own softphone extension (if not the VoIP number).")
    odoo_number = fields.Char("Odoo phone", tracking=True,
                              help="The browser (WebRTC) extension, e.g. 99177. One per person.")
    analog_ext_id = fields.Many2one("pbx.telephony.extension", "Analog extension", readonly=True,
                                    copy=False, ondelete="set null")
    voip_ext_id = fields.Many2one("pbx.telephony.extension", "VoIP extension", readonly=True,
                                  copy=False, ondelete="set null")
    linphone_ext_id = fields.Many2one("pbx.telephony.extension", "Linphone extension",
                                      readonly=True, copy=False, ondelete="set null")
    odoo_ext_id = fields.Many2one("pbx.telephony.extension", "Odoo phone extension",
                                  readonly=True, copy=False, ondelete="set null")
    ring_analog = fields.Boolean("Ring analog", default=True, tracking=True)
    ring_voip = fields.Boolean("Ring VoIP", default=True, tracking=True)
    ring_linphone = fields.Boolean("Ring Linphone", default=True, tracking=True)
    ring_odoo = fields.Boolean("Ring Odoo phone", default=True, tracking=True)
    primary_slot = fields.Selection(
        SLOTS, "Primary device", tracking=True,
        help="Incoming calls ring this phone alone first (about 3 rings), then the others. "
        "Empty = all ringing phones at once.")
    c2c_slot = fields.Selection(
        [s for s in SLOTS if s[0] != "odoo"], "Click-to-call device", tracking=True,
        help="Clicking a number in Odoo rings this phone first (with Call using = desk phone).")
    call_using = fields.Selection(related="user_id.pbx_call_using", readonly=False)
    device_ids = fields.One2many("pbx.telephony.device", "person_id", "Devices", readonly=True)
    other_device_ids = fields.Many2many("pbx.telephony.device", compute="_compute_other_devices",
                                        string="Other devices")

    # computed display
    analog_status = fields.Selection(STATUS, compute="_compute_status")
    voip_status = fields.Selection(STATUS, compute="_compute_status")
    linphone_status = fields.Selection(STATUS, compute="_compute_status")
    odoo_status = fields.Selection(STATUS, compute="_compute_status")
    status_html = fields.Html("Status", compute="_compute_status", sanitize=False)
    linphone_display = fields.Char("Linphone ", compute="_compute_linphone_display")
    voip_shared_with = fields.Char("Shared with", compute="_compute_shared")
    analog_shared_with = fields.Char("Analog shared with", compute="_compute_shared")
    pbx_state = fields.Selection(
        [("synced", "In sync"), ("pending", "Changes to push"), ("draft", "Not on FreePBX yet"),
         ("error", "Push failed"), ("none", "No FreePBX extension")],
        "FreePBX", compute="_compute_pbx_state")
    pbx_error = fields.Char("FreePBX problem", compute="_compute_pbx_state")

    _sql_constraints = [
        ("user_uniq", "unique(user_id)", "This Odoo user already is a Phone User."),
        ("fxs_port_uniq", "unique(fxs_port_id)", "Someone else is already on this analog port."),
    ]

    # ------------------------------------------------------------------
    # computes
    # ------------------------------------------------------------------
    @api.depends("user_id.employee_ids.department_id")
    def _compute_department(self):
        for person in self:
            dept = person.user_id.sudo().employee_ids[:1].department_id
            if dept:
                person.department_id = dept
            elif not person.department_id:
                person.department_id = False

    @api.depends("user_id.name")
    def _compute_name(self):
        for person in self:
            person.name = person.user_id.name if person.user_id else person.name

    def _pbx_slot_ext(self, slot):
        self.ensure_one()
        if slot == "linphone" and self.linphone_same_as_voip:
            return self.voip_ext_id
        return self[f"{slot}_ext_id"]

    def _pbx_slot_number(self, slot):
        self.ensure_one()
        if slot == "linphone" and self.linphone_same_as_voip:
            return (self.voip_number or "").strip()
        return (self[f"{slot}_number"] or "").strip()

    def _pbx_numbers(self):
        self.ensure_one()
        numbers = {s: self._pbx_slot_number(s) for s, _l in SLOTS}
        return {s: n for s, n in numbers.items() if n}

    @api.depends("analog_number", "voip_number", "linphone_number", "odoo_number",
                 "linphone_same_as_voip", "analog_ext_id", "voip_ext_id", "linphone_ext_id",
                 "odoo_ext_id")
    @api.depends_context("uid")
    def _compute_status(self):
        colors = {"online": "text-success", "offline": "text-danger"}
        labels = dict(STATUS)
        for person in self:
            dots = []
            for slot, label in SLOTS:
                number = person._pbx_slot_number(slot)
                ext = person._pbx_slot_ext(slot).sudo()
                if not number:
                    status = "none"
                elif not ext or ext.kind not in PBX_KINDS:
                    status = "unknown"
                else:
                    status = ext.online_status or "unknown"
                person[f"{slot}_status"] = status
                if status != "none" and not (slot == "linphone" and person.linphone_same_as_voip):
                    dots.append(Markup('<span class="{cls} me-1" title="{title}">&#9679;</span>').format(
                        cls=colors.get(status, "text-muted"),
                        title=f"{label} {number}: {labels[status]}"))
            person.status_html = Markup("").join(dots)

    @api.depends("linphone_same_as_voip", "linphone_number", "voip_number")
    def _compute_linphone_display(self):
        for person in self:
            if person.linphone_same_as_voip:
                person.linphone_display = _("= VoIP %s", person.voip_number) if person.voip_number else ""
            else:
                person.linphone_display = person.linphone_number or ""

    @api.depends("voip_number", "analog_number")
    def _compute_shared(self):
        for person in self:
            for slot in ("voip", "analog"):
                number = person[f"{slot}_number"]
                others = self.browse()
                if number:
                    others = self.sudo().search([(f"{slot}_number", "=", number),
                                                 ("id", "!=", person._origin.id or 0)])
                person[f"{slot}_shared_with"] = ", ".join(others.mapped("name"))

    @api.depends("device_ids", "user_id")
    def _compute_other_devices(self):
        for person in self:
            person.other_device_ids = person.user_id.sudo().pbx_device_ids.filtered(
                lambda d: not d.person_slot) if person.user_id else False

    @api.depends("analog_ext_id.pbx_state", "voip_ext_id.pbx_state", "linphone_ext_id.pbx_state",
                 "odoo_ext_id.pbx_state")
    def _compute_pbx_state(self):
        order = ["error", "pending", "draft", "synced"]
        for person in self:
            exts = person._pbx_extensions().sudo().filtered(lambda e: e.kind in PBX_KINDS)
            states = set(exts.mapped("pbx_state"))
            person.pbx_state = next((s for s in order if s in states), "none")
            person.pbx_error = "; ".join(f"{e.number}: {e.pbx_error}" for e in exts if e.pbx_error) or False

    def _pbx_extensions(self):
        exts = self.env["pbx.telephony.extension"]
        for person in self:
            exts |= person.analog_ext_id | person.voip_ext_id | person.linphone_ext_id | person.odoo_ext_id
        return exts

    # ------------------------------------------------------------------
    # checks
    # ------------------------------------------------------------------
    @api.onchange("user_id")
    def _onchange_user_id(self):
        if self.user_id:
            self.email = self.user_id.email or self.email
        else:
            self.odoo_number = False
            self.primary_slot = False if self.primary_slot == "odoo" else self.primary_slot

    @api.onchange("voip_number")
    def _onchange_voip_number(self):
        if self.voip_number and not self.odoo_number and self.user_id and self.voip_number.isdigit() \
                and len(self.voip_number) <= 4:
            self.odoo_number = f"99{self.voip_number}"

    @api.constrains("fxs_port_id", "analog_number")
    def _check_fxs_port(self):
        for person in self:
            if person.fxs_port_id and not person.analog_number:
                raise ValidationError(_(
                    "%s is on an analog port but has no analog number: type the number the "
                    "analog phone should have.", person.name))

    @api.constrains("analog_number", "voip_number", "linphone_number", "odoo_number",
                    "linphone_same_as_voip", "user_id", "active", "primary_slot", "c2c_slot",
                    "ring_analog", "ring_voip", "ring_linphone", "ring_odoo")
    def _check_ids(self):
        Person = self.sudo().with_context(active_test=True)
        for person in self:
            own = person._pbx_numbers()
            for slot in ("analog", "voip", "linphone", "odoo"):
                raw = (person[f"{slot}_number"] or "").strip()
                if raw and not NUM_RX.match(raw):
                    raise ValidationError(_("%(id)s of %(name)s: %(n)s is not 2 to 8 digits.",
                                            id=SLOT_LABELS[slot], name=person.name, n=raw))
            if person.linphone_same_as_voip and not person.voip_number:
                raise ValidationError(_("%s: 'Linphone = VoIP phone' needs a VoIP phone number.",
                                        person.name))
            if person.odoo_number and not person.user_id:
                raise ValidationError(_("%s: an Odoo phone needs an Odoo user.", person.name))
            seen = {}
            for slot, number in own.items():
                if slot == "linphone" and person.linphone_same_as_voip:
                    continue
                if number in seen:
                    raise ValidationError(_(
                        "%(name)s: %(n)s is both %(a)s and %(b)s. For Linphone on the desk number "
                        "tick 'Linphone = VoIP phone'.", name=person.name, n=number,
                        a=SLOT_LABELS[seen[number]], b=SLOT_LABELS[slot]))
                seen[number] = slot
            if not person.active:
                continue
            # numbers used by other active people: only a desk (VoIP) or an
            # analog port may be shared, and only in the same role
            for slot, number in own.items():
                if slot == "linphone" and person.linphone_same_as_voip:
                    continue
                for oslot in ("analog", "voip", "linphone", "odoo"):
                    others = Person.search([(f"{oslot}_number", "=", number),
                                            ("id", "!=", person.id)], limit=1)
                    if oslot == "linphone":
                        others = others.filtered(lambda p: not p.linphone_same_as_voip)
                    if not others:
                        continue
                    if slot == oslot and slot in ("voip", "analog"):
                        continue  # a shared desk / port
                    raise ValidationError(_(
                        "%(n)s is already %(other)s's %(oslot)s. Only a VoIP phone (desk) or an "
                        "analog port can be shared.", n=number, other=others.name,
                        oslot=SLOT_LABELS[oslot]))
            for field, slot in (("primary_slot", person.primary_slot), ("c2c_slot", person.c2c_slot)):
                if not slot:
                    continue
                if slot not in own:
                    raise ValidationError(_("%(name)s: the %(what)s is %(slot)s, but that ID is empty.",
                                            name=person.name, what=person._fields[field].string.lower(),
                                            slot=SLOT_LABELS[slot]))
                if not person.user_id:
                    raise ValidationError(_("%s: primary and click-to-call devices are for Odoo users.",
                                            person.name))
            if person.primary_slot:
                ring_slot = "voip" if person.primary_slot == "linphone" and person.linphone_same_as_voip \
                    else person.primary_slot
                if not person[f"ring_{ring_slot}"]:
                    raise ValidationError(_("%s: the primary device must ring on incoming calls.",
                                            person.name))

    # ------------------------------------------------------------------
    # create / write
    # ------------------------------------------------------------------
    @api.model
    def _pbx_clean_vals(self, vals):
        for slot in ("analog", "voip", "linphone", "odoo"):
            if vals.get(f"{slot}_number"):
                vals[f"{slot}_number"] = str(vals[f"{slot}_number"]).strip()
        if vals.get("linphone_same_as_voip"):
            vals["linphone_number"] = False
        if vals.get("fxs_port_id"):
            vals["analog_type"] = "fxs"  # a gateway port is always FXS
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._pbx_clean_vals(vals)
        persons = super().create(vals_list)
        persons._pbx_recompute_calls()
        if not self.env.context.get("pbx_no_sync"):
            self.env["pbx.telephony.extension"]._pbx_check_manager()
            for person in persons:
                person._pbx_apply({}, push=not self.env.context.get("pbx_no_push"))
        return persons

    def write(self, vals):
        vals = self._pbx_clean_vals(dict(vals))
        sync = not self.env.context.get("pbx_no_sync") and any(f in vals for f in SYNC_FIELDS)
        old = {}
        if sync:
            self.env["pbx.telephony.extension"]._pbx_check_manager()
            for person in self:
                old[person.id] = {
                    "user": person.user_id,
                    "fxs_port": person.fxs_port_id,
                    "analog_number": person.analog_number,
                    "numbers": person._pbx_numbers(),
                    "exts": {s: person._pbx_slot_ext(s) for s, _l in SLOTS},
                }
        privacy = any(f in vals for f in PRIVACY_FIELDS)
        before = self._pbx_party_keys() if privacy else None
        flag_before = {p.id: p.private_recordings for p in self} if "private_recordings" in vals else {}
        ring = "ring_mode" in vals or (any(f in vals for f in RING_FIELDS)
                                       and any(p.ring_mode != "office" for p in self))
        ring_before = {p.id: p._pbx_ring_keys() for p in self} if ring else {}
        if vals.get("ring_mode"):
            for person in self:
                person._pbx_check_ring_mode(vals["ring_mode"])
        res = super().write(vals)
        if ring and not self.env.context.get("pbx_no_push"):
            for person in self:
                person._pbx_push_ring_mode(old_keys=ring_before.get(person.id))
        if sync:
            for person in self:
                person._pbx_apply(old[person.id], push=not self.env.context.get("pbx_no_push"))
        if privacy:
            self._pbx_recompute_calls(extra=before)
        if flag_before:
            self._pbx_log_privacy(flag_before)
        return res

    # ------------------------------------------------------------------
    # ring mode
    # ------------------------------------------------------------------
    def _pbx_ring_keys(self):
        """The numbers whose calls follow the ring mode: the desk numbers
        (analog, VoIP), else the Odoo phone for someone without a desk."""
        self.ensure_one()
        keys = [n for n in (self._pbx_slot_number("analog"), self._pbx_slot_number("voip")) if n]
        if not keys and self._pbx_slot_number("odoo"):
            keys = [self._pbx_slot_number("odoo")]
        return keys

    def _pbx_ring_devices(self):
        """Dial string of the Odoo phone + Linphone ("&"-joined) rung first
        when away. Linphone on the VoIP number rings that number's every
        registration (the desk Grandstream too: same extension)."""
        self.ensure_one()
        keys = set(self._pbx_ring_keys())
        nums = []
        for slot in ("odoo", "linphone"):
            n = self._pbx_slot_number(slot)
            if n and n not in nums and (n not in keys or slot == "linphone"):
                nums.append(n)
        return "&".join(f"Local/{n}@ring-device/n" for n in nums[:6])

    def _pbx_ring_mobile(self):
        """91XXXXXXXXXX: the user's employee Work Mobile, else the Phone
        User's mobile; "" when neither is an allowed forwarding number."""
        self.ensure_one()
        raw = self.user_id.sudo()._pbx_raw_forward_mobile() if self.user_id else ""
        mobile = forward_number(raw, self.env) or forward_number(self.mobile or "", self.env)
        return mobile[1:] if mobile else ""

    def _pbx_check_ring_mode(self, mode):
        self.ensure_one()
        if mode in ("away", "mobile") and not self._pbx_ring_mobile() and (
                mode == "mobile" or not self._pbx_ring_devices()):
            raise UserError(_(
                "%s has no valid mobile number: set the Work Mobile on the employee (My "
                "Preferences) or the Mobile on the Phone User first.", self.name))
        if mode != "office" and not self._pbx_ring_keys():
            raise UserError(_("%s has no phone number to route.", self.name))

    def _pbx_push_ring_mode(self, old_keys=None):
        """Send the ring mode of this person's numbers to the connector;
        numbers the person no longer has go back to 'office'."""
        self.ensure_one()
        keys = self._pbx_ring_keys()
        items = [{"number": n, "mode": "office"} for n in (old_keys or []) if n not in keys]
        devices, mobile = self._pbx_ring_devices(), self._pbx_ring_mobile()
        for n in keys:
            items.append({"number": n, "mode": self.ring_mode, "devices": devices, "mobile": mobile})
        if not items:
            return
        try:
            data = self.env["pbx.telephony.pbx.api"]._pbx_call(
                "POST", "/pbx/ringmode", payload={"items": items}, timeout=20)
        except PbxPbxError as e:
            raise UserError(_("Could not change where %(name)s's calls ring: %(err)s",
                              name=self.name, err=e)) from None
        if not data.get("ok"):
            errors = ", ".join(f"{r.get('number')}: {r.get('error') or 'failed'}"
                               for r in data.get("results", []) if not r.get("ok"))
            raise UserError(_("The PBX did not accept the change (%s).", errors or "-"))

    def unlink(self):
        keys = self._pbx_party_keys()
        res = super().unlink()
        self.env["voip.call"].sudo()._pbx_calls_of_parties(*keys)._pbx_recompute_recording_private()
        return res

    # ------------------------------------------------------------------
    # private recordings
    # ------------------------------------------------------------------
    def _pbx_party_keys(self):
        """(user ids, numbers) these people are a call party by."""
        users, numbers = set(), set()
        for person in self.sudo():
            if person.user_id:
                users.add(person.user_id.id)
            numbers |= set(person._pbx_numbers().values())
        return users, numbers

    def _pbx_recompute_calls(self, extra=None):
        """Recompute "Private recording" of the calls these people are (or,
        with ``extra``, were) a party of."""
        users, numbers = self._pbx_party_keys()
        if extra:
            users |= extra[0]
            numbers |= extra[1]
        Call = self.env["voip.call"].sudo()
        return Call._pbx_calls_of_parties(users, numbers)._pbx_recompute_recording_private()

    def _pbx_log_privacy(self, flag_before):
        Audit = self.env["pbx.telephony.audit"]
        label = {True: _("on"), False: _("off")}
        for person in self:
            was = bool(flag_before.get(person.id))
            if was == person.private_recordings:
                continue
            Audit._pbx_log(
                "update", _("Private recordings %(state)s for Phone User %(name)s",
                            state=label[person.private_recordings], name=person.name),
                user=person.user_id or None, field="private_recordings",
                old=label[was], new=label[person.private_recordings])

    # ------------------------------------------------------------------
    # applying a person: extensions, devices, user fields, FreePBX
    # ------------------------------------------------------------------
    def _pbx_wanted_kind(self, slot):
        if slot == "analog":
            return "analog" if self.analog_type == "matrix" else "fxs"
        return {"voip": "desk", "linphone": "softphone", "odoo": "browser"}[slot]

    def _pbx_ext_name(self, slot, number):
        suffix = {"odoo": " (Odoo)", "linphone": " (Linphone)"}.get(slot, "")
        Ext = self.env["pbx.telephony.extension"]
        base = Ext._pbx_safe_name(self.name, "")[: 50 - len(suffix)].strip()
        name = f"{base}{suffix}" if base else number
        return name if NAME_RX.match(name) else number

    def _pbx_owners(self, ext):
        """Active people using ``ext`` in any of their IDs."""
        if not ext:
            return self.browse()
        Person = self.sudo().with_context(active_test=True)
        return Person.search(["|", "|", "|", ("analog_ext_id", "=", ext.id),
                              ("voip_ext_id", "=", ext.id), ("linphone_ext_id", "=", ext.id),
                              ("odoo_ext_id", "=", ext.id)])

    def _pbx_apply(self, old, push=True):
        """Bring extensions, devices and the user in line with this person.
        ``old``: values before the write ({"user", "numbers", "exts"})."""
        self.ensure_one()
        person = self.sudo()
        Ext = self.env["pbx.telephony.extension"].sudo().with_context(
            active_test=False, pbx_no_user_sync=True)
        old_exts = old.get("exts") or {}
        old_numbers = old.get("numbers") or {}
        created = Ext.browse()
        touched = Ext.browse()
        link_vals = {}
        if person.active:
            for slot, _label in SLOTS:
                if slot == "linphone" and person.linphone_same_as_voip:
                    continue
                number = person._pbx_slot_number(slot)
                current = person[f"{slot}_ext_id"]
                if not number:
                    if current:
                        link_vals[f"{slot}_ext_id"] = False
                    continue
                if current and current.number == number:
                    continue  # unchanged link: no kind check (data from before 18.0.4)
                kind = person._pbx_wanted_kind(slot)
                ext = Ext.search([("number", "=", number)], limit=1)
                if ext:
                    ok_kinds = EXT_KINDS_OK["matrix" if kind == "analog" else
                                            ("fxs" if kind == "fxs" else slot)]
                    if ext.kind not in ok_kinds:
                        raise UserError(_(
                            "%(n)s is a %(kind)s extension and cannot be %(name)s's %(slot)s.",
                            n=number, kind=dict(ext._fields["kind"].selection).get(ext.kind),
                            name=person.name, slot=SLOT_LABELS[slot]))
                    if not ext.active:
                        ext.write({"active": True})
                else:
                    vals = {
                        "number": number, "kind": kind,
                        "name": person._pbx_ext_name(slot, number),
                        "category_id": person.category_id.id or False,
                        "max_contacts": 1 if kind == "browser" else 3,
                        "notes": _("Created for Phone User %s.", person.name),
                    }
                    if kind in PBX_KINDS:
                        vals["secret"] = new_secret()
                    ext = Ext.create(vals)
                    created |= ext
                link_vals[f"{slot}_ext_id"] = ext.id
            if person.linphone_same_as_voip:
                want = link_vals.get("voip_ext_id", person.voip_ext_id.id) or False
                if person.linphone_ext_id.id != want:
                    link_vals["linphone_ext_id"] = want
        if link_vals:
            person.with_context(pbx_no_sync=True).write(link_vals)
        new_exts = {s: person._pbx_slot_ext(s) for s, _l in SLOTS}
        # owners of every extension that was or is this person's
        for ext in set(old_exts.values()) | set(new_exts.values()):
            if ext:
                touched |= person._pbx_set_ext_owner(ext, newly=ext in created or ext not in old_exts.values())
        cid_changed = person._pbx_set_browser_cid(old_exts.get("odoo"))
        person._pbx_sync_devices()
        if person.user_id:
            person._pbx_sync_user_fields(old_numbers)
        old_user = old.get("user")
        if old_user and old_user != person.user_id:
            person._pbx_release_user(old_user, old_numbers)
        # IDs this person no longer has: disabled on FreePBX when nobody needs them
        gone = Ext.browse([e.id for e in set(old_exts.values()) if e and e not in new_exts.values()])
        disabled = person._pbx_disable_unused(gone)
        if push:
            todo = created | touched.filtered(
                lambda e: e.kind in PBX_KINDS and e.pbx_state in ("pending", "error"))
            todo |= cid_changed.filtered(lambda e: e.pbx_state in ("draft", "pending", "error"))
            todo = todo.filtered(lambda e: e.kind in PBX_KINDS and e.active and e.pbx_enabled)
            # ... and the ones just disabled, in the same request
            todo |= disabled.filtered(lambda e: e.on_pbx and e.pbx_state in ("pending", "error"))
            if todo:
                todo.with_context(pbx_no_user_sync=False)._pbx_push()
                for ext in todo.filtered(lambda e: e.kind == "browser" and e.pbx_state == "synced"):
                    if person.user_id and ext == person.odoo_ext_id:
                        ext._pbx_sync_user(person.user_id)
            person._pbx_sync_fxs_port(old)
        return True

    # ------------------------------------------------------------------
    # analog gateway port
    # ------------------------------------------------------------------
    def _pbx_fxs_wanted(self):
        """(port, number) this person should have on a gateway."""
        self.ensure_one()
        if self.active and self.analog_type == "fxs" and self.fxs_port_id and self.analog_number:
            return self.fxs_port_id, self.analog_number
        return self.env["pbx.telephony.gateway.port"], ""

    def _pbx_sync_fxs_port(self, old):
        """Put the analog number on the gateway port; clear the port the
        person left. Runs after the FreePBX push (the connector takes the
        port password from FreePBX). Never raises: problems show on the port."""
        self.ensure_one()
        port, number = self._pbx_fxs_wanted()
        old_port = old.get("fxs_port") or self.env["pbx.telephony.gateway.port"]
        if old_port and old_port != port and not old_port.sudo().person_ids:
            old_port._pbx_push("")
        if not port:
            return
        if port == old_port and number == old.get("analog_number") and port.push_state == "ok" \
                and port.device_number == number:
            return
        ext = self.analog_ext_id
        if not (ext and ext.pbx_state == "synced"):
            port.sudo().write({"push_state": "error", "push_error": _(
                "Analog extension %s is not on FreePBX yet (see FreePBX status): fix it, then "
                "Push to gateway.", number)})
            return
        port._pbx_push(number, self.name)

    # ------------------------------------------------------------------
    # one visible number per person
    # ------------------------------------------------------------------
    def _pbx_wanted_cid(self):
        """What this person's Odoo phone presents as internal caller ID: the
        VoIP (desk) number; False = its own number (no desk, e.g. a person
        with only an Odoo phone and an analog port keeps 119)."""
        self.ensure_one()
        return ((self.voip_number or "").strip() or False) if self.active else False

    def _pbx_set_browser_cid(self, old_ext=None):
        """Set "Shows as" on this person's Odoo phone extension (and clear it
        on the one the person no longer has). The extensions become "Changes
        to push"; returns the ones changed."""
        self.ensure_one()
        Ext = self.env["pbx.telephony.extension"].sudo().with_context(pbx_no_user_sync=True)
        changed = Ext.browse()
        ext = Ext.browse(self.odoo_ext_id.id)
        want = self._pbx_wanted_cid() if ext.kind == "browser" else False
        if ext and ext.kind == "browser" and (ext.cid_number or False) != want:
            ext.write({"cid_number": want})
            changed |= ext
        old_ext = Ext.browse(old_ext.id) if old_ext else Ext
        if old_ext and old_ext != ext and old_ext.cid_number:
            old_ext.write({"cid_number": False})
            changed |= old_ext
        return changed

    @api.model
    def _pbx_hidden_numbers(self):
        """{Odoo phone number: desk number} of people who have both: their
        Odoo phone presents the desk number and is not listed as a number of
        its own (contacts, phone book, colleague search, call history). An
        Odoo phone that is a person's only phone number stays visible."""
        rows = self.sudo().with_context(active_test=False).search_read(
            [("odoo_number", "!=", False), ("voip_number", "!=", False)],
            ["odoo_number", "voip_number", "active"], order="active desc, id")
        out = {}
        for row in rows:
            num = (row["odoo_number"] or "").strip()
            if num and num not in out:
                out[num] = (row["voip_number"] or "").strip()
        return out

    @api.model
    def _pbx_visible_number(self, number, hidden=None):
        """``number`` as people should see / dial it (a hidden Odoo phone ->
        its person's desk number)."""
        num = (number or "").strip()
        if not num:
            return number
        hidden = self._pbx_hidden_numbers() if hidden is None else hidden
        return hidden.get(num) or number

    def _pbx_disable_unused(self, exts):
        """``exts``: IDs this person just lost (cleared or replaced). Each one
        that no other active person or user still uses, and that is a FreePBX
        extension (not a Matrix analog port, a service / virtual number, a
        chat group, a conference room or a team queue), is disabled on
        FreePBX (``pbx_enabled`` off: the connector gives it an unknown random
        password and flags it; Enable brings it back) - never deleted. The
        caller pushes it. Chatter + change log say what happened to each.
        Returns the extensions disabled."""
        self.ensure_one()
        person = self.sudo()
        Ext = self.env["pbx.telephony.extension"].sudo()
        disabled = Ext.browse()
        if not exts:
            return disabled
        Audit = self.env["pbx.telephony.audit"]
        Users = self.env["res.users"].sudo()
        Device = self.env["pbx.telephony.device"].sudo()
        reserved = set(self.env["pbx.telephony.chat_group"].sudo().search([]).mapped("number"))
        reserved |= set(self.env["pbx.telephony.conference"].sudo().search([]).mapped("number"))
        reserved |= {(t.pbx_queue_extension or "").strip() for t in self.env["crm.team"].sudo().search(
            [("pbx_queue_extension", "!=", False)])}
        lines = []
        for ext in exts.sorted("number"):
            number = ext.number
            owners = person._pbx_owners(ext)
            if owners:
                lines.append(_("%(n)s is still used by %(who)s: left as it is.", n=number,
                               who=", ".join(owners.mapped("name"))))
                continue
            if ext.kind not in PBX_KINDS:
                lines.append(_("%(n)s is not a FreePBX extension (%(kind)s): nothing to disable.",
                               n=number, kind=dict(ext._fields["kind"].selection).get(ext.kind)))
                continue
            if number in reserved:
                lines.append(_("%s is a group / conference / queue number: left as it is.", number))
                continue
            users = Users.search([("share", "=", False), ("id", "!=", person.user_id.id or 0), "|",
                                  ("pbx_extension", "=", number), ("voip_username", "=", number)])
            devices = Device.search([("extension", "=", number), ("person_id", "!=", person.id)])
            others = users | devices.user_id
            if others:
                lines.append(_("%(n)s is still used by %(who)s (Odoo user / device): left as it is.",
                               n=number, who=", ".join(others.mapped("name"))))
                continue
            if not ext.active or not ext.pbx_enabled:
                lines.append(_("%s: already disabled.", number))
                continue
            ext.with_context(pbx_no_user_sync=True).write({"pbx_enabled": False})
            Audit._pbx_log("update", _("Disabled: no longer used by Phone User %s", person.name),
                            extension=ext)
            disabled |= ext
            lines.append(_("%s: disabled on FreePBX (nobody else uses it; the number stays "
                           "reserved, Enable on the extension brings it back).", number))
        person.message_post(body=Markup("<p>%s</p><ul>%s</ul>") % (
            _("No longer used by %(name)s: %(numbers)s.", name=person.name,
              numbers=", ".join(sorted(exts.mapped("number")))),
            Markup("").join(Markup("<li>%s</li>") % line for line in lines)))
        return disabled

    def _pbx_set_ext_owner(self, ext, newly=False):
        """One active owner: the extension is theirs (user or person, name,
        category). Several: a shared desk without a single owner. None: the
        number stays, without this person on it."""
        self.ensure_one()
        owners = self._pbx_owners(ext)
        vals = {}
        if len(owners) == 1:
            owner = owners
            slot = next((s for s, _l in SLOTS if owner._pbx_slot_ext(s) == ext
                         and not (s == "linphone" and owner.linphone_same_as_voip)), "voip")
            vals = {
                "user_id": owner.user_id.id or False,
                "person_name": False if owner.user_id else owner.name,
                "person_email": False if owner.user_id else owner.email,
                "person_mobile": False if owner.user_id else owner.mobile,
            }
            if owner.category_id:
                vals["category_id"] = owner.category_id.id
            name = owner._pbx_ext_name(slot, ext.number)
            # a desk named for several people ("Grace & Erin & Fiona") keeps
            # its name while only one of them is in Odoo yet
            norm = _norm_name(ext.name)
            shared_name = "&" in norm or " and " in f" {norm} "
            if name != ext.name and not shared_name:
                vals["name"] = name
            if newly and not ext.pbx_enabled:
                vals["pbx_enabled"] = True
        elif len(owners) > 1:
            vals = {"user_id": False, "person_name": False, "person_email": False,
                    "person_mobile": False}
        else:
            if ext.user_id and ext.user_id == self.user_id or \
                    (not ext.user_id and ext.person_name and ext.person_name == self.name):
                vals = {"user_id": False, "person_name": False, "person_email": False,
                        "person_mobile": False}
        vals = {k: v for k, v in vals.items() if (ext[k].id if isinstance(ext[k], models.BaseModel)
                                                  else ext[k]) != v}
        if vals:
            ext.with_context(pbx_no_user_sync=True).write(vals)
        return ext

    def _pbx_sync_devices(self):
        """One device per ringing ID for an Odoo user (routing is per user)."""
        self.ensure_one()
        person = self.sudo()
        Device = self.env["pbx.telephony.device"].sudo().with_context(active_test=False)
        user = person.user_id if person.active else self.env["res.users"]
        for slot, _label in SLOTS:
            mine = Device.search([("person_id", "=", person.id), ("person_slot", "=", slot)])
            number = person._pbx_slot_number(slot)
            if slot == "linphone" and person.linphone_same_as_voip:
                number = ""  # the VoIP device rings every registration of that number
            kind = DEVICE_KIND.get(slot) or ("analog" if person.analog_type == "matrix" else "fxs")
            ring = person[f"ring_{slot}"]
            keep = Device
            if user and number:
                keep = mine.filtered(lambda d: d.extension == number and d.kind == kind
                                     and d.user_id == user)[:1]
                if not keep:
                    keep = Device.search([("extension", "=", number), ("kind", "=", kind),
                                          ("user_id", "=", user.id)], limit=1)
                # a phone that does not ring gets no NEW device (its calls are
                # still attributed through the PBX Extension / browser login,
                # as before 18.0.4); an existing one is kept, silent. The
                # click-to-call phone always needs its device.
                c2c = person.c2c_slot
                if c2c == "linphone" and person.linphone_same_as_voip:
                    c2c = "voip"
                need = ring or c2c == slot
                if keep and not keep.active and not need:
                    keep = Device  # an archived silent device stays archived
                if keep or need:
                    vals = {"ring_inbound": ring, "active": True, "person_id": person.id,
                            "person_slot": slot}
                    if keep:
                        vals = {k: v for k, v in vals.items()
                                if (keep[k].id if isinstance(keep[k], models.BaseModel) else keep[k]) != v}
                        if vals:
                            keep.write(vals)
                    else:
                        keep = Device.create(dict(vals, user_id=user.id, kind=kind, extension=number,
                                                  sequence=DEVICE_SEQUENCE[slot]))
            stale = (mine - keep).filtered("active")
            if stale:
                stale.write({"active": False})
            (mine - keep).filtered("person_slot").write({"person_slot": False})

    def _pbx_slot_device(self, slot):
        self.ensure_one()
        if slot == "linphone" and self.linphone_same_as_voip:
            slot = "voip"
        return self.env["pbx.telephony.device"].sudo().search(
            [("person_id", "=", self.id), ("person_slot", "=", slot)], limit=1)

    def _pbx_sync_user_fields(self, old_numbers):
        self.ensure_one()
        person = self.sudo()
        user = person.user_id.sudo()
        if not person.active:
            return
        vals = {}
        numbers = set(person._pbx_numbers().values())
        desired = (person.voip_number or (not person.linphone_same_as_voip and person.linphone_number)
                   or (person.analog_type == "fxs" and person.analog_number) or "")
        current = (user.pbx_extension or "").strip()
        if desired:
            if current != desired:
                vals["pbx_extension"] = desired
        elif current and current not in numbers and current in set(old_numbers.values()):
            vals["pbx_extension"] = False
        old_odoo = old_numbers.get("odoo")
        if not person.odoo_number and old_odoo and user.voip_username == old_odoo:
            vals.update(voip_username=False, voip_password=False)
        primary = person._pbx_slot_device(person.primary_slot) if person.primary_slot else False
        if primary and primary.ring_inbound and user.pbx_primary_device_id != primary:
            vals["pbx_primary_device_id"] = primary.id
        elif not person.primary_slot and user.pbx_primary_device_id.person_id == person:
            vals["pbx_primary_device_id"] = False
        c2c = person._pbx_slot_device(person.c2c_slot) if person.c2c_slot else False
        if c2c and c2c.kind != "browser" and user.pbx_c2c_device_id != c2c:
            vals["pbx_c2c_device_id"] = c2c.id
        elif not person.c2c_slot and user.pbx_c2c_device_id.person_id == person:
            vals["pbx_c2c_device_id"] = False
        if vals:
            user.write(vals)
        if person.odoo_ext_id and len(person._pbx_owners(person.odoo_ext_id)) == 1:
            person.odoo_ext_id._pbx_sync_user(user)

    def _pbx_release_user(self, user, old_numbers):
        """The person no longer is ``user``: clear what pointed at the person."""
        user = user.sudo()
        numbers = set(old_numbers.values())
        vals = {}
        if user.pbx_extension and user.pbx_extension in numbers:
            vals["pbx_extension"] = False
        if user.voip_username and user.voip_username == old_numbers.get("odoo"):
            vals.update(voip_username=False, voip_password=False)
        if user.pbx_primary_device_id.person_id == self:
            vals["pbx_primary_device_id"] = False
        if user.pbx_c2c_device_id.person_id == self:
            vals["pbx_c2c_device_id"] = False
        if vals:
            user.write(vals)

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def _pbx_ctx_ext(self):
        self.ensure_one()
        slot = self.env.context.get("pbx_slot")
        if slot not in SLOT_LABELS:
            raise UserError(_("Which phone?"))
        ext = self._pbx_slot_ext(slot)
        if not ext:
            raise UserError(_("%(name)s has no %(slot)s.", name=self.name, slot=SLOT_LABELS[slot]))
        return ext

    def action_pbx_show_password(self):
        return self._pbx_ctx_ext().action_pbx_show_password()

    def action_pbx_reset_password(self):
        ext = self._pbx_ctx_ext()
        if len(self._pbx_owners(ext)) > 1:
            raise UserError(_("%s is a shared desk: every phone on it would need the new password. "
                              "Reset it under System > Extensions if that is really wanted.", ext.number))
        return ext.action_pbx_reset_password()

    def action_pbx_linphone_setup(self):
        self.ensure_one()
        ext = self._pbx_slot_ext("linphone")
        if not ext:
            raise UserError(_("%s has no Linphone ID.", self.name))
        return ext.action_pbx_linphone_setup()

    def action_pbx_push(self):
        Ext = self.env["pbx.telephony.extension"]
        Ext._pbx_check_manager()
        exts = self._pbx_extensions().filtered(
            lambda e: e.kind in PBX_KINDS and e.pbx_state in ("draft", "pending", "error"))
        if not exts:
            return Ext._pbx_notify(_("Nothing to push."), "success")
        return exts.action_pbx_push()

    def action_pbx_leaver(self):
        self.ensure_one()
        own = self._pbx_extensions().filtered(lambda e: len(self._pbx_owners(e)) == 1)
        action = self.env["pbx.telephony.leaver.wizard"]._pbx_open(user=self.user_id, extensions=own)
        action["context"] = dict(action["context"], default_person_id=self.id)
        return action

    def action_pbx_rebuild(self):
        """Phone Users list button: create missing Phone Users from the
        extensions, users and devices (same as the first install)."""
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        report = self._pbx_build_from_existing()
        return self.env["pbx.telephony.extension"]._pbx_notify(
            "\n".join(report["lines"][:30]) or _("Nothing new."), "info", sticky=True)

    # ------------------------------------------------------------------
    # phone widget directory (every FreePBX number, for everyone)
    # ------------------------------------------------------------------
    @api.model
    def _pbx_directory(self):
        """Every number a colleague can dial from the Odoo phone: people
        (their VoIP / Linphone / Odoo / analog IDs), shared desks, other
        extensions, team queues and conference rooms. Names and numbers only
        (no mobiles, no passwords). Runs as superuser for any internal user."""
        Ext = self.env["pbx.telephony.extension"].sudo()
        kinds = dict(Ext._fields["kind"].selection)
        labels = {"desk": _("Desk"), "softphone": _("Linphone"), "browser": _("Odoo phone"),
                  "analog": _("Analog"), "fxs": _("Analog"), "virtual": _("Service")}
        persons = self.sudo().search([])
        by_ext = {}
        for person in persons:
            for slot, _l in SLOTS:
                ext = person._pbx_slot_ext(slot)
                if ext:
                    by_ext.setdefault(ext.id, []).append(person)
        out, seen = [], set()
        # an Odoo phone of someone with a desk number is not listed
        seen |= set(self._pbx_hidden_numbers())
        for ext in Ext.search([("pbx_enabled", "=", True)], order="number"):
            if ext.number in seen:
                continue
            seen.add(ext.number)
            people = list(dict.fromkeys(by_ext.get(ext.id, [])))
            if len(people) > 1:
                name, label = ext.name, _("Shared desk")
            elif people:
                name, label = people[0].name, labels.get(ext.kind, kinds.get(ext.kind))
            else:
                name, label = ext.assigned_to or ext.name, labels.get(ext.kind, kinds.get(ext.kind))
            out.append({"number": ext.number, "name": name or ext.number, "label": label,
                        "kind": ext.kind, "status": ext.online_status if ext.kind in PBX_KINDS else "unknown",
                        "people": ", ".join(p.name for p in people) if len(people) > 1 else ""})
        for team in self.env["crm.team"].sudo().search([("pbx_queue_extension", "!=", False)]):
            number = (team.pbx_queue_extension or "").strip()
            if number and number not in seen:
                seen.add(number)
                out.append({"number": number, "name": team.name, "label": _("Team"), "kind": "team",
                            "status": "unknown", "people": ""})
        for room in self.env["pbx.telephony.conference"].sudo().search([]):
            number = (room.number or "").strip()
            if number and number not in seen:
                seen.add(number)
                out.append({"number": number, "name": room.name, "label": _("Conference"),
                            "kind": "conference", "status": "unknown", "people": ""})
        out.sort(key=lambda r: ((r["name"] or "").lower(), r["number"]))
        return out

    # ------------------------------------------------------------------
    # building Phone Users from existing data
    # ------------------------------------------------------------------
    @api.model
    def _pbx_build_from_existing(self):
        """Create the Phone Users from extensions, users and devices, without
        changing routing: existing devices are only linked to their person
        and ID (never added, changed or removed); an ID without a device is
        "Ring on incoming" off. No extension is renamed or pushed, no user
        field is written. Idempotent: people who already
        exist are only completed (empty IDs filled), never duplicated.
        Returns {"created": persons, "updated": persons, "lines": [...]}."""
        Person = self.sudo().with_context(active_test=False, pbx_no_sync=True,
                                          tracking_disable=True, mail_create_nolog=True)
        Ext = self.env["pbx.telephony.extension"].sudo().with_context(active_test=False)
        Device = self.env["pbx.telephony.device"].sudo().with_context(active_test=False)
        exts = {e.number: e for e in Ext.search([])}
        lines = []
        created = Person.browse()
        updated = Person.browse()
        evidence = {}  # person id -> [where each ID came from]

        # who holds which number already: {number: [(person id, slot)]}
        taken = {}

        def take(person, slot, number):
            taken.setdefault(number, []).append((person.id if person else 0, slot))

        def conflict(person_id, slot, number):
            """Only a desk (VoIP) or an analog port may be shared, in the same role."""
            for pid, oslot in taken.get(number, []):
                if pid == person_id:
                    continue
                if not (slot == oslot and slot in ("voip", "analog")):
                    return True
            return False

        for p in Person.search([("active", "=", True)]):
            for slot, number in p._pbx_numbers().items():
                if not (slot == "linphone" and p.linphone_same_as_voip):
                    take(p, slot, number)

        dev_slot = {"desk": "voip", "app": "linphone", "browser": "odoo", "analog": "analog",
                    "fxs": "analog"}
        ext_slot = {"desk": "voip", "softphone": "linphone", "browser": "odoo", "analog": "analog",
                    "fxs": "analog"}

        def classify(number, user):
            """(slot, analog type) of a user's PBX Extension: their device
            with that number first (what routing uses), then the extension
            type, then the 99xxx rule; else a desk."""
            dev = Device.search([("extension", "=", number), ("active", "=", True),
                                 ("user_id", "=", user.id)], limit=1)
            if dev:
                return dev_slot[dev.kind], "fxs" if dev.kind == "fxs" else "matrix"
            ext = exts.get(number)
            if ext and ext.kind in ext_slot:
                return ext_slot[ext.kind], "fxs" if ext.kind == "fxs" else "matrix"
            if re.match(r"^99\d{3,4}$", number):
                return "odoo", "matrix"
            return "voip", "matrix"

        # 1. Odoo users with a phone (PBX Extension, browser login, devices, extensions)
        users = self.env["res.users"].sudo().search([("share", "=", False)], order="name, id")
        dev_users = set(Device.search([("active", "=", True)]).user_id.ids)
        ext_users = set(Ext.search([("user_id", "!=", False), ("active", "=", True)]).user_id.ids)
        for user in users:
            desk = (user.pbx_extension or "").strip()
            login = (user.voip_username or "").strip()
            if not (desk or login or user.id in dev_users or user.id in ext_users):
                continue
            cands = []  # (slot, number, analog type, where it came from)
            if NUM_RX.match(desk):
                slot, atype = classify(desk, user)
                cands.append((slot, desk, atype, _("PBX Extension")))
            if NUM_RX.match(login):
                cands.append(("odoo", login, "matrix", _("browser login")))
            for dev in Device.search([("user_id", "=", user.id), ("active", "=", True)],
                                     order="sequence, id"):
                cands.append((dev_slot[dev.kind], dev.extension,
                              "fxs" if dev.kind == "fxs" else "matrix", _("device %s", dev.name)))
            for ext in Ext.search([("user_id", "=", user.id), ("active", "=", True)], order="number"):
                if ext.kind in ext_slot:
                    cands.append((ext_slot[ext.kind], ext.number,
                                  "fxs" if ext.kind == "fxs" else "matrix", _("extension")))
            person = Person.search([("user_id", "=", user.id)], limit=1)
            picked = dict(person._pbx_numbers()) if person else {}
            same = bool(person.linphone_same_as_voip)
            vals, src, extras = {}, [], []
            for slot, number, atype, source in cands:
                if number in picked.values():
                    if slot == "linphone" and picked.get("voip") == number and "linphone" not in picked:
                        vals["linphone_same_as_voip"] = same = True
                        picked["linphone"] = number
                        src.append(_("Linphone on the VoIP number (%s)", source))
                    continue
                if slot in picked:
                    extras.append(f"{SLOT_LABELS[slot]} {number} ({source})")
                    continue
                if conflict(person.id or -user.id, slot, number):
                    extras.append(_("%(slot)s %(n)s (%(src)s): already someone else's",
                                    slot=SLOT_LABELS[slot], n=number, src=source))
                    continue
                picked[slot] = number
                vals[f"{slot}_number"] = number
                if slot == "analog":
                    vals["analog_type"] = atype
                src.append(f"{SLOT_LABELS[slot]} {number} ({source})")
            if not vals and person:
                continue
            # ring flags from the existing devices (no device = silent, so a
            # user who rang through FreePBX Follow Me still does)
            for slot in ("analog", "voip", "linphone", "odoo"):
                number = vals.get(f"{slot}_number")
                if not number:
                    continue
                kind = DEVICE_KIND.get(slot) or ("fxs" if vals.get("analog_type") == "fxs" else "analog")
                dev = Device.search([("user_id", "=", user.id), ("extension", "=", number),
                                     ("kind", "=", kind), ("active", "=", True)], limit=1)
                vals[f"ring_{slot}"] = bool(dev.ring_inbound)
            if person:
                person.write(vals)
                updated |= person
            else:
                person = Person.create(dict(vals, user_id=user.id, name=user.name))
                created |= person
            for slot, number in person._pbx_numbers().items():
                if not (slot == "linphone" and person.linphone_same_as_voip) and \
                        (person.id, slot) not in taken.get(number, []):
                    take(person, slot, number)
            if extras:
                src.append(_("not used as an ID: %s", ", ".join(extras)))
            evidence[person.id] = evidence.get(person.id, []) + src

        # 2. extensions without an Odoo user: people without an Odoo login
        user_names = {}
        for u in users:
            user_names.setdefault(_norm_name(u.name), u)
        groups = {}
        for number, ext in sorted(exts.items()):
            if number in taken or ext.user_id or not ext.active or ext.kind == "virtual":
                continue
            if ext.kind == "browser":
                lines.append(_("Odoo phone %(n)s %(name)s has no Odoo user: not a Phone User.",
                               n=number, name=ext.name))
                continue
            label = ext.person_name or re.sub(r"\((odoo|linphone)\)", "", ext.name or "",
                                              flags=re.IGNORECASE).strip()
            norm = _norm_name(label)
            if not norm:
                continue
            if "&" in norm or " and " in f" {norm} ":
                lines.append(_("Shared desk %(n)s %(name)s: nobody uses it in Odoo yet (set it as "
                               "VoIP phone of each person who uses it).", n=number, name=ext.name))
                continue
            if norm in user_names:
                lines.append(_("%(n)s %(name)s looks like Odoo user %(user)s: not created twice; "
                               "set it on that Phone User by hand.", n=number, name=ext.name,
                               user=user_names[norm].name))
                continue
            groups.setdefault(norm, (label, []))[1].append(ext)
        for norm, (label, group) in groups.items():
            person = Person.search([("user_id", "=", False)]).filtered(
                lambda p, n=norm: _norm_name(p.name) == n)[:1]
            have = dict(person._pbx_numbers()) if person else {}
            vals, src = {}, []
            for ext in group:
                slot = ext_slot.get(ext.kind)
                if not slot or slot == "odoo" or slot in have or conflict(person.id or 0, slot, ext.number):
                    continue
                have[slot] = ext.number
                vals[f"{slot}_number"] = ext.number
                if slot == "analog":
                    vals["analog_type"] = "fxs" if ext.kind == "fxs" else "matrix"
                src.append(_("%(slot)s %(n)s (extension without Odoo user)", slot=SLOT_LABELS[slot],
                             n=ext.number))
            if not vals:
                continue
            if person:
                person.write(vals)
                updated |= person
            else:
                first = group[0]
                person = Person.create(dict(vals, name=label, email=first.person_email or False,
                                            mobile=first.person_mobile or False,
                                            category_id=first.category_id.id or False))
                created |= person
            for slot, number in person._pbx_numbers().items():
                take(person, slot, number)
            evidence[person.id] = evidence.get(person.id, []) + src

        # 3. link the extensions and the devices (no renames, no pushes)
        for person in created | updated:
            link = {}
            category = person.category_id
            for slot, _l in SLOTS:
                number = person._pbx_slot_number(slot)
                if not number or (slot == "linphone" and person.linphone_same_as_voip):
                    continue
                ext = exts.get(number)
                if not ext:
                    kind = person._pbx_wanted_kind(slot)
                    ext = Ext.with_context(pbx_no_user_sync=True, pbx_from_pbx=True,
                                           tracking_disable=True, mail_create_nolog=True).create({
                        "number": number, "kind": kind,
                        "name": person._pbx_ext_name(slot, number),
                        "max_contacts": 1 if kind == "browser" else 3,
                        "pbx_state": "draft" if kind in PBX_KINDS else "unmanaged",
                        "notes": _("Created by the Phone Users upgrade for %s. Run Sync "
                                   "from FreePBX to fill in FreePBX's values.", person.name),
                    })
                    exts[number] = ext
                link[f"{slot}_ext_id"] = ext.id
                category = category or ext.category_id
            if person.linphone_same_as_voip:
                link["linphone_ext_id"] = link.get("voip_ext_id") or person.voip_ext_id.id or False
            if category and not person.category_id:
                link["category_id"] = category.id
            person.write(link)
        for person in created | updated:
            person._pbx_link_devices_on_upgrade()

        # 4. report
        for person in created:
            text = "; ".join(evidence.get(person.id, []))
            lines.insert(0, _("New Phone User %(name)s: %(ids)s%(src)s", name=person.name,
                              ids=person._pbx_ids_text(), src=f" [{text}]" if text else ""))
            person.message_post(body=Markup("<p>%s</p><p>%s</p>") % (
                _("Created by the Phone Users upgrade: %s", person._pbx_ids_text()),
                _("From: %s", text or "-")))
        for person in updated - created:
            lines.insert(0, _("Phone User %(name)s completed: %(ids)s", name=person.name,
                              ids=person._pbx_ids_text()))
            person.message_post(body=escape(_("Completed from the existing extensions/devices: %s",
                                              person._pbx_ids_text())))
        summary = _("Phone Users: %(c)s created, %(u)s completed.", c=len(created),
                    u=len(updated - created))
        lines.insert(0, summary)
        for line in lines:
            _logger.info("pbx_telephony phone users: %s", line)
        if created or updated:
            self.env["pbx.telephony.audit"]._pbx_log("sync", summary, new="; ".join(lines[1:])[:250])
        return {"created": created, "updated": updated - created, "lines": lines}

    def _pbx_ids_text(self):
        self.ensure_one()
        parts = []
        for slot, label in SLOTS:
            number = self._pbx_slot_number(slot)
            if not number:
                continue
            if slot == "linphone" and self.linphone_same_as_voip:
                parts.append(_("Linphone = VoIP"))
                continue
            ring = "" if self[f"ring_{slot}"] else _(" (silent)")
            parts.append(f"{label} {number}{ring}")
        return ", ".join(parts) or _("no phone")

    def _pbx_link_devices_on_upgrade(self):
        """Mark the user's existing devices with the ID they belong to. No
        device is added, changed or removed: ringing, primary,
        click-to-call and call attribution stay exactly as they were."""
        self.ensure_one()
        person = self.sudo()
        user = person.user_id
        if not user or not person.active:
            return
        Device = self.env["pbx.telephony.device"].sudo().with_context(active_test=False)
        for slot, _l in SLOTS:
            number = person._pbx_slot_number(slot)
            if not number or (slot == "linphone" and person.linphone_same_as_voip):
                continue
            kind = DEVICE_KIND.get(slot) or ("analog" if person.analog_type == "matrix" else "fxs")
            dev = Device.search([("user_id", "=", user.id), ("extension", "=", number),
                                 ("kind", "=", kind), ("active", "=", True)], limit=1)
            if dev:
                if dev.person_id != person or dev.person_slot != slot:
                    dev.write({"person_id": person.id, "person_slot": slot})
                if dev.ring_inbound != person[f"ring_{slot}"]:
                    person.write({f"ring_{slot}": dev.ring_inbound})
        prim = user.pbx_primary_device_id
        c2c = user.pbx_c2c_device_id
        vals = {}
        if prim.person_id == person and prim.person_slot and person.primary_slot != prim.person_slot:
            vals["primary_slot"] = prim.person_slot
        if c2c.person_id == person and c2c.person_slot and c2c.person_slot != "odoo" \
                and person.c2c_slot != c2c.person_slot:
            vals["c2c_slot"] = c2c.person_slot
        if vals:
            person.write(vals)
