# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import hashlib
import hmac
import json
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import requests
from markupsafe import Markup, escape

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import UserError

from ..tools.phone import normalize_phone
from .pbx_telephony_api_key import webhook_url_ok

_logger = logging.getLogger(__name__)

LINES = [
    ("plivo", "Plivo SIP"),
    ("gsm", "GSM gateway"),
    ("matrix", "Matrix analog"),
    ("internal", "Internal"),
    ("other", "Other"),
]
# Odoo phone badge: missed calls not called back from the last N days
MISSED_BADGE_DAYS = 7
# Call API webhooks: attempt n+1 is made this many minutes after attempt n.
WEBHOOK_BACKOFF_MINUTES = [1, 5, 15, 60]
WEBHOOK_MAX_ATTEMPTS = 5
API_TZ = ZoneInfo("Asia/Kolkata")
RECORDING_GROUP = "pbx_telephony.group_recording_private"
# fields whose change can change who the parties of a call are
PARTY_FIELDS = ("user_id", "phone_number", "pbx_callee", "pbx_party_numbers")
PARTY_NUM_RX = re.compile(r"^\d{2,8}$")
# a softphone / agent-leg record within this many seconds of a real
# call of the same user and number is that call's copy
LEG_WINDOW = 120
DISPOSITIONS = [
    ("answered", "Answered"),
    ("missed", "Missed / no answer"),
    ("busy", "Busy"),
    ("failed", "Failed"),
    ("voicemail", "Voicemail"),
]


class VoipCall(models.Model):
    _name = "voip.call"
    # Missed calls from unknown numbers get their call-back activity on the
    # call record itself (activities need mail.thread for notifications).
    _inherit = ["voip.call", "mail.thread", "mail.activity.mixin"]
    _order = "create_date desc, id desc"

    pbx_pbx_uniqueid = fields.Char(
        "PBX Call ID", index="btree_not_null", copy=False, readonly=True
    )
    pbx_did_id = fields.Many2one("pbx.telephony.did", "DID", index="btree_not_null")
    pbx_duration = fields.Integer("Talk Time (s)")
    pbx_source = fields.Selection(
        [
            ("softphone", "Odoo softphone"),
            ("pbx", "PBX event"),
            ("click_to_call", "Click-to-call (desk phone)"),
        ],
        default="softphone",
        string="Source",
    )

    # --- PBX / reporting fields (filled from FreePBX CDR via call_event) ---
    pbx_date = fields.Datetime(
        "Call Time", index=True, compute="_compute_pbx_date", store=True
    )
    pbx_direction = fields.Selection(
        [("inbound", "Inbound"), ("outbound", "Outbound"), ("internal", "Internal")],
        "Direction",
        index=True,
    )
    pbx_callee = fields.Char("Called Number")
    pbx_trunk = fields.Char("Trunk")
    pbx_line = fields.Selection(LINES, "Line", index=True)
    pbx_team_id = fields.Many2one("crm.team", "Team", index="btree_not_null")
    # the Phone User department of the call (dashboard grouping):
    # the agent's, else the first of our extensions on the call that belongs
    # to a Phone User. Set with "Private recording", never by hand.
    pbx_department_id = fields.Many2one(
        "hr.department", "Department", readonly=True, copy=False, index="btree_not_null",
        help="Department of the Phone User on this call: the agent's, or for desk "
        "calls the owner of our extension on the call.",
    )
    pbx_queue = fields.Char("Queue")
    pbx_ring_seconds = fields.Integer("Ring Time (s)", aggregator="avg")
    pbx_disposition = fields.Selection(DISPOSITIONS, "Disposition", index=True)
    pbx_after_hours = fields.Boolean("After Hours", index=True)
    pbx_tags = fields.Char("PBX Tags")
    # the path on FreePBX: only members of "play private recordings" (and
    # the server, through sudo) ever see it - not even Settings admins
    pbx_recording_file = fields.Char("Recording File", groups=RECORDING_GROUP)
    pbx_has_recording = fields.Boolean("Recording", readonly=True)
    # Private recordings: set by _pbx_recompute_recording_private,
    # never by hand. Default True = safe for any row it has not seen yet.
    pbx_recording_private = fields.Boolean(
        "Private Recording", default=True, readonly=True, copy=False,
        help="A party of this call (its agent, or one of our extensions on it) is a Phone User "
        "with Private recordings on, or no party is a known Phone User. Only members of "
        "'Telephony: play private recordings' can play it.",
    )
    pbx_party_numbers = fields.Char(
        "Our Extensions", readonly=True, copy=False,
        help="Our extension / device numbers seen on this call (space separated): the "
        "answering or placing extension, the device, the phones that rang, internal parties.",
    )
    # the people behind pbx_party_numbers (who the PBX rang). A
    # missed call shows to its owner and these people only, not to everyone
    # who shares the number.
    pbx_party_user_ids = fields.Many2many(
        "res.users", "voip_call_pbx_party_user_rel", "call_id", "user_id",
        "People Rung", compute="_compute_pbx_party_user_ids", store=True,
        help="The users whose phones rang for this call (from Our Extensions).")
    pbx_can_play_recording = fields.Boolean(
        "Can Play Recording", compute="_compute_pbx_can_play_recording",
        help="There is a recording and the current user may play it.",
    )
    pbx_has_voicemail = fields.Boolean(
        "Voicemail Message", readonly=True, index=True,
        help="Nobody answered and the caller left a voicemail message; "
        "Play plays the message.",
    )
    pbx_c2c_status = fields.Char("Click-to-call Progress", readonly=True)
    pbx_c2c_target = fields.Char(
        "Answered On", readonly=True,
        help="Click-to-call with several phones to ring: the one that answered.")
    pbx_lead_id = fields.Many2one("crm.lead", "Lead / Opportunity", index="btree_not_null")
    # KPI helpers: 0/100 values so pivot "average" gives a percentage.
    pbx_answered_pct = fields.Float(
        "Answered %", compute="_compute_pbx_kpi", store=True, aggregator="avg"
    )
    pbx_is_missed = fields.Integer(
        "Missed (count)", compute="_compute_pbx_kpi", store=True, aggregator="sum"
    )
    # one real call can leave two records. A click-to-call rings the
    # agent's Odoo phone first (the browser softphone logs that leg as an
    # "incoming" call from the customer's number), and a call dialled in the
    # Odoo phone is logged by the softphone AND by the PBX. The softphone /
    # agent-leg copy is flagged here and left out of every count.
    pbx_is_leg = fields.Boolean(
        "Agent leg / duplicate", readonly=True, copy=False, index=True,
        help="Not a call of its own: the agent's side of a click-to-call, or the "
        "Odoo phone's copy of a call the PBX also logged. Left out of dashboards "
        "and missed-call counts.")
    pbx_leg_of_id = fields.Many2one("voip.call", "Leg Of", readonly=True, copy=False,
                                     index="btree_not_null")
    # Call-back tracking for missed inbound calls
    pbx_callback_call_id = fields.Many2one("voip.call", "Called Back By", readonly=True)
    pbx_callback_minutes = fields.Integer(
        "Call-back Delay (min)", readonly=True, aggregator="avg"
    )
    pbx_called_back = fields.Boolean(
        "Called Back In Time",
        readonly=True,
        index=True,
        help="A later outbound call (any result) or answered inbound call with "
        "this number within the configured call-back window.",
    )
    pbx_callback_1h_pct = fields.Float(
        "Call-back < 1 h %", readonly=True, aggregator="avg"
    )
    pbx_callback_same_day_pct = fields.Float(
        "Call-back same day %", readonly=True, aggregator="avg"
    )

    # --- Call API (telecalling app) ---
    pbx_api_key_id = fields.Many2one(
        "pbx.telephony.api_key", "API Key", index="btree_not_null", readonly=True,
        ondelete="set null", groups="pbx_telephony.group_manager",
    )
    pbx_api_reference = fields.Char("API Reference", index="btree_not_null", readonly=True)
    pbx_api_metadata = fields.Text("API Metadata", readonly=True,
                                    help="JSON object sent by the app; returned unchanged.")
    pbx_api_callback_url = fields.Char(
        "Webhook URL", readonly=True, groups="pbx_telephony.group_manager"
    )
    pbx_webhook_state = fields.Selection(
        [("pending", "Pending"), ("sent", "Sent"), ("failed", "Failed")],
        "Webhook", readonly=True, index="btree_not_null", copy=False,
        groups="pbx_telephony.group_manager",
    )
    pbx_webhook_attempts = fields.Integer(
        "Webhook Attempts", readonly=True, copy=False, groups="pbx_telephony.group_manager"
    )
    pbx_webhook_next_at = fields.Datetime(
        "Next Webhook Attempt", readonly=True, copy=False,
        groups="pbx_telephony.group_manager",
    )
    pbx_webhook_error = fields.Char(
        "Last Webhook Error", readonly=True, copy=False,
        groups="pbx_telephony.group_manager",
    )

    _sql_constraints = [
        (
            "pbx_pbx_uniqueid_uniq",
            "unique(pbx_pbx_uniqueid)",
            "This PBX call was already recorded.",
        ),
    ]

    @api.depends("start_date", "end_date", "create_date")
    def _compute_pbx_date(self):
        for call in self:
            call.pbx_date = (
                call.start_date or call.end_date or call.create_date or fields.Datetime.now()
            )

    def init(self):
        # the call-back lookup and the parties search match on
        # phone_number for every call event; the dashboards, timeline and
        # telecaller board all read "real calls in a date range".
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS voip_call_pbx_phone_idx ON voip_call (phone_number)")
        self.env.cr.execute(
            """CREATE INDEX IF NOT EXISTS voip_call_pbx_real_date_idx ON voip_call (pbx_date)
                WHERE (pbx_is_leg IS NULL OR pbx_is_leg = false)""")  # = Odoo's ("pbx_is_leg", "=", False)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get("pbx_direction"):
                vals["pbx_direction"] = (
                    "inbound" if vals.get("type_call") == "incoming" else "outbound"
                )
        calls = super().create(vals_list)
        calls._pbx_recompute_recording_private()
        calls._pbx_mark_legs()
        return calls

    # ------------------------------------------------------------------
    # agent legs / duplicates
    # ------------------------------------------------------------------
    @api.depends("pbx_party_numbers")
    def _compute_pbx_party_user_ids(self):
        Users = self.env["res.users"].sudo()
        cache = {}
        for call in self:
            users = Users.browse()
            for n in (call.pbx_party_numbers or "").split():
                if n not in cache:
                    cache[n] = Users._pbx_find_by_extension(n)
                users |= cache[n]
            call.pbx_party_user_ids = users

    @api.model
    def _pbx_leg_pairs(self, rows):
        """rows: (id, user_id, source, direction, number, epoch seconds, callee
        [, rung user ids]). Returns {leg id: real call id}. A softphone record is
        the copy of a click-to-call / PBX record of the same user and customer
        number within LEG_WINDOW seconds; a PBX "internal" record whose caller is
        that customer number is the agent leg of such a click-to-call.
        an inbound softphone record of a user the PBX rang for an
        inbound call (ring group, shared number) is a leg of that PBX call too,
        so a call a colleague answered is not a missed call on the other phones."""
        real, rung = {}, {}
        for rid, user, source, direction, num, ts, _callee, *rest in rows:
            if user and num and source in ("click_to_call", "pbx") and direction in ("outbound", "inbound"):
                real.setdefault((user, num), []).append((ts, rid))
            if num and source == "pbx" and direction == "inbound" and rest and rest[0]:
                rung.setdefault(num, []).append((ts, rid, rest[0]))
        pairs = {}
        for rid, user, source, direction, num, ts, callee, *_rest in rows:
            if not (user and num):
                continue
            leg = source == "softphone" or (
                source == "pbx" and direction == "internal" and callee and PARTY_NUM_RX.match(callee))
            if not leg:
                continue
            best = min(((abs(ts - t2), r2) for t2, r2 in real.get((user, num), []) if r2 != rid),
                       default=None)
            if not best and source == "softphone" and direction == "inbound":
                best = min(((abs(ts - t2), r2) for t2, r2, party in rung.get(num, [])
                            if user in party), default=None)
            if best and best[0] <= LEG_WINDOW:
                pairs[rid] = best[1]
        return pairs

    def _pbx_mark_legs(self):
        """Flag the agent legs / duplicates among these calls and their
        neighbours (same users, +- LEG_WINDOW)."""
        calls = self.sudo().filtered(lambda c: c.user_id and c.pbx_date)
        if not calls:
            return
        lo = min(calls.mapped("pbx_date")) - timedelta(seconds=LEG_WINDOW)
        hi = max(calls.mapped("pbx_date")) + timedelta(seconds=LEG_WINDOW)
        # inbound calls of other users too: the Odoo phones a ring group rang
        near = self.sudo().search([("pbx_date", ">=", lo), ("pbx_date", "<=", hi), "|",
                                   ("user_id", "in", calls.user_id.ids),
                                   ("pbx_direction", "=", "inbound")])
        rows = [(c.id, c.user_id.id, c.pbx_source, c.pbx_direction,
                 normalize_phone(c.phone_number or "", self.env), c.pbx_date.timestamp(),
                 (c.pbx_callee or "").strip(), set(c.pbx_party_user_ids.ids)) for c in near]
        pairs = self._pbx_leg_pairs(rows)
        by_real = {}
        for leg in near.browse(list(pairs)).filtered(lambda c: not c.pbx_is_leg):
            by_real.setdefault(pairs[leg.id], self.browse())
            by_real[pairs[leg.id]] |= leg
        for real_id, legs in by_real.items():
            legs.write({"pbx_is_leg": True, "pbx_leg_of_id": real_id})

    def write(self, vals):
        res = super().write(vals)
        if any(f in vals for f in PARTY_FIELDS):
            self._pbx_recompute_recording_private()
        return res

    # ------------------------------------------------------------------
    # private recordings
    # ------------------------------------------------------------------
    @api.depends("pbx_has_recording", "pbx_recording_private")
    @api.depends_context("uid")
    def _compute_pbx_can_play_recording(self):
        member = self._pbx_may_play_private()
        for call in self:
            call.pbx_can_play_recording = call.pbx_has_recording and (
                member or not call.pbx_recording_private
            )

    @api.model
    def _pbx_may_play_private(self):
        """The current user may play private recordings (group member).
        Superuser (OdooBot / __system__) too; the Call API never asks this."""
        return self.env.user.has_group(RECORDING_GROUP) or self.env.uid == SUPERUSER_ID

    def _pbx_recording_playable(self):
        """For the play routes: has a recording and the user may hear it."""
        self.ensure_one()
        call = self.sudo()
        return bool(call.pbx_has_recording) and (
            not call.pbx_recording_private or self._pbx_may_play_private()
        )

    def _pbx_recording_playable_by(self, user):
        """``user`` may play this call's recording (for links put in that
        user's activities)."""
        self.ensure_one()
        call = self.sudo()
        return bool(call.pbx_has_recording) and (
            not call.pbx_recording_private or bool(user and user.has_group(RECORDING_GROUP))
        )

    @api.model
    def _pbx_party_numbers(self, *numbers):
        """Space separated short (2-8 digit) numbers, i.e. our extensions."""
        out = []
        for num in numbers:
            for n in num if isinstance(num, (list, tuple)) else [num]:
                n = str(n or "").strip()
                if PARTY_NUM_RX.match(n) and n not in out:
                    out.append(n)
        return " ".join(out) or False

    @api.model
    def _pbx_privacy_maps(self):
        """(user id -> private?, number -> private?) over every Phone User,
        archived ones included (a leaver's old calls stay theirs). A number
        shared by several people (desk 117) is private if any of them is."""
        by_user, by_number = {}, {}
        self.env.cr.execute("""
            SELECT user_id, private_recordings, analog_number, voip_number,
                   CASE WHEN linphone_same_as_voip THEN voip_number ELSE linphone_number END,
                   odoo_number
              FROM pbx_telephony_person""")
        for user_id, private, *numbers in self.env.cr.fetchall():
            private = bool(private)
            if user_id:
                by_user[user_id] = by_user.get(user_id, False) or private
            for n in numbers:
                n = (n or "").strip()
                if n:
                    by_number[n] = by_number.get(n, False) or private
        return by_user, by_number

    @api.model
    def _pbx_department_maps(self):
        """(user id -> department id, number -> department id) over every
        Phone User; an active Phone User wins over an archived one."""
        by_user, by_number = {}, {}
        self.env.cr.execute("""
            SELECT user_id, department_id, analog_number, voip_number,
                   CASE WHEN linphone_same_as_voip THEN voip_number ELSE linphone_number END,
                   odoo_number
              FROM pbx_telephony_person
             WHERE department_id IS NOT NULL
             ORDER BY active DESC, id""")
        for user_id, dept, *numbers in self.env.cr.fetchall():
            if user_id:
                by_user.setdefault(user_id, dept)
            for n in numbers:
                n = (n or "").strip()
                if n:
                    by_number.setdefault(n, dept)
        return by_user, by_number

    @api.model
    def _pbx_department_of(self, maps, user_id, numbers):
        by_user, by_number = maps
        if user_id and user_id in by_user:
            return by_user[user_id]
        return next((by_number[n] for n in numbers if n in by_number), None)

    @api.model
    def _pbx_is_private(self, maps, user_id, numbers):
        """Private if any identified party is private, or no party is known."""
        by_user, by_number = maps
        flags = []
        if user_id and user_id in by_user:
            flags.append(by_user[user_id])
        flags += [by_number[n] for n in numbers if n in by_number]
        return any(flags) if flags else True

    def _pbx_recompute_recording_private(self, all_calls=False, batch=5000):
        """Recompute ``pbx_recording_private`` and ``pbx_department_id``
 of these calls (or of every call with ``all_calls``), in
        SQL batches; only changed rows are written. Used on call create /
        party change, by a Phone User's change and by the install-time
        backfill. Returns the rows whose privacy changed."""
        if not all_calls and not self.ids:
            return 0
        self.env["pbx.telephony.person"].flush_model()
        self.flush_model(list(PARTY_FIELDS) + ["pbx_recording_private", "pbx_department_id"])
        maps = self._pbx_privacy_maps()
        dept_maps = self._pbx_department_maps()
        dept_changed = False
        cr = self.env.cr
        ids = None if all_calls else sorted(self.ids)
        changed = 0
        last = 0
        while True:
            if ids is None:
                cr.execute("""
                    SELECT id, user_id, phone_number, pbx_callee, pbx_party_numbers,
                           pbx_recording_private, pbx_department_id
                      FROM voip_call WHERE id > %s ORDER BY id LIMIT %s""", (last, batch))
                rows = cr.fetchall()
            else:
                chunk = [i for i in ids if i > last][:batch]
                if not chunk:
                    break
                cr.execute("""
                    SELECT id, user_id, phone_number, pbx_callee, pbx_party_numbers,
                           pbx_recording_private, pbx_department_id
                      FROM voip_call WHERE id = ANY(%s) ORDER BY id""", (chunk,))
                rows = cr.fetchall()
                last = chunk[-1]
            if not rows:
                break
            to_true, to_false = [], []
            to_dept = {}
            for cid, user_id, phone, callee, party, current, dept in rows:
                # ordered: the placing / answering extension comes first
                ordered = (party or "").split()
                ordered += [n.strip() for n in (phone, callee)
                            if n and PARTY_NUM_RX.match(n.strip()) and n.strip() not in ordered]
                numbers = set(ordered)
                private = self._pbx_is_private(maps, user_id, numbers)
                if current is None or bool(current) != private:
                    (to_true if private else to_false).append(cid)
                new_dept = self._pbx_department_of(dept_maps, user_id, ordered)
                if new_dept != dept:
                    to_dept.setdefault(new_dept, []).append(cid)
            for value, cids in ((True, to_true), (False, to_false)):
                if cids:
                    cr.execute("UPDATE voip_call SET pbx_recording_private = %s WHERE id = ANY(%s)",
                               (value, cids))
                    changed += len(cids)
            for value, cids in to_dept.items():
                cr.execute("UPDATE voip_call SET pbx_department_id = %s WHERE id = ANY(%s)",
                           (value, cids))
                dept_changed = True
            if ids is None:
                last = rows[-1][0]
                if len(rows) < batch:
                    break
        if changed:
            self.invalidate_model(["pbx_recording_private"])
        if dept_changed:
            self.invalidate_model(["pbx_department_id"])
        return changed

    @api.model
    def _pbx_calls_of_parties(self, user_ids, numbers):
        """Calls one of these users or numbers is a party of (for a Phone
        User's recompute)."""
        user_ids = [u for u in user_ids if u]
        numbers = sorted({n for n in numbers if n})
        if not user_ids and not numbers:
            return self.browse()
        self.flush_model(list(PARTY_FIELDS))
        self.env.cr.execute("""
            SELECT id FROM voip_call
             WHERE user_id = ANY(%(users)s)
                OR phone_number = ANY(%(nums)s) OR pbx_callee = ANY(%(nums)s)
                OR string_to_array(coalesce(pbx_party_numbers, ''), ' ') && %(nums)s::text[]""",
            {"users": user_ids, "nums": numbers})
        return self.browse([r[0] for r in self.env.cr.fetchall()])

    @api.depends("pbx_disposition", "state", "pbx_direction", "pbx_is_leg")
    def _compute_pbx_kpi(self):
        for call in self:
            answered = (call.pbx_disposition or "") == "answered" or (
                not call.pbx_disposition and call.state == "terminated"
            )
            call.pbx_answered_pct = 100.0 if answered else 0.0
            call.pbx_is_missed = int(call.pbx_direction == "inbound" and not answered
                                      and not call.pbx_is_leg)

    def terminate_call(self):
        res = super().terminate_call()
        self._pbx_touch_affinity()
        for call in self:
            if not call.pbx_disposition:
                call.pbx_disposition = "answered" if call.start_date else "missed"
        self._pbx_link_callbacks()
        return res

    # ------------------------------------------------------------------
    # call-back tracking
    # ------------------------------------------------------------------
    def _pbx_counts_as_callback(self):
        self.ensure_one()
        return self.pbx_direction == "outbound" or (
            self.pbx_direction == "inbound" and self.pbx_disposition == "answered"
        )

    def _pbx_link_callbacks(self):
        """Mark earlier unanswered inbound calls from the same number as called
        back by this call (outbound attempt, or answered inbound)."""
        Router = self.env["pbx.telephony.router"]
        window_h = Router._get_setting("callback_hours")
        tz = Router._pbx_tz()
        for call in self.sudo():
            phone = normalize_phone(call.phone_number, self.env)
            if not phone or not call._pbx_counts_as_callback():
                continue
            when = call.pbx_date or call.create_date
            missed = self.sudo().search(
                [
                    ("id", "!=", call.id),
                    ("phone_number", "=", phone),
                    ("pbx_direction", "=", "inbound"),
                    ("pbx_is_missed", "=", 1),
                    ("pbx_callback_call_id", "=", False),
                    ("pbx_date", "<=", when),
                ]
            )
            for m in missed:
                minutes = int((when - m.pbx_date).total_seconds() // 60)
                same_day = (
                    Router._pbx_localize(when, tz).date()
                    == Router._pbx_localize(m.pbx_date, tz).date()
                )
                m.write(
                    {
                        "pbx_callback_call_id": call.id,
                        "pbx_callback_minutes": minutes,
                        "pbx_called_back": minutes <= window_h * 60,
                        "pbx_callback_1h_pct": 100.0 if minutes <= 60 else 0.0,
                        "pbx_callback_same_day_pct": 100.0 if same_day else 0.0,
                    }
                )
            # the missed-call badge of the people who saw these calls changes
            missed._pbx_bus_missed()

    # ------------------------------------------------------------------
    # missed-call badge, history and caller lookup (Odoo phone)
    # ------------------------------------------------------------------
    @api.model
    def _pbx_missed_domain(self):
        """My missed inbound calls nobody called back yet (last 7 days): the
        ones I own or my phone rang for (not every call of the
        number's team); a call with no owner and no phone rung still goes to
        its team (as the agents' record rule shows them)."""
        user = self.env.user
        since = fields.Datetime.now() - timedelta(days=MISSED_BADGE_DAYS)
        return [
            ("pbx_is_missed", "=", 1),
            ("pbx_callback_call_id", "=", False),
            ("pbx_date", ">=", since),
            "|", "|", ("user_id", "=", user.id), ("pbx_party_user_ids", "in", user.id),
            "&", "&", ("user_id", "=", False), ("pbx_party_user_ids", "=", False),
            ("pbx_team_id", "in", user.crm_team_ids.ids),
        ]

    @api.model
    def pbx_missed_count(self):
        if not self.env["res.company"]._pbx_telephony_on():
            return 0
        return self.search_count(self._pbx_missed_domain())

    @api.model
    def pbx_action_missed(self):
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "pbx_telephony.voip_call_pbx_action_missed")
        action["domain"] = self._pbx_missed_domain()
        action["name"] = _("My missed calls (not called back)")
        return action

    def _pbx_bus_missed(self):
        """Tell the Odoo phones whose missed-call badge may have changed."""
        users = self.env["res.users"]
        for call in self.sudo():
            mine = call.user_id | call.pbx_party_user_ids
            users |= mine or call.pbx_team_id.member_ids
        for user in users.filtered(lambda u: u.active and not u.share):
            user._bus_send("pbx_telephony/missed", {})

    def format_call(self):
        res = super().format_call()
        # a colleague's hidden Odoo phone shows (and redials) as
        # their desk number
        res["phoneNumber"] = self.env["pbx.telephony.person"]._pbx_visible_number(
            res.get("phoneNumber"), self.env.context.get("pbx_hidden_numbers"))
        # no contact = false. voip_oca sent the EMPTY recordset,
        # which JSON turned into the text "res.partner()" and History showed
        # its second letter: "e"
        # only a contact I may read (another company's contact
        # shows as its number, like an unknown caller)
        partner = self._pbx_readable_partner()
        res["partner"] = partner.format_partner() if partner else False
        if partner:
            name = partner.display_name
        else:
            name = self.pbx_caller_name(res.get("phoneNumber") or self.phone_number)["name"]
        res.update({
            "pbxName": name or "",
            "pbxMissed": bool(self.pbx_is_missed),
            "pbxCalledBack": bool(self.pbx_callback_call_id),
            "pbxHasVoicemail": bool(self.pbx_has_voicemail),
        })
        return res

    @api.model
    def create_call(self, values):
        """Browser phone call log. refused when Telephony is off
        for the selected companies."""
        if not self.env["res.company"]._pbx_telephony_on():
            raise UserError(_("Telephony is not enabled for this company."))
        return super().create_call(values)

    @api.model
    def get_recent_calls(self, _search, offset, limit, pbx_filter="all"):
        """voip_oca's history, plus a filter: all | missed | incoming | outgoing.
        my calls plus the missed calls my phone rang for, one entry
        per call (no Odoo-phone copies / agent legs).
        nothing when Telephony is off for the selected companies."""
        if not self.env["res.company"]._pbx_telephony_on():
            return []
        domain = ["|", ("user_id", "=", self.env.uid),
                  "&", ("pbx_is_missed", "=", 1), ("pbx_party_user_ids", "in", self.env.uid),
                  ("pbx_is_leg", "=", False)]
        if pbx_filter == "missed":
            domain += [("pbx_is_missed", "=", 1)]
        elif pbx_filter == "incoming":
            domain += [("type_call", "=", "incoming")]
        elif pbx_filter == "outgoing":
            domain += [("type_call", "=", "outgoing")]
        if _search:
            domain += ["|", "|", ("phone_number", "ilike", _search),
                       ("partner_id.name", "ilike", _search), ("activity_name", "ilike", _search)]
        limit = min(int(limit or 13), 100)
        hidden = self.env["pbx.telephony.person"]._pbx_hidden_numbers()
        return [
            call.with_context(pbx_hidden_numbers=hidden).format_call()
            for call in self.search(domain, offset=int(offset or 0), limit=limit,
                                    order="create_date DESC, id DESC")
        ]

    @api.model
    def pbx_redial_number(self):
        """Redial button: the number of MY last outgoing call
        (browser phone, click-to-call or desk), newest first."""
        if not self.env["res.company"]._pbx_telephony_on():
            return {"number": "", "name": ""}
        call = self.search([("user_id", "=", self.env.uid), ("type_call", "=", "outgoing"),
                            ("phone_number", "!=", False)],
                           order="create_date DESC, id DESC", limit=1)
        if not call:
            return {"number": "", "name": ""}
        return {"number": self.env["pbx.telephony.person"]._pbx_visible_number(call.phone_number),
                "name": call._pbx_readable_partner().display_name or ""}

    @api.model
    def pbx_caller_name(self, number):
        """Name for a call-waiting pop-up: a colleague's extension, else a
        contact the current user may see. Never returns a number."""
        num = re.sub(r"[^\d+]", "", str(number or ""))
        if not num:
            return {"name": "", "kind": ""}
        if num.isdigit() and len(num) <= 7:
            ext = self.env["pbx.telephony.extension"].sudo().search([("number", "=", num)], limit=1)
            if ext and (ext.assigned_to or ext.name):
                return {"name": ext.assigned_to or ext.name, "kind": "colleague"}
            user = self.env["res.users"].sudo()._pbx_find_by_extension(num)
            if user:
                return {"name": user.name, "kind": "colleague"}
        partner = self.env["res.partner"]._pbx_find_by_phone(num)
        if partner:
            return {"name": partner.display_name, "kind": "customer"}
        return {"name": "", "kind": ""}

    # ------------------------------------------------------------------
    # recording + chatter
    # ------------------------------------------------------------------
    def action_pbx_play_recording(self):
        self.ensure_one()
        if not self._pbx_recording_playable():
            raise UserError(_("This recording is private."))
        return {
            "type": "ir.actions.act_url",
            "url": f"/pbx_telephony/recording/{self.id}",
            "target": "new",
        }

    def _pbx_touch_affinity(self):
        """Softphone calls count for sticky routing like PBX-reported ones."""
        Router = self.env["pbx.telephony.router"]
        min_talk = Router._get_setting("min_talk_seconds")
        attempts = not Router._get_setting("affinity_answered_only")
        for call in self.sudo():
            outbound = call.type_call == "outgoing"
            if attempts and outbound and call.user_id and not call.start_date:
                # a call the customer did not pick up still makes
                # the caller their owner
                self.env["pbx.telephony.affinity"]._pbx_touch(
                    call.phone_number, call.user_id, call.create_date, "outbound",
                    partner=call.partner_id or None, call=call, duration=0)
                continue
            if not (call.start_date and call.end_date and call.user_id):
                continue
            duration = int((call.end_date - call.start_date).total_seconds())
            call.pbx_duration = duration
            if duration < min_talk and not (attempts and outbound):
                continue
            self.env["pbx.telephony.affinity"]._pbx_touch(
                call.phone_number,
                call.user_id,
                call.start_date,
                "inbound" if call.type_call == "incoming" else "outbound",
                partner=call.partner_id or None,
                call=call,
                duration=duration,
            )

    # ------------------------------------------------------------------
    # Call API: status, JSON and the call.completed webhook
    # ------------------------------------------------------------------
    _API_DISPOSITION_STATUS = {
        "answered": "completed",
        "missed": "no_answer",
        "voicemail": "no_answer",
        "busy": "busy",
        "failed": "failed",
    }
    _API_DESK_REASON = {
        "no_answer": "agent_no_answer",
        "busy": "agent_busy",
        "failed": "agent_unreachable",
    }

    def _pbx_api_status(self):
        """(status, reason) for the API: requested / ringing_agent /
        ringing_customer / answered / completed / failed / no_answer / busy.

        The PBX record (disposition) is authoritative once it has arrived;
        before that, the click-to-call progress reported by the connector.
        """
        self.ensure_one()
        progress = self.pbx_c2c_status or ""
        stage, __, result = progress.partition(":")
        if self.pbx_disposition:
            status = self._API_DISPOSITION_STATUS.get(self.pbx_disposition, "failed")
            return status, None if status == "completed" else "customer_" + status
        if progress == "connector_error":
            return "failed", "pbx_error"
        if stage == "desk" and result != "answered":
            return "failed", self._API_DESK_REASON.get(result, "agent_unreachable")
        if stage == "customer":
            if result == "answer":
                # answered: "completed" arrives with the PBX record
                return ("answered", None) if self.state != "terminated" else ("completed", None)
            if result == "noanswer":
                return "no_answer", "customer_no_answer"
            if result == "busy":
                return "busy", "customer_busy"
            return "failed", "customer_" + (result or "unknown")
        if stage == "desk":
            return "ringing_customer", None
        if self.state == "calling":
            return "ringing_agent", None
        if self.state in ("aborted", "rejected"):
            return "failed", None
        if self.state == "missed":
            return "no_answer", None
        return ("answered" if self.state == "ongoing" else "completed"), None

    @api.model
    def _pbx_api_time(self, value):
        if not value:
            return None
        return value.replace(tzinfo=ZoneInfo("UTC")).astimezone(API_TZ).isoformat(
            timespec="seconds"
        )

    @api.model
    def _pbx_api_did_json(self, did):
        if not did:
            return None
        return {
            "id": did.id,
            "number": did.number,
            "name": did.name or "",
            "line_type": did.line_type,
        }

    def _pbx_api_json(self):
        """What the API returns for a call (GET /calls/<id> and the webhook)."""
        self.ensure_one()
        call = self.sudo()
        status, reason = call._pbx_api_status()
        answered_at = ended_at = None
        if call.pbx_disposition == "answered" and call.start_date:
            # CDR start = start of the first leg (agent ringing); the talk
            # starts after the ring time
            answered = call.start_date + timedelta(seconds=call.pbx_ring_seconds or 0)
            answered_at = answered
            ended_at = answered + timedelta(seconds=call.pbx_duration or 0)
        elif call.pbx_disposition:
            ended_at = call.end_date or call.write_date
        elif status in ("failed", "no_answer", "busy"):
            ended_at = call.write_date
        try:
            metadata = json.loads(call.pbx_api_metadata) if call.pbx_api_metadata else {}
        except ValueError:
            metadata = {}
        agent = call.user_id
        base = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "").rstrip("/")
        return {
            "call_id": call.id,
            "reference": call.pbx_api_reference or None,
            "metadata": metadata,
            "agent": {"extension": agent._pbx_api_extension(), "name": agent.name}
            if agent else None,
            "to": call.phone_number,
            "line": self._pbx_api_did_json(call.pbx_did_id),
            "status": status,
            "reason": reason,
            "started_at": self._pbx_api_time(call.create_date),
            "answered_at": self._pbx_api_time(answered_at),
            "ended_at": self._pbx_api_time(ended_at),
            "duration": call.pbx_duration or 0,
            # private recordings are never available through the API
            "recording_available": call._pbx_api_recording_available(),
            "recording_url": f"{base}/pbx_telephony/api/v1/calls/{call.id}/recording"
            if call._pbx_api_recording_available() else None,
        }

    def _pbx_api_recording_available(self):
        self.ensure_one()
        call = self.sudo()
        return bool(call.pbx_has_recording) and not call.pbx_recording_private

    def _pbx_api_queue_webhook(self):
        """Send (again) the call.completed webhook, from the cron."""
        queued = self.browse()
        for call in self.sudo():
            if call.pbx_api_key_id and (
                call.pbx_api_callback_url or call.pbx_api_key_id.callback_url
            ):
                queued |= call
        if queued:
            queued.write({
                "pbx_webhook_state": "pending",
                "pbx_webhook_attempts": 0,
                "pbx_webhook_next_at": fields.Datetime.now(),
                "pbx_webhook_error": False,
            })
            cron = self.env.ref("pbx_telephony.ir_cron_pbx_api_webhooks",
                                raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger()
        return queued

    def _pbx_api_send_webhook(self):
        """One delivery attempt. 2xx = sent; otherwise retried with backoff
        up to WEBHOOK_MAX_ATTEMPTS, then failed."""
        self.ensure_one()
        call = self.sudo()
        key = call.pbx_api_key_id
        url = call.pbx_api_callback_url or key.callback_url
        attempts = call.pbx_webhook_attempts + 1
        error = ""
        if not key or not key.webhook_secret:
            error = "API key removed or has no webhook secret"
        elif not url or not webhook_url_ok(url):
            error = "Webhook URL not allowed"
        if error:
            call.write({"pbx_webhook_state": "failed", "pbx_webhook_attempts": attempts,
                        "pbx_webhook_next_at": False, "pbx_webhook_error": error})
            return False
        payload = dict(call._pbx_api_json(), event="call.completed")
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        signature = hmac.new(key.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "PBX-Telephony-Webhook/1",
            "X-PBX-Event": "call.completed",
            "X-PBX-Signature": f"sha256={signature}",
            "X-PBX-Delivery": f"{call.id}-{attempts}",
        }
        try:
            resp = requests.post(url, data=body, headers=headers, timeout=5,
                                 allow_redirects=False)
            ok = 200 <= resp.status_code < 300
            if not ok:
                error = f"HTTP {resp.status_code}"
        except requests.RequestException as e:
            ok, error = False, type(e).__name__
        if ok:
            call.write({"pbx_webhook_state": "sent", "pbx_webhook_attempts": attempts,
                        "pbx_webhook_next_at": False, "pbx_webhook_error": False})
            return True
        _logger.info("pbx_telephony: webhook for call %s failed (%s), attempt %s",
                     call.id, error, attempts)
        if attempts >= WEBHOOK_MAX_ATTEMPTS:
            call.write({"pbx_webhook_state": "failed", "pbx_webhook_attempts": attempts,
                        "pbx_webhook_next_at": False, "pbx_webhook_error": error})
        else:
            delay = WEBHOOK_BACKOFF_MINUTES[min(attempts, len(WEBHOOK_BACKOFF_MINUTES)) - 1]
            call.write({"pbx_webhook_attempts": attempts, "pbx_webhook_error": error,
                        "pbx_webhook_next_at": fields.Datetime.now() + timedelta(minutes=delay)})
        return False

    @api.model
    def _cron_pbx_api_webhooks(self, limit=20):
        Call = self.sudo()
        now = fields.Datetime.now()
        # Fallback: an API call that failed on the customer leg but whose PBX
        # record never arrived (normally it comes ~2 minutes after hang-up).
        stale = Call.search([
            ("pbx_api_key_id", "!=", False),
            ("pbx_webhook_state", "=", False),
            ("state", "in", ["aborted", "missed", "rejected"]),
            ("write_date", "<", now - timedelta(minutes=10)),
        ], limit=100)
        stale._pbx_api_queue_webhook()
        due = Call.search(
            [("pbx_webhook_state", "=", "pending"), ("pbx_webhook_next_at", "<=", now)],
            order="pbx_webhook_next_at, id", limit=limit,
        )
        for call in due:
            call._pbx_api_send_webhook()
        return True
