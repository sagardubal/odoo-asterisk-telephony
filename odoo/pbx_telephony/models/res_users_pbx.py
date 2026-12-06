# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import re
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from ..tools.phone import dial_number, forward_number, is_e164, normalize_phone

def _sip_lib_present():
    """static/lib/sip.js is shipped? (a deploy once dropped it: 'SIP is not defined')."""
    import os

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.isfile(os.path.join(here, "static", "lib", "sip.js"))


PBX_SELF_FIELDS = [
    "pbx_forward_to_mobile",
    "pbx_forward_mobile",
    "pbx_default_did_id",
    "pbx_sip_chat",
    "pbx_directory_show_mobile",
]


class ResUsers(models.Model):
    _inherit = "res.users"

    pbx_extension = fields.Char(
        "PBX Extension",
        help="FreePBX extension that rings this user. Empty = use the VoIP "
        "username.",
        copy=False,
    )
    pbx_forward_to_mobile = fields.Boolean(
        "Forward to my mobile",
        help="If I do not answer within the ring time, forward the call to my "
        "Work Mobile. Off = overflow to my team queue.",
    )
    # Forwarding number = the user's employee "Work Mobile"
    # (hr.employee.mobile_phone). Only the user and telephony managers get a
    # value; everyone else reads False.
    pbx_forward_mobile = fields.Char(
        "Forwarding Mobile",
        compute="_compute_pbx_forward_mobile",
        inverse="_inverse_pbx_forward_mobile",
        help="Your employee Work Mobile. Calls you do not answer are forwarded "
        "here when 'Forward to my mobile' is on. Must be a valid international number (the administrator may restrict it).",
    )
    pbx_forward_mobile_valid = fields.Boolean(
        "Valid Forwarding Mobile", compute="_compute_pbx_forward_mobile"
    )
    pbx_forward_mobile_shared = fields.Boolean(
        "Shared Forwarding Number",
        compute="_compute_pbx_forward_mobile_shared",
        search="_search_pbx_forward_mobile_shared",
        groups="pbx_telephony.group_manager",
        help="The same Work Mobile is set on more than one active user: "
        "forwarded calls for all of them ring the same phone.",
    )
    pbx_forward_mobile_shared_count = fields.Integer(
        "Users Sharing Number",
        compute="_compute_pbx_forward_mobile_shared",
        groups="pbx_telephony.group_manager",
    )
    pbx_did_pool_ids = fields.Many2many(
        "pbx.telephony.did",
        "pbx_telephony_did_pool_rel",
        "user_id",
        "did_id",
        string="Caller-ID Pool",
        copy=False,
    )
    pbx_default_did_id = fields.Many2one(
        "pbx.telephony.did",
        "Default Caller ID",
        copy=False,
        domain="[('id', 'in', pbx_did_pool_ids), ('state', '=', 'active')]",
    )
    pbx_outbound_did_id = fields.Many2one(
        "pbx.telephony.did",
        "Next Call Caller ID",
        copy=False,
        help="Chosen in the phone menu for the NEXT outbound call only; the "
        "PBX consumes it and the user is back on the default caller ID.",
    )
    pbx_sip_chat = fields.Boolean(
        "Chats to my desk phone",
        default=True,
        help="Discuss chats with me (and my chat groups) are also sent as SIP "
        "text messages to my desk phone / Linphone.",
    )
    pbx_directory_show_mobile = fields.Boolean(
        "Mobile in phone directory",
        help="Publish my Work Mobile in the company phone directory (LDAP). "
        "Off by default.",
    )
    pbx_device_ids = fields.One2many(
        "pbx.telephony.device", "user_id", string="Phone Devices",
        help="Devices rung for this user's calls. Empty = ring the PBX Extension "
        "through FreePBX Follow Me (old behaviour).",
    )
    pbx_call_using = fields.Selection(
        [("browser", "Odoo browser phone"), ("desk", "Desk phone (click-to-call)")],
        "Call using",
        default="browser",
        help="Clicking a number in Odoo either dials from the browser phone, or "
        "rings the desk device first and then calls the customer.",
    )
    pbx_c2c_device_id = fields.Many2one(
        "pbx.telephony.device", "Click-to-call Device",
        domain="[('user_id', '=', id), ('kind', '!=', 'browser')]",
        help="Device rung first for click-to-call. Must be set explicitly; empty "
        "= click-to-call is not available for this user.",
    )
    pbx_primary_device_id = fields.Many2one(
        "pbx.telephony.device", "Primary Device",
        domain="[('user_id', '=', id), ('ring_inbound', '=', True)]",
        help="Incoming calls ring this device alone first (Settings > Telephony > "
        "Primary device ring time, about 3 rings), then only the other devices. "
        "Empty = all devices ring at once.",
    )
    pbx_api_available = fields.Boolean(
        "Takes API calls",
        default=True,
        help="The telecalling app (Call API) may give this user calls, including "
        "round-robin calls for their team. Off = skipped by the API.",
    )
    pbx_extension_ids = fields.One2many(
        "pbx.telephony.extension", "user_id", string="PBX Extensions",
        groups="pbx_telephony.group_manager",
        help="Extensions managed in Telephony > Extensions that belong to this user.",
    )
    pbx_dedicated_did_ids = fields.One2many(
        "pbx.telephony.did", "user_id", string="Dedicated DIDs"
    )
    pbx_affinity_count = fields.Integer(compute="_compute_pbx_affinity_count")
    pbx_team_id = fields.Many2one(
        "crm.team",
        "Telephony Team",
        compute="_compute_pbx_team_id",
        store=True,
        index="btree_not_null",
        help="Among the user's sales teams, the one with the highest Membership "
        "Precedence (Tele before Sales); earliest membership on ties. Gives the "
        "user's overflow queue and the routing priority of their customers.",
    )

    @api.depends(
        "crm_team_member_ids.active",
        "crm_team_member_ids.crm_team_id.active",
        "crm_team_member_ids.crm_team_id.pbx_membership_precedence",
    )
    def _compute_pbx_team_id(self):
        for user in self:
            members = user.crm_team_member_ids.filtered(
                lambda m: m.active and m.crm_team_id.active
            ).sorted(lambda m: (m.create_date or fields.Datetime.now(), m.id))
            best = False
            best_key = None
            for index, member in enumerate(members):
                key = (member.crm_team_id.pbx_membership_precedence, -index)
                if best_key is None or key > best_key:
                    best, best_key = member.crm_team_id, key
            user.pbx_team_id = best

    @property
    def SELF_READABLE_FIELDS(self):
        return super().SELF_READABLE_FIELDS + PBX_SELF_FIELDS + [
            "pbx_extension",
            "pbx_forward_mobile_valid",
            "pbx_did_pool_ids",
            "pbx_outbound_did_id",
        ]

    @property
    def SELF_WRITEABLE_FIELDS(self):
        return super().SELF_WRITEABLE_FIELDS + PBX_SELF_FIELDS

    def _compute_pbx_affinity_count(self):
        data = self.env["pbx.telephony.affinity"].sudo()._read_group(
            [("user_id", "in", self.ids)], ["user_id"], ["__count"]
        )
        counts = {user.id: count for user, count in data}
        for user in self:
            user.pbx_affinity_count = counts.get(user.id, 0)

    @api.constrains("pbx_primary_device_id")
    def _check_pbx_primary_device(self):
        for user in self:
            if user.pbx_primary_device_id and user.pbx_primary_device_id.user_id != user:
                raise ValidationError(
                    _("The primary device must be one of %s's own devices.", user.name)
                )

    @api.constrains("pbx_default_did_id", "pbx_outbound_did_id", "pbx_did_pool_ids")
    def _check_pbx_did_in_pool(self):
        for user in self:
            for did in user.pbx_default_did_id | user.pbx_outbound_did_id:
                if did not in user.pbx_did_pool_ids:
                    raise ValidationError(
                        _(
                            "%(did)s is not in %(user)s's caller-ID pool.",
                            did=did.display_name,
                            user=user.name,
                        )
                    )

    # ------------------------------------------------------------------
    # forwarding mobile (hr.employee.mobile_phone)
    # ------------------------------------------------------------------
    def _pbx_can_see_private(self):
        self.ensure_one()
        env_user = self.env.user
        return (
            self.env.su
            or self.id == env_user.id
            or env_user.has_group("pbx_telephony.group_manager")
        )

    def _pbx_employee(self):
        self.ensure_one()
        user = self.sudo()
        return user.employee_id or user.employee_ids[:1]

    def _pbx_raw_forward_mobile(self):
        return self._pbx_employee().mobile_phone or ""

    @api.depends_context("uid")
    @api.depends("employee_ids.mobile_phone")
    def _compute_pbx_forward_mobile(self):
        for user in self:
            if user._pbx_can_see_private():
                raw = user._pbx_raw_forward_mobile()
                user.pbx_forward_mobile = raw or False
                user.pbx_forward_mobile_valid = bool(forward_number(raw, self.env))
            else:
                user.pbx_forward_mobile = False
                user.pbx_forward_mobile_valid = False

    def _inverse_pbx_forward_mobile(self):
        for user in self:
            value = user.pbx_forward_mobile or False
            employee = user._pbx_employee()
            # Nothing to store: the form sends this field on every save, also
            # when creating a user who has no employee yet (value empty).
            if (value or False) == (employee.mobile_phone or False):
                continue
            if not value and not employee:
                continue
            if not (user._pbx_can_see_private()
                    or self.env.user.has_group("base.group_erp_manager")):
                raise AccessError(_("You cannot change another user's mobile."))
            if value and not forward_number(value, self.env):
                raise ValidationError(
                    _("%s is not a valid mobile number.", value)
                )
            if not employee:
                raise UserError(_(
                    "%s has no employee record to store the forwarding mobile on. "
                    "Link an employee first (Employees → the employee → HR Settings "
                    "→ Related User), or leave Forwarding Mobile empty.",
                    user.name or user.login or _("This user"),
                ))
            employee.sudo().mobile_phone = forward_number(value, self.env) if value else False

    @api.model
    def _pbx_forward_mobile_groups(self):
        """{normalised mobile: set(user ids)} over active internal users."""
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT e.user_id, e.mobile_phone
              FROM hr_employee e
              JOIN res_users u ON u.id = e.user_id AND u.active AND NOT u.share
             WHERE e.active AND COALESCE(e.mobile_phone, '') != ''
            """
        )
        groups = {}
        for user_id, raw in self.env.cr.fetchall():
            norm = forward_number(raw, self.env)
            if norm:
                groups.setdefault(norm, set()).add(user_id)
        return groups

    def _compute_pbx_forward_mobile_shared(self):
        by_user = {}
        for users in self._pbx_forward_mobile_groups().values():
            for uid in users:
                by_user[uid] = len(users)
        for user in self:
            count = by_user.get(user.id, 0)
            user.pbx_forward_mobile_shared_count = count
            user.pbx_forward_mobile_shared = count > 1

    def _search_pbx_forward_mobile_shared(self, operator, value):
        if operator not in ("=", "!="):
            raise UserError(_("Unsupported search"))
        shared = set()
        for users in self._pbx_forward_mobile_groups().values():
            if len(users) > 1:
                shared |= users
        positive = (operator == "=") == bool(value)
        return [("id", "in" if positive else "not in", list(shared))]

    def write(self, vals):
        if "pbx_default_did_id" in vals:
            old = {u.id: u.pbx_default_did_id for u in self}
        res = super().write(vals)
        if "pbx_default_did_id" in vals:
            Log = self.env["pbx.telephony.did.log"].sudo()
            for user in self:
                if old[user.id] != user.pbx_default_did_id:
                    Log.create(
                        {
                            "event": "default",
                            "did_id": user.pbx_default_did_id.id,
                            "from_did_id": old[user.id].id,
                            "reason": self.env.context.get("pbx_reason")
                            or _("Default caller ID for %s changed", user.name),
                        }
                    )
        return res

    # ------------------------------------------------------------------
    @api.model
    def _pbx_find_by_extension(self, extension):
        ext = (str(extension or "")).strip()
        if not ext:
            return self.browse()
        # explicit device list first (browser 99136 -> Alice, analog 339 -> Alice)
        user = self.env["pbx.telephony.device"]._find_user(ext)
        if user:
            return user
        # An explicit PBX extension always wins over a VoIP username that
        # happens to be the same digits.
        return self.search([("pbx_extension", "=", ext)], limit=1) or self.search(
            [("pbx_extension", "in", [False, ""]), ("voip_username", "=", ext)],
            limit=1,
        )

    def _pbx_desk_extension(self):
        """The desk extension used for SIP chat and the directory."""
        self.ensure_one()
        user = self.sudo()
        if user.pbx_extension:
            return user.pbx_extension.strip()
        name = (user.voip_username or "").strip()
        m = re.match(r"^99(\d{3})\d?$", name)
        if m:
            return m.group(1)
        return name if name.isdigit() else ""

    @api.model
    def _pbx_users_for_desk(self, ext):
        """Active internal users whose desk extension is ``ext``.

        An explicit PBX Extension always wins: users who only match through
        their VoIP username are considered only if nobody has ``ext`` set
        explicitly (otherwise an old softphone username would turn a
        personal desk into a "shared" one).
        """
        ext = (ext or "").strip()
        if not ext:
            return self.browse()
        Users = self.sudo()
        explicit = Users.search([("share", "=", False), ("pbx_extension", "=", ext)])
        if explicit:
            return explicit
        candidates = Users.search(
            [
                ("share", "=", False),
                ("pbx_extension", "in", [False, ""]),
                ("voip_username", "in", [ext] + [f"99{ext}{n}" for n in ["", *"0123456789"]]),
            ]
        )
        return candidates.filtered(lambda u: u._pbx_desk_extension() == ext)

    def _pbx_effective_outbound_did(self):
        self.ensure_one()
        pool = self.sudo().pbx_did_pool_ids.filtered("outbound_allowed")
        for did in (self.sudo().pbx_outbound_did_id, self.sudo().pbx_default_did_id):
            if did and did in pool:
                return did
        return pool[:1]

    # ------------------------------------------------------------------
    # Call API helpers (always run as superuser from the API controller)
    # ------------------------------------------------------------------
    def _pbx_api_extension(self):
        self.ensure_one()
        return (self.sudo().pbx_extension or "").strip() or self._pbx_desk_extension()

    def _pbx_api_busy(self):
        """On a call right now: a click-to-call / softphone call still ringing
        or talking, started in the last 30 minutes (older rows are stale)."""
        self.ensure_one()
        since = fields.Datetime.now() - timedelta(minutes=30)
        return bool(self.env["voip.call"].sudo().search_count(
            [("user_id", "=", self.id), ("state", "in", ["calling", "ongoing"]),
             ("create_date", ">=", since)], limit=1))

    def _pbx_api_can_use_did(self, did):
        """Same rule as pbx_switch_outbound_did: in my pool and usable."""
        self.ensure_one()
        return bool(did) and did in self.sudo().pbx_did_pool_ids and did.outbound_allowed

    def _pbx_api_set_next_did(self, did, phone=None, reason="API"):
        """Use ``did`` as caller ID for this user's next call (the call the
        API is placing). Logged like a switch from the phone menu."""
        self.ensure_one()
        user = self.sudo()
        previous = user._pbx_effective_outbound_did()
        if previous == did:
            return
        user.pbx_outbound_did_id = did if did != user.pbx_default_did_id else False
        self.env["pbx.telephony.did.log"].sudo().create(
            {
                "event": "switch",
                "user_id": user.id,
                "did_id": did.id,
                "from_did_id": previous.id,
                "reason": reason,
                "phone": normalize_phone(phone, self.env) or phone or False,
            }
        )

    # ------------------------------------------------------------------
    # RPC used by the phone menu (systray). Always acts on the caller.
    # ------------------------------------------------------------------
    @api.model
    def pbx_telephony_get_state(self):
        user = self.env.user.sudo()
        current = user._pbx_effective_outbound_did()
        person = self._pbx_my_person()
        mobile = person._pbx_ring_mobile() if person else ""
        return {
            # where my calls ring
            "ring_mode": person.ring_mode if person else False,
            "ring_modes": [list(m) for m in person._fields["ring_mode"].selection] if person else [],
            "ring_mobile": ("+%s %s xxx %s" % (mobile[:2], mobile[2:4], mobile[-3:])) if mobile else "",
            "ring_has_app": bool(person and person._pbx_ring_devices()),
            "forward_to_mobile": user.pbx_forward_to_mobile,
            "has_forward_mobile": bool(forward_number(user._pbx_raw_forward_mobile(), self.env)),
            "current_did_id": current.id or False,
            "call_using": user.pbx_call_using or "browser",
            "lib_ok": _sip_lib_present(),
            "next_call_only": bool(user.pbx_outbound_did_id),
            "default_did_id": user.pbx_default_did_id.id or False,
            "pool": [
                {
                    "id": did.id,
                    "name": did.display_name,
                    "number": did.number,
                    "state": did.state,
                    "outbound_allowed": did.outbound_allowed,
                }
                for did in user.pbx_did_pool_ids
            ],
        }

    @api.model
    def _pbx_my_person(self):
        return self.env["pbx.telephony.person"].sudo().search(
            [("user_id", "=", self.env.uid)], limit=1)

    @api.model
    def pbx_set_ring_mode(self, mode):
        """where my calls ring (phone menu)."""
        person = self._pbx_my_person()
        if not person:
            raise UserError(_("You are not set up as a Phone User yet."))
        if mode not in dict(person._fields["ring_mode"].selection):
            raise UserError(_("Unknown choice."))
        if person.ring_mode != mode:
            person.with_context(pbx_no_sync=True).write({"ring_mode": mode})
        return self.pbx_telephony_get_state()

    @api.model
    def pbx_set_forward_to_mobile(self, enabled):
        user = self.env.user
        if enabled and not forward_number(user._pbx_raw_forward_mobile(), self.env):
            raise UserError(
                _(
                    "Set a valid mobile number (Work Mobile) in My Preferences "
                    "first."
                )
            )
        user.sudo().pbx_forward_to_mobile = bool(enabled)
        return self.pbx_telephony_get_state()

    @api.model
    def pbx_switch_outbound_did(self, did_id, reason, phone=None):
        """Choose the caller ID for my NEXT call. Logged with a reason."""
        user = self.env.user.sudo()
        did = self.env["pbx.telephony.did"].sudo().browse(int(did_id)).exists()
        if not did or did not in user.pbx_did_pool_ids:
            raise UserError(_("That number is not in your caller-ID pool."))
        if not did.outbound_allowed:
            raise UserError(
                _("%s is flagged/retired and cannot be used for outbound calls.")
                % did.display_name
            )
        if not reason or not reason.strip():
            raise UserError(_("Please give a reason for switching caller ID."))
        previous = user._pbx_effective_outbound_did()
        if previous != did:
            user.pbx_outbound_did_id = did if did != user.pbx_default_did_id else False
            self.env["pbx.telephony.did.log"].sudo().create(
                {
                    "event": "switch",
                    "user_id": self.env.user.id,
                    "did_id": did.id,
                    "from_did_id": previous.id,
                    "reason": reason.strip(),
                    "phone": normalize_phone(phone, self.env) or phone or False,
                }
            )
        return self.pbx_telephony_get_state()

    def _pbx_consume_outbound_did(self):
        """Clear the one-shot next-call DID and stamp the switch log line."""
        for user in self.sudo():
            did = user.pbx_outbound_did_id
            if not did:
                continue
            user.pbx_outbound_did_id = False
            log = self.env["pbx.telephony.did.log"].sudo().search(
                [
                    ("event", "=", "switch"),
                    ("user_id", "=", user.id),
                    ("did_id", "=", did.id),
                    ("used_date", "=", False),
                ],
                order="date desc, id desc",
                limit=1,
            )
            log.used_date = fields.Datetime.now()

    # ------------------------------------------------------------------
    # click-to-call: ring my desk device first, then the customer
    # ------------------------------------------------------------------
    def _pbx_c2c_device(self):
        self.ensure_one()
        # only an explicitly chosen device (no guessing for other users)
        device = self.sudo().pbx_c2c_device_id
        return device if device.active and device.kind != "browser" else device.browse()

    @api.model
    def pbx_click_to_call(self, number):
        """Called by the phone widgets when "Call using" = desk phone."""
        if not self.env["res.company"]._pbx_telephony_on():
            return {"ok": False, "message": _("Telephony is not enabled for this company.")}
        res = self.env.user._pbx_c2c_start(number)
        res.pop("error", None)
        return res

    def _pbx_c2c_targets(self, targets, prefix):
        """Connector legs for ``targets``: pbx.telephony.device records (any
        kind, the browser phone too) or phone numbers (the agent's
        mobile, dialled out through the trunk). Unusable items are skipped."""
        legs = []
        for item in targets or []:
            if isinstance(item, models.BaseModel):
                if item._name != "pbx.telephony.device" or len(item) != 1:
                    continue
                device = item.sudo()
                dial = device.active and device._dial_string()
                if dial:
                    legs.append({"dial": dial, "label": device.name, "kind": "device"})
                continue
            phone = normalize_phone(item, self.env) if isinstance(item, str) else False
            if is_e164(phone):
                legs.append({"dial": f"Local/{dial_number(phone, self.env)}@from-internal/n",
                             "label": _("Mobile %s", phone), "kind": "mobile"})
        return legs[:4]

    def _pbx_c2c_start(self, number, call_vals=None, allow_internal=True,
                        targets=None, announce=None, did=None):
        """Click-to-call for THIS user (not necessarily the logged-in one):
        log the call and ask the connector to ring the user's click-to-call
        device, then ``number``. Used by the phone widgets (as the user) and
        by the Call API (on a sudo'ed agent record).

        ``targets``: ordered agent legs instead of the
        click-to-call device - devices and/or the agent's mobile numbers; the
        PBX skips offline devices and rings the next one. ``announce``: short
        English text the agent hears (text-to-speech) before the customer is
        dialled; the customer never hears it. ``did``: one
        pbx.telephony.did the CUSTOMER sees as caller ID on this call only
        (any active line, chosen by an admin); the agent's legs and the
        user's next-call DID are not touched.

        Returns ``{"ok", "message", "call_id"?, "error"?}``; ``error`` is a
        short code for the API. ``call_vals`` are extra voip.call values.
        """
        import requests

        self.ensure_one()
        user = self
        su = user.sudo()
        # only users of a company with Telephony switched on
        if not self.env["res.company"]._pbx_telephony_on(su.company_ids):
            return {"ok": False, "error": "telephony_disabled",
                    "message": _("Telephony is not enabled for this company.")}
        digits = re.sub(r"\D", "", str(number or ""))
        # internal extension (desk 1xx, analog 3xx, browser 99xxx(x), conference 800)
        internal = str(number or "").strip().isdigit() and 2 <= len(digits) <= 6
        if internal and allow_internal:
            phone = digits
        else:
            internal = False
            phone = normalize_phone(number, self.env)
            if not phone:
                return {"ok": False, "error": "invalid_number",
                        "message": _("%s is not a phone number.", number)}
            if not is_e164(phone):
                return {"ok": False, "error": "invalid_number",
                        "message": _("%s is not a valid international phone number.", number)}
        if did:
            did = did.sudo().exists()
            if len(did) != 1 or did._name != "pbx.telephony.did" or not did.outbound_allowed \
                    or not did.number:
                return {"ok": False, "error": "bad_did", "message": _(
                    "That caller ID line cannot be used (retired, flagged or missing).")}
        icp = self.env["ir.config_parameter"].sudo()
        prefix = icp.get_param("pbx_telephony.c2c_dial_prefix", "0")
        legs = su._pbx_c2c_targets(targets, prefix) if targets is not None else []
        if targets is not None and not legs:
            return {"ok": False, "error": "no_target", "message": _(
                "None of the phones to ring is usable (inactive device or bad number).")}
        device = su._pbx_c2c_device() if not legs else self.env["pbx.telephony.device"]
        if not legs and not device:
            return {"ok": False, "error": "agent_no_device", "message": _(
                "No click-to-call device is set for you. Ask your manager to choose "
                "one on your user (VOIP tab), or switch 'Call using' back to the "
                "browser phone.")}
        desk_ext = su.pbx_extension or su._pbx_desk_extension()
        if not desk_ext:
            return {"ok": False, "error": "agent_no_extension",
                    "message": _("You have no PBX extension.")}
        base = (icp.get_param("pbx_telephony.connector_url") or "").rstrip("/")
        secret = icp.get_param("pbx_telephony.connector_token") or ""
        if not base or not secret:
            return {"ok": False, "error": "pbx_not_configured",
                    "message": _("The PBX connector is not configured.")}
        # only a contact of the caller's own companies - another
        # company's contact on the call blanked the caller's Odoo screen
        partner = (self.env["res.partner"] if internal
                   else self.env["res.partner"].sudo()._pbx_find_by_phone(
                       phone, companies=su.company_ids))
        vals = {
            "phone_number": phone,
            "partner_id": partner.id or False,
            "type_call": "outgoing",
            "state": "calling",
            "user_id": user.id,
            "pbx_direction": "outbound",
            "pbx_source": "click_to_call",
            "pbx_c2c_status": "requested",
        }
        vals.update(call_vals or {})
        if did:
            vals["pbx_did_id"] = did.id
        call = self.env["voip.call"].sudo().create(vals)
        payload = {
            "id": call.id,
            "user_id": user.id,
            "name": su.name,
            "device": legs[0]["dial"] if legs else device._dial_string(),
            "desk_ext": desk_ext,
            "number": phone if internal else dial_number(phone, self.env),
        }
        if legs:
            mobile_timeout = int(icp.get_param("pbx_telephony.c2c_mobile_timeout", "30") or 30)
            payload["targets"] = [
                {**leg, "timeout": mobile_timeout if leg["kind"] == "mobile" else 20}
                for leg in legs
            ]
        if announce:
            payload["announce"] = str(announce)[:200]
        if did:
            payload["did"] = did.number
        try:
            resp = requests.post(f"{base}/c2c", json=payload, timeout=5,
                                 headers={"X-PBX-Connector-Token": secret})
            data = resp.json() if resp.content else {}
        except (requests.RequestException, ValueError):
            resp, data = None, {}
        if resp is None or resp.status_code != 200 or not data.get("accepted"):
            call.write({"state": "aborted", "pbx_c2c_status": "connector_error"})
            return {"ok": False, "error": "pbx_unavailable", "call_id": call.id, "message": _(
                "The PBX did not accept the call (connector unreachable or refused).")}
        return {"ok": True, "call_id": call.id, "message": _(
            "Ringing your %(device)s. Pick it up to call %(number)s.",
            device=legs[0]["label"] if legs else device.name, number=phone)}

    @api.model
    def _pbx_c2c_status(self, payload):
        """Progress from the connector: stage desk|customer, status."""
        call = self.env["voip.call"].sudo().browse(int(payload.get("id") or 0)).exists()
        if not call or call.pbx_source != "click_to_call" and not call.pbx_c2c_status:
            return {"ok": False, "error": "unknown_call"}
        stage = payload.get("stage")
        status = str(payload.get("status") or "").lower()
        messages = {
            ("desk", "answered"): (_("Desk answered, calling the customer..."), "info"),
            ("desk", "no_answer"): (_("Your desk phone did not answer."), "warning"),
            ("desk", "busy"): (_("Your desk phone is busy."), "warning"),
            ("desk", "failed"): (_("Could not ring your desk phone."), "danger"),
            ("customer", "answer"): (_("Customer answered."), "success"),
            ("customer", "noanswer"): (_("The customer did not answer."), "warning"),
            ("customer", "busy"): (_("The customer is busy."), "warning"),
        }
        text, kind = messages.get(
            (stage, status), (_("Call status: %(stage)s %(status)s", stage=stage, status=status), "info")
        )
        if stage == "desk" and status == "answered" and payload.get("target"):
            text = _("%s answered, calling the customer...", payload["target"])
        vals = {"pbx_c2c_status": f"{stage}:{status}"}
        if stage == "desk" and status == "answered" and payload.get("target"):
            vals["pbx_c2c_target"] = str(payload["target"])[:64]
        if call.state == "calling" and (stage, status) != ("desk", "answered"):
            if stage == "desk" or status != "answer":
                vals["state"] = "aborted"
        call.write(vals)
        if call.pbx_api_key_id and stage == "desk" and vals.get("state") == "aborted":
            # the agent's desk never answered: no CDR will follow, so tell the
            # API client now (customer-stage results come with the CDR)
            call._pbx_api_queue_webhook()
        call.user_id._bus_send(
            "simple_notification",
            {"title": _("Click-to-call %s", call.phone_number), "message": text, "type": kind},
        )
        return {"ok": True}

    def _voip_get_info(self):
        res = super()._voip_get_info()
        if not self.env["res.company"]._pbx_telephony_on():
            # Telephony is off for the selected companies: no PBX,
            # so the browser phone never registers and the phone icon, phone
            # menu and softphone stay hidden
            res.update({"pbx_id": False, "pbx": False, "pbx_domain": False, "pbx_ws": False,
                        "mode": "off", "pbx_username": False, "pbx_password": False,
                        "pbx": {}, "pbx_disabled": True})
            return res
        res["pbx"] = self.pbx_telephony_get_state() if self == self.env.user else {}
        return res

    def action_pbx_reassign_portfolio(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Reassign Portfolio"),
            "res_model": "pbx.telephony.reassign.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_from_user_id": self.id},
        }

    def action_pbx_create_standard_devices(self):
        """Desk X, browser 99X, analog X+200 (the numbering convention used here)."""
        Device = self.env["pbx.telephony.device"].sudo()
        for user in self:
            desk = user.pbx_extension
            if not desk or not desk.isdigit():
                continue
            wanted = [("desk", desk), ("browser", f"99{desk}"), ("analog", str(int(desk) + 200))]
            if user.voip_username and user.voip_username.isdigit() and user.voip_username != f"99{desk}":
                wanted[1] = ("browser", user.voip_username)
            if self.env.context.get("pbx_skip_analog"):
                wanted.pop()  # new users: no Matrix port (3xx) yet
            for kind, ext in wanted:
                if not Device.search_count([("extension", "=", ext), ("kind", "=", kind)]):
                    Device.create({"user_id": user.id, "kind": kind, "extension": ext})
        return True

    def action_pbx_add_device(self):
        self.ensure_one()
        return self.env["pbx.telephony.device.wizard"]._pbx_open(user=self)

    def action_pbx_leaver(self):
        self.ensure_one()
        return self.env["pbx.telephony.leaver.wizard"]._pbx_open(
            user=self, extensions=self.sudo().pbx_extension_ids)

    def action_pbx_view_affinities(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "pbx_telephony.pbx_telephony_affinity_action"
        )
        action["domain"] = [("user_id", "=", self.id)]
        action["context"] = {}
        return action
