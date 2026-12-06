# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Routing decisions for FreePBX (rules 1-5 of the routing spec).

Kept in raw SQL on purpose: the /pbx_telephony/route endpoint runs this on
every inbound call while the caller hears ringing. Two indexed lookups:
DID by number, then the best in-window affinity by phone.
"""

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from markupsafe import Markup, escape

from odoo import api, fields, models

from ..tools.phone import forward_number, normalize_phone

_logger = logging.getLogger(__name__)

PARAM_PREFIX = "pbx_telephony."
DEFAULTS = {
    "window_days": 180,
    "min_talk_seconds": 20,
    "ring_seconds": 20,
    # primary device alone first, then the secondary devices
    "primary_ring_seconds": 10,
    "default_queue": "",
    "allowed_ips": "",
    "callback_hours": 24,
    "business_calendar_id": 0,
    "connector_url": "",
    # unanswered calls make an owner too (the agent
    # who called the customer, or the person a missed call was given to)
    # unless this is on. Stored inverted: Odoo deletes a switched-off boolean
    # setting, so "missing" must mean the new default.
    "affinity_answered_only": 0,
    # general (shared) numbers after hours -> the closed message
    # (voice rendered by the connector) + voicemail. Known callers
    # still go to their owner first.
    "after_hours_enabled": 0,
    "after_hours_sound": "",
}

_USER_EXT_SQL = "COALESCE(NULLIF(u.pbx_extension, ''), NULLIF(u.voip_username, ''))"
# a stage 2 shorter than this gets STAGE2_MIN_SECONDS instead
STAGE2_SHORT_SECONDS = 10
STAGE2_MIN_SECONDS = 15
# owner who is away: Odoo / app 20 s + mobile 40 s on the PBX ([away]) + margin
AWAY_RING_SECONDS = 75


class PbxTelephonyRouter(models.AbstractModel):
    _name = "pbx.telephony.router"
    _description = "PBX Telephony Router"

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------
    @api.model
    def _get_setting(self, key):
        default = DEFAULTS[key]
        value = self.env["ir.config_parameter"].sudo().get_param(PARAM_PREFIX + key)
        if value in (None, False, ""):
            return default
        if isinstance(default, int) and value in ("True", "False"):
            return int(value == "True")  # boolean settings
        if isinstance(default, int):
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        return value

    @api.model
    def _ensure_route_token(self):
        """Create the FreePBX shared secret once; never overwrite it."""
        icp = self.env["ir.config_parameter"].sudo()
        if not icp.get_param(PARAM_PREFIX + "route_token"):
            icp.set_param(PARAM_PREFIX + "route_token", secrets.token_urlsafe(32))
        return True

    @api.model
    def _check_token(self, token):
        expected = (
            self.env["ir.config_parameter"].sudo().get_param(PARAM_PREFIX + "route_token")
        )
        if not expected or not token:
            return False
        return secrets.compare_digest(str(expected).encode(), str(token).encode())

    # ------------------------------------------------------------------
    # resolution
    # ------------------------------------------------------------------
    @api.model
    def _fallback(self, reason="default", fallback_queue=None):
        queue = fallback_queue or self._get_setting("default_queue") or ""
        return {
            "target_type": "team" if queue else "voicemail",
            "extension": queue,
            "fallback_queue": queue,
            "forward_mobile": "",
            "ring_seconds": self._get_setting("ring_seconds"),
            "owner_user_id": 0,
            "owner_name": "",
            "ring_targets": "",
            "team_id": 0,
            "reason": reason,
        }

    @api.model
    def _user_target(self, row, reason, did_team_queue=None, stages=1):
        """row: dict with user_id, extension, forward, mobile, user_team_queue.

        stages=2 (a connector that can ring in two stages): with a primary
        device, ``ring_targets`` is the primary only and ``ring_targets2``
        the user's other devices; see _stage_answer."""
        forward = ""
        if row.get("forward") and row.get("mobile"):
            # Only an allowed forwarding number is ever dialled (HR data has junk).
            forward = forward_number(row["mobile"], self.env)
        default_queue = self._get_setting("default_queue") or ""
        fallback = row.get("user_team_queue") or did_team_queue or default_queue or ""
        first, second = self._ring_stages(row["user_id"])  # one device lookup per call
        res = {
            "target_type": "user",
            "extension": row["extension"],
            "fallback_queue": fallback,
            "forward_mobile": forward,
            "ring_seconds": self._get_setting("ring_seconds"),
            "owner_user_id": row["user_id"],
            "owner_name": row.get("owner_name") or "",
            # exact devices to ring ("&"-joined Dial targets); empty = ring the
            # extension through FreePBX Follow Me (old behaviour)
            "ring_targets": "&".join(first + second),
            "team_id": row.get("user_team_id") or 0,
            "reason": reason,
        }
        if stages >= 2:
            res.update(self._stage_answer(first, second))
        # an owner who is away / mobile only / DND is rung through
        # FreePBX (from-internal), where the PBX applies the ring mode (call
        # forward to [away], or DND = busy -> team queue). The away
        # handler calls the mobile itself, so no forward step here.
        person = self.env["pbx.telephony.person"].sudo().search(
            [("user_id", "=", row["user_id"])], limit=1)
        if person and person.ring_mode != "office" and row.get("extension"):
            target = f"Local/{row['extension']}@from-internal/n"
            res.update({
                "ring_targets": target, "forward_mobile": "", "ring_seconds": AWAY_RING_SECONDS,
                "reason": f"{reason}+{person.ring_mode}",
            })
            if stages >= 2:
                res.update({"ring_seconds1": AWAY_RING_SECONDS, "ring_targets2": "",
                            "ring_seconds2": 0})
        return res

    @api.model
    def _ring_targets(self, user_id):
        """All ringing devices of a user, "&"-joined (one stage)."""
        first, second = self._ring_stages(user_id)
        return "&".join(first + second)

    @api.model
    def _ring_stages(self, user_ids):
        """Dial strings of the users' "Ring on inbound" devices, split into
        (stage 1, stage 2): a user with a primary device contributes the
        primary to stage 1 and their other devices to stage 2; a user
        without one contributes all devices to stage 1."""
        if isinstance(user_ids, int):
            user_ids = [user_ids]
        Device = self.env["pbx.telephony.device"].sudo()
        devices = Device.search(
            [("user_id", "in", list(user_ids)), ("ring_inbound", "=", True)]
        )
        templates = Device._templates()
        first, second = [], []
        for user in devices.user_id:
            mine = devices.filtered(lambda d, u=user: d.user_id == u)
            primary = user.pbx_primary_device_id & mine
            for dev in mine:
                target = dev._dial_string(templates)
                if not target or target in first or target in second:
                    continue
                if primary and dev != primary:
                    second.append(target)
                else:
                    first.append(target)
        return first, second

    @api.model
    def _stage_answer(self, first, second):
        """The /route keys for two-stage ringing (connector sends stages=2):
        ring_targets / ring_seconds1 = stage 1, ring_targets2 / ring_seconds2
        = stage 2. ring_seconds stays the owner ring time (old connectors)."""
        ring = self._get_setting("ring_seconds")
        if not second:
            return {"ring_targets": "&".join(first), "ring_seconds1": ring,
                    "ring_targets2": "", "ring_seconds2": 0}
        primary = max(min(self._get_setting("primary_ring_seconds"), ring), 1)
        rest = ring - primary
        return {
            "ring_targets": "&".join(first),
            "ring_seconds1": primary,
            "ring_targets2": "&".join(second),
            "ring_seconds2": rest if rest >= STAGE2_SHORT_SECONDS else STAGE2_MIN_SECONDS,
        }

    @api.model
    def _team_answer(self, res, team_id, stages=1):
        """Team call: with stages=2, ring the members' devices from Odoo
        (stage 1 primaries, stage 2 secondaries, then voicemail on the PBX)
        instead of the team's FreePBX queue / ring group. Members are the
        team's active internal users; no member with devices = the queue,
        as before."""
        if stages < 2 or not team_id:
            return res
        team = self.env["crm.team"].sudo().browse(team_id).exists()
        members = team.member_ids.filtered(lambda u: u.active and not u.share)
        first, second = self._ring_stages(members.ids) if members else ([], [])
        if first:
            res.update(self._stage_answer(first, second))
        return res

    @api.model
    def _lookup_did(self, did_number):
        if not did_number:
            return None
        self.env.cr.execute(
            f"""
            SELECT d.id, d.mode, d.state, d.team_id,
                   t.pbx_queue_extension AS team_queue,
                   u.id AS user_id, {_USER_EXT_SQL} AS extension,
                   p.name AS owner_name,
                   u.pbx_forward_to_mobile AS forward,
                   (SELECT e.mobile_phone FROM hr_employee e
                     WHERE e.user_id = u.id AND e.active
                  ORDER BY e.id LIMIT 1) AS mobile,
                   ut.id AS user_team_id,
                   ut.pbx_queue_extension AS user_team_queue
              FROM pbx_telephony_did d
         LEFT JOIN crm_team t ON t.id = d.team_id
         LEFT JOIN res_users u ON u.id = d.user_id AND u.active
         LEFT JOIN res_partner p ON p.id = u.partner_id
         LEFT JOIN crm_team ut ON ut.id = u.pbx_team_id
             WHERE d.number = %s AND d.active
             LIMIT 1
            """,
            (did_number,),
        )
        return self.env.cr.dictfetchone()

    @api.model
    def _pbx_is_staff_phone(self, phone):
        """a number of our own staff (an
        employee's work / mobile / private phone, a Phone User's mobile).
        Staff calling a company line are routed like a new caller - the
        "last spoke to" memory and record owners are skipped - and calls
        with staff numbers never create that memory. Otherwise a colleague's
        mobile calling the telecalling number rang whoever last talked to it."""
        tail = re.sub(r"\D", "", phone or "")[-10:]
        if len(tail) < 10:
            return False
        self.env.cr.execute(
            r"""
            SELECT 1 FROM hr_employee e
             WHERE e.active AND %(t)s IN (
                   right(regexp_replace(coalesce(e.mobile_phone, ''), '\D', '', 'g'), 10),
                   right(regexp_replace(coalesce(e.private_phone, ''), '\D', '', 'g'), 10),
                   right(regexp_replace(coalesce(e.work_phone, ''), '\D', '', 'g'), 10))
            UNION ALL
            SELECT 1 FROM pbx_telephony_person p
             WHERE p.active
               AND right(regexp_replace(coalesce(p.mobile, ''), '\D', '', 'g'), 10) = %(t)s
             LIMIT 1
            """,
            {"t": tail},
        )
        return bool(self.env.cr.fetchone())

    @api.model
    def _lookup_affinity(self, phone, since):
        self.env.cr.execute(
            f"""
            SELECT a.user_id, {_USER_EXT_SQL} AS extension, p.name AS owner_name,
                   u.pbx_forward_to_mobile AS forward,
                   (SELECT e.mobile_phone FROM hr_employee e
                     WHERE e.user_id = u.id AND e.active
                  ORDER BY e.id LIMIT 1) AS mobile,
                   ut.id AS user_team_id,
                   ut.pbx_queue_extension AS user_team_queue
              FROM pbx_telephony_affinity a
              JOIN res_users u ON u.id = a.user_id AND u.active AND NOT u.share
              JOIN res_partner p ON p.id = u.partner_id
         LEFT JOIN crm_team t ON t.id = a.team_id
         LEFT JOIN crm_team ut ON ut.id = u.pbx_team_id
             WHERE a.phone = %s
               AND a.active
               AND a.last_contact >= %s
               AND ({_USER_EXT_SQL} IS NOT NULL OR EXISTS (
                        SELECT 1 FROM pbx_telephony_device dv
                         WHERE dv.user_id = u.id AND dv.active AND dv.ring_inbound))
          -- Rank by the owner's CURRENT effective team (falls back to the team
          -- recorded at contact time).
          ORDER BY COALESCE(ut.pbx_priority, t.pbx_priority, 0) DESC,
                   a.last_contact DESC, a.id DESC
             LIMIT 1
            """,
            (phone, since),
        )
        return self.env.cr.dictfetchone()

    @api.model
    def _pbx_owner_candidates(self, phone):
        """Owners of the business records with this number, best first:
        [(kind, res.users)]. CRM lead ->
        its Salesperson; other add-ons
        can add their own owners after the lead."""
        out = []
        Lead = self.env["crm.lead"].sudo()
        lead = Lead.search([("phone_sanitized", "=", phone), ("user_id", "!=", False)],
                           order="write_date desc", limit=1)
        if lead:
            out.append(("lead", lead.user_id))
        return out

    @api.model
    def _lookup_user_row(self, user_id):
        """The routing row of one user (same shape as _lookup_affinity), or
        None if the user is archived / a portal user / has nothing to ring."""
        self.env.cr.execute(
            f"""
            SELECT u.id AS user_id, {_USER_EXT_SQL} AS extension, p.name AS owner_name,
                   u.pbx_forward_to_mobile AS forward,
                   (SELECT e.mobile_phone FROM hr_employee e
                     WHERE e.user_id = u.id AND e.active
                  ORDER BY e.id LIMIT 1) AS mobile,
                   ut.id AS user_team_id,
                   ut.pbx_queue_extension AS user_team_queue
              FROM res_users u
              JOIN res_partner p ON p.id = u.partner_id
         LEFT JOIN crm_team ut ON ut.id = u.pbx_team_id
             WHERE u.id = %s AND u.active AND NOT u.share
               AND ({_USER_EXT_SQL} IS NOT NULL OR EXISTS (
                        SELECT 1 FROM pbx_telephony_device dv
                         WHERE dv.user_id = u.id AND dv.active AND dv.ring_inbound))
            """,
            (user_id,),
        )
        return self.env.cr.dictfetchone()

    @api.model
    def _lookup_record_owner(self, phone):
        """(kind, row) of the first record owner who can be rung, else None."""
        seen = set()
        for kind, user in self._pbx_owner_candidates(phone):
            if not user or user.id in seen:
                continue
            seen.add(user.id)
            row = self._lookup_user_row(user.id)
            if row:
                return kind, row
        return None

    @api.model
    def resolve(self, caller, did, stages=1):
        """Decide where an inbound call from ``caller`` to ``did`` rings.

        1. Known caller (in-window affinity) -> that employee; highest team
           priority first (Sales beats Tele), then most recent contact.
           Not for our own staff's numbers.
        2. Else the owner of the caller's record: CRM lead
           Salesperson.
        3. Else DID: dedicated -> owner; shared -> team queue.
           Retired/flagged DIDs still route inbound.
        4. Else default queue, else voicemail.

        ``stages=2`` is sent by connectors that ring in two stages (primary
        device, then secondary devices; team members' devices instead of the
        team queue). Without it the answer is exactly the old one.
        """
        # Raw SQL below: make pending ORM writes visible first (no-op on the
        # hot path, where nothing is dirty).
        self.env.flush_all()
        phone = normalize_phone(caller, self.env)
        did_number = normalize_phone(did, self.env)
        did_row = self._lookup_did(did_number)
        did_team_queue = did_row and did_row.get("team_queue") or None

        if phone and not self._pbx_is_staff_phone(phone):
            window = self._get_setting("window_days")
            since = fields.Datetime.now() - timedelta(days=window)
            aff = self._lookup_affinity(phone, since)
            if aff:
                return self._user_target(aff, "affinity", did_team_queue, stages)
            owner = self._lookup_record_owner(phone)
            if owner:
                return self._user_target(owner[1], f"owner_{owner[0]}", did_team_queue, stages)

        if did_row:
            if (
                did_row["mode"] == "dedicated"
                and did_row.get("user_id")
                and (did_row.get("extension") or self._ring_targets(did_row["user_id"]))
            ):
                return self._user_target(did_row, "did_dedicated", did_team_queue, stages)
            closed = self._after_hours_answer()
            if closed:
                return closed
            queue = did_team_queue or did_row.get("user_team_queue")
            if queue:
                res = self._fallback("did_shared", queue)
                res["team_id"] = did_row.get("team_id") or 0
                # the team whose queue this is: the DID's, else the owner's
                team_id = did_row.get("team_id") if did_team_queue else did_row.get("user_team_id")
                return self._team_answer(res, team_id, stages)
        return self._after_hours_answer() or self._fallback("default")

    @api.model
    def _after_hours_answer(self):
        """Voicemail with the closed message, when that rule is on, its sound
        is ready on the PBX and it is outside business hours now."""
        sound = self._get_setting("after_hours_sound")
        if not (self._get_setting("after_hours_enabled") and sound
                and self._pbx_is_after_hours(fields.Datetime.now())):
            return None
        res = self._fallback("after_hours")
        res.update({"target_type": "voicemail", "extension": "", "vm_sound": sound})
        return res

    @api.model
    def resolve_safe(self, caller, did, stages=1):
        """resolve() that never raises: on any error, the default queue."""
        try:
            with self.env.cr.savepoint():
                return self.resolve(caller, did, stages)
        except Exception:
            _logger.exception("pbx_telephony: routing failed for did=%s", did)
            try:
                return self._fallback("error")
            except Exception:
                return {
                    "target_type": "voicemail",
                    "extension": "",
                    "fallback_queue": "",
                    "forward_mobile": "",
                    "ring_seconds": DEFAULTS["ring_seconds"],
                    "owner_user_id": 0,
                    "owner_name": "",
                    "ring_targets": "",
                    "team_id": 0,
                    "reason": "error",
                }

    # ------------------------------------------------------------------
    # outbound caller ID
    # ------------------------------------------------------------------
    @api.model
    def outbound_caller_id(self, extension, consume=True, endpoint=None):
        """Caller ID FreePBX should present for the call ``extension`` is
        placing now.

        A DID chosen in the phone menu applies to the NEXT CALL ONLY: this
        call consumes it (unless ``consume`` is False) and the user is back
        on their default DID afterwards.
        """
        Users = self.env["res.users"].sudo()
        user = (endpoint and Users._pbx_find_by_extension(endpoint)) or Users._pbx_find_by_extension(extension)
        if not user:
            # a browser-only user (Odoo phone 99211, no desk) places
            # click-to-calls as desk "211" (_pbx_desk_extension); map it back,
            # but only when exactly one user has that desk number
            desk = Users._pbx_users_for_desk(str(extension or "").strip())
            user = desk if len(desk) == 1 else Users.browse()
        if not user:
            return {"caller_id": "", "user_id": 0, "did_id": 0, "reason": "unknown_ext"}
        did = user._pbx_effective_outbound_did()
        one_shot = bool(user.pbx_outbound_did_id) and did == user.pbx_outbound_did_id
        if consume and user.pbx_outbound_did_id:
            user._pbx_consume_outbound_did()
        return {
            "caller_id": did.number or "",
            "user_id": user.id,
            "did_id": did.id or 0,
            "reason": ("next_call" if one_shot else "ok") if did else "no_did",
        }

    # ------------------------------------------------------------------
    # FreePBX queue definitions derived from Odoo teams
    # ------------------------------------------------------------------
    @api.model
    def export_queues(self):
        teams = self.env["crm.team"].sudo().search(
            [("pbx_queue_extension", "!=", False)], order="pbx_queue_extension"
        )
        out = []
        for team in teams:
            members = []
            for user in team.member_ids.filtered("active"):
                ext = user.pbx_extension or user.voip_username
                if ext:
                    members.append(
                        {"user_id": user.id, "name": user.name, "extension": ext,
                         "effective_team": user.pbx_team_id.id == team.id}
                    )
            out.append(
                {
                    "team_id": team.id,
                    "name": team.name,
                    "kind": team.pbx_team_kind,
                    "queue_extension": team.pbx_queue_extension,
                    "routing_priority": team.pbx_priority,
                    "strategy": "ringall",
                    "members": members,
                }
            )
        return {"queues": out, "default_queue": self._get_setting("default_queue")}

    # ------------------------------------------------------------------
    # company directory (LDAP on FreePBX) + SIP chat numbers
    # ------------------------------------------------------------------
    @api.model
    def export_directory(self):
        """The company phone book for the connector (LDAP) and SIP chat.

        everyone on the phone system.
        ``people`` holds one entry per Odoo user (``u<id>``), per Phone User
        without an Odoo login (``p<id>``) and per shared desk (``d<number>``:
        a desk used by several people, or a desk nobody uses as an ID, named
        after the desk). A number appears once: a number used by one person
        only is in that person's entry, a number used by several people is
        the shared desk's entry. Inactive users and leavers (archived Phone
        User) are left out. Personal mobiles only for Odoo users who opted in.

        Backward compatible with the deployed connector: every entry keeps
        ``uid``/``name``/``ext`` (the first number); new keys the old
        connector ignores: ``phones`` (all numbers, e.g. desk + own
        Linphone), ``kind`` (user / person / desk) and ``description``.
        ``desks`` (SIP chat) is still built from the Odoo users only."""
        Users = self.env["res.users"].sudo()
        Person = self.env["pbx.telephony.person"].sudo()
        Ext = self.env["pbx.telephony.extension"].sudo()
        groups = [
            {
                "number": g.number,
                "name": g.name,
                "members": sorted({u._pbx_desk_extension() for u in g.user_ids} - {""}),
            }
            for g in self.env["pbx.telephony.chat_group"].sudo().search([])
        ]
        rooms = [
            {"number": c.number, "name": c.name}
            for c in self.env["pbx.telephony.conference"].sudo().search(
                [("in_directory", "=", True)]
            )
        ]
        reserved = {g["number"] for g in groups} | {r["number"] for r in rooms}

        all_persons = Person.with_context(active_test=False).search([])
        persons = all_persons.filtered("active")
        archived = all_persons - persons
        # leavers: an archived Phone User and no active one
        leaver_ids = set(archived.user_id.ids) - set(persons.user_id.ids)
        internal = Users.search([("share", "=", False), ("id", "not in", list(leaver_ids))],
                                order="name")
        explicit_exts = set(internal.filtered("pbx_extension").mapped("pbx_extension"))

        holders = {}   # number -> {holder key}
        numbers = {}   # holder key -> [numbers], desk first
        desks = {}     # SIP chat: desk -> Odoo user ids

        # an Odoo phone that presents its person's desk number is
        # never a phone book number of its own
        hidden = Person._pbx_hidden_numbers()

        def hold(key, number):
            number = (number or "").strip()
            if not number or number in hidden:
                return
            holders.setdefault(number, set()).add(key)
            if number not in numbers.setdefault(key, []):
                numbers[key].append(number)

        user_ext = {}
        for user in internal:
            ext = user._pbx_desk_extension()
            if ext and not user.pbx_extension and ext in explicit_exts:
                ext = ""  # someone else owns this number explicitly
            user_ext[user.id] = ext
            if ext:
                desks.setdefault(ext, []).append(user.id)
                hold(("u", user.id), ext)
        for person in persons:
            if person.user_id:
                if person.user_id.id not in user_ext:
                    continue  # archived / portal user
                key = ("u", person.user_id.id)
            else:
                key = ("p", person.id)
            # an analog phone on the FXS gateways is a real
            # extension (101, 131...): list it before the Linphone number
            own = [person.voip_number,
                   person.analog_number if person.analog_type == "fxs" else "",
                   "" if person.linphone_same_as_voip else person.linphone_number]
            if not any(own):
                own = [person.analog_number]
            for number in own:
                hold(key, number)
            numbers.setdefault(key, [])

        def free(key):
            return [n for n in numbers.get(key, [])
                    if len(holders[n]) == 1 and n not in reserved]

        def split(name):
            parts = (name or "").split()
            return " ".join(parts[:-1]) or name, (parts[-1] if parts else name)

        people = []
        for user in internal:
            phones = free(("u", user.id))
            if not phones:
                continue
            employee = user.employee_id or user.employee_ids[:1]
            given, sn = split(user.name)
            mobile = ""
            if user.pbx_directory_show_mobile:
                mobile = forward_number(employee.mobile_phone or "", self.env)
            people.append(
                {
                    "uid": f"u{user.id}",
                    "kind": "user",
                    "name": user.name,
                    "given_name": given,
                    "sn": sn,
                    "ext": phones[0],
                    "phones": phones,
                    "department": (employee.department_id.name if employee else "")
                    or user.pbx_team_id.name or "",
                    "title": (employee.job_title if employee else "") or "",
                    "mail": (employee.work_email if employee else "") or user.email or "",
                    "mobile": mobile,
                }
            )
        names = {}  # holder key -> name (for the shared desks' description)
        for user in internal:
            names[("u", user.id)] = user.name
        for person in persons.filtered(lambda p: not p.user_id).sorted(lambda p: (p.name or "").lower()):
            key = ("p", person.id)
            names[key] = person.name
            phones = free(key)
            if not phones:
                continue
            given, sn = split(person.name)
            # no e-mail or mobile: a person without an Odoo login only shares
            # their name and phone numbers
            people.append({"uid": f"p{person.id}", "kind": "person", "name": person.name,
                           "given_name": given, "sn": sn, "ext": phones[0], "phones": phones,
                           "department": person.category_id.name or "", "title": "",
                           "mail": "", "mobile": ""})

        exts = {e.number: e for e in Ext.search([("number", "!=", False)])}
        archived_exts = set((archived._pbx_extensions()).ids) - set(persons._pbx_extensions().ids)

        def desk_entry(number, users):
            ext = exts.get(number)
            name = (ext.name if ext else "") or f"Desk {number}"
            entry = {"uid": f"d{number}", "kind": "desk", "name": name, "given_name": "",
                     "sn": "Shared desk", "ext": number, "phones": [number], "department":
                     (ext.category_id.name if ext else "") or "", "title": "", "mail": "",
                     "mobile": ""}
            if users:
                entry["description"] = "Shared desk: " + ", ".join(sorted(users))
            return entry

        for number in sorted(holders):
            keys = holders[number]
            if len(keys) > 1 and number not in reserved:
                people.append(desk_entry(number, [names.get(k, "") for k in keys if names.get(k)]))
        for number, ext in sorted(exts.items()):
            if number in holders or number in reserved or ext.kind != "desk" \
                    or not ext.pbx_enabled or ext.id in archived_exts:
                continue
            if ext.user_id and ext.user_id.id not in user_ext:
                continue  # an inactive user's / leaver's desk
            people.append(desk_entry(number, []))
        return {
            "generated_at": fields.Datetime.to_string(fields.Datetime.now()),
            "people": people,
            "groups": groups,
            "conferences": rooms,
            "desks": {ext: {"users": ids, "shared": len(ids) > 1} for ext, ids in desks.items()},
            "pickup_groups": self._pbx_pickup_groups(),
            # per-number forwarding + caller tune (pbx-fwd-sync)
            "did_forwarding": self.env["pbx.telephony.did"]._pbx_forwarding_export(),
            "ring_persons": self.env["pbx.telephony.did"]._pbx_ring_persons_export(),
        }

    @api.model
    def _pbx_pickup_groups(self):
        """call pickup groups for the PBX ("4" alone answers what
        rings in your group): one per Phone User department, each member with
        their desk, analog and Odoo phone numbers (not the mobile app)."""
        groups = {}
        persons = self.env["pbx.telephony.person"].sudo().search(
            [("department_id", "!=", False)], order="name")
        for person in persons:
            devices = [n.strip() for n in (person.voip_number, person.analog_number, person.odoo_number)
                       if n and n.strip().isdigit()]
            if devices:
                groups.setdefault(person.department_id, []).append(
                    {"name": person.name, "devices": devices})
        return [{"name": dept.name, "members": members}
                for dept, members in sorted(groups.items(), key=lambda kv: kv[0].name)]

    # ------------------------------------------------------------------
    # time helpers (business hours = a resource.calendar)
    # ------------------------------------------------------------------
    @api.model
    def _pbx_calendar(self):
        cal_id = self._get_setting("business_calendar_id")
        cal = self.env["resource.calendar"].sudo().browse(cal_id).exists() if cal_id else None
        return cal or self.env.company.sudo().resource_calendar_id

    @api.model
    def _pbx_tz(self):
        cal = self._pbx_calendar()
        return (cal and cal.tz) or "Asia/Kolkata"

    @api.model
    def _pbx_localize(self, dt_utc, tz_name):
        return dt_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz_name))

    @api.model
    def _pbx_is_after_hours(self, dt_utc):
        """True outside the business-hours calendar (or on a global leave)."""
        cal = self._pbx_calendar()
        if not cal or not dt_utc:
            return False
        for leave in cal.global_leave_ids:
            if leave.date_from <= dt_utc <= leave.date_to:
                return True
        local = self._pbx_localize(dt_utc, cal.tz or "Asia/Kolkata")
        hour = local.hour + local.minute / 60.0
        for att in cal.attendance_ids:
            if att.day_period == "lunch" or att.display_type:
                continue
            if int(att.dayofweek) == local.weekday() and att.hour_from <= hour < att.hour_to:
                return False
        return True

    # ------------------------------------------------------------------
    # call events from FreePBX (connector) or legacy answered/missed posts
    # ------------------------------------------------------------------
    _DISPOSITION_MAP = {
        "answered": "answered",
        "missed": "missed",
        "no answer": "missed",
        "no_answer": "missed",
        "noanswer": "missed",
        "after_hours": "missed",
        "busy": "busy",
        "failed": "failed",
        "congestion": "failed",
        "voicemail": "voicemail",
    }

    @api.model
    def _flag(self, value):
        if value in (None, ""):
            return None
        return str(value).strip().lower() in ("1", "true", "yes", "y", "on")

    @api.model
    def _classify_line(self, direction, trunk, tags, did):
        text = f"{trunk or ''} {tags or ''}".lower()
        if "gsm" in text or (did and did.line_type == "gsm"):
            return "gsm"
        if "plivo" in text:
            return "plivo"
        if "matrix" in text or "dahdi" in text:
            return "matrix"
        if did and did.line_type == "plivo":
            return "plivo"
        if direction == "internal":
            return "internal"
        return "other"

    @api.model
    def _pbx_find_lead(self, phone, partner):
        if "crm.lead" not in self.env:
            return None
        Lead = self.env["crm.lead"].sudo()
        domain = [("phone_sanitized", "=", phone)] if phone else []
        if partner:
            domain = ["|", ("partner_id", "=", partner.id)] + (domain or [("id", "=", 0)])
        if not domain:
            return None
        return Lead.search(domain, order="write_date desc", limit=1) or None

    @api.model
    def record_call_event(self, payload):
        """Record a finished call reported by the PBX. Returns a small dict.

        Accepted keys (all optional except one of event/disposition/answered):
          uniqueid     PBX linkedid; idempotency key
          event        legacy: answered | missed | after_hours
          answered     1/0
          disposition  answered|missed|no_answer|busy|failed|voicemail
          direction    inbound | outbound | internal
          caller       customer number (inbound: who called; outbound: who
                       was called) - the key for affinity and partner match
          callee, did, trunk, line, queue, tags, recording (YYYY/MM/DD/file)
          extension or user_id   the agent (answering / placing extension)
          duration     talk seconds (billsec); ring_seconds
          start        UTC 'YYYY-MM-DD HH:MM:SS' or unix ts
          after_hours  1/0 (else computed from the business-hours calendar)
          owner_user_id  optional, what /route answered
        """
        env = self.env(su=True)
        Call = env["voip.call"]
        event = (payload.get("event") or "").strip().lower()
        disposition = (payload.get("disposition") or "").strip().lower()
        disposition = self._DISPOSITION_MAP.get(disposition, "")
        answered_flag = self._flag(payload.get("answered"))
        if not disposition:
            if answered_flag is not None:
                disposition = "answered" if answered_flag else "missed"
            elif event in ("answered", "missed", "after_hours"):
                disposition = "answered" if event == "answered" else "missed"
            else:
                return {"ok": False, "error": "bad_event"}
        answered = disposition == "answered"
        direction = (payload.get("direction") or "inbound").strip().lower()
        if direction not in ("inbound", "outbound", "internal"):
            direction = "inbound"
        external = direction != "internal"
        phone = normalize_phone(payload.get("caller"), self.env) if external else ""
        uniqueid = (payload.get("uniqueid") or "").strip() or False
        if uniqueid:
            existing = Call.search([("pbx_pbx_uniqueid", "=", uniqueid)], limit=1)
            if existing:
                return {"ok": True, "call_id": existing.id, "duplicate": True}

        start = self._parse_when(payload.get("start")) or fields.Datetime.now()

        def _int(key):
            try:
                return max(int(float(payload.get(key) or 0)), 0)
            except (TypeError, ValueError):
                return 0

        duration = _int("duration") if answered else 0
        ring = _int("ring_seconds")
        after_hours = self._flag(payload.get("after_hours"))
        tags = (payload.get("tags") or "").strip()
        if after_hours is None:
            after_hours = (
                event == "after_hours"
                or "afterhours" in tags.lower().replace("_", "").replace("-", "")
                or (external and self._pbx_is_after_hours(start))
            )
        Users = env["res.users"]
        user = Users.browse()
        # click-to-call: [c2c] tags the CDR with C2C-<voip.call id>-<ext>
        c2c_call = Call.browse()
        m = re.search(r"C2C-(\d+)-(\d+)", tags)
        if m:
            c2c_call = Call.browse(int(m.group(1))).exists()
            if c2c_call and c2c_call.pbx_pbx_uniqueid:
                c2c_call = Call.browse()
            user = c2c_call.user_id or Users._pbx_find_by_extension(m.group(2))
            # the CDR of a click-to-call is the AGENT's leg (caller /
            # callee = the desk); the customer is the number that was clicked.
            # Without this, click-to-call never found its contact, lead or owner.
            if c2c_call and external:
                phone = normalize_phone(c2c_call.phone_number, self.env) or phone
        if not user and payload.get("user_id"):
            user = Users.browse(int(payload["user_id"])).exists()
        if not user and payload.get("endpoint"):
            # raw device number (browser 99136, analog 339) -> device owner
            user = Users._pbx_find_by_extension(payload["endpoint"])
        if not user and payload.get("extension"):
            user = Users._pbx_find_by_extension(payload["extension"])
        backfill = bool(self._flag(payload.get("backfill")))
        did = env["pbx.telephony.did"]._pbx_find(payload.get("did"))
        # a call with a known user gets a contact of that user's
        # companies only (another company's contact blanked their Odoo screen)
        partner = env["res.partner"]._pbx_find_by_phone(
            phone, companies=user.sudo().company_ids if user else None) if phone else None
        lead = self._pbx_find_lead(phone, partner) if external else None
        trunk = (payload.get("trunk") or "").strip()
        line = (payload.get("line") or "").strip().lower()
        if line not in dict(self.env["voip.call"]._fields["pbx_line"].selection):
            line = self._classify_line(direction, trunk, tags, did)
        recording = (payload.get("recording") or "").strip()
        caller_raw = (payload.get("caller") or "").strip()
        callee_raw = (payload.get("callee") or "").strip()
        if not external:
            # a colleague's hidden Odoo phone (99117) is shown and
            # redialled as their desk number (117); the raw numbers stay in
            # pbx_party_numbers
            Person = env["pbx.telephony.person"]
            hidden = Person._pbx_hidden_numbers()
            caller_raw = Person._pbx_visible_number(caller_raw, hidden)
            callee_raw = Person._pbx_visible_number(callee_raw, hidden)

        if answered:
            state = "terminated"
        elif direction == "outbound":
            state = "aborted"
        else:
            state = "missed"
        vals = {
            "phone_number": phone or caller_raw or "unknown",
            "type_call": "incoming" if direction == "inbound" else "outgoing",
            "partner_id": partner.id if partner else False,
            "pbx_pbx_uniqueid": uniqueid,
            "pbx_did_id": did.id or False,
            "pbx_duration": duration,
            "pbx_source": "pbx",
            "user_id": user.id or False,
            "pbx_direction": direction,
            "pbx_callee": callee_raw or False,
            "pbx_trunk": trunk or False,
            "pbx_line": line,
            "pbx_queue": (payload.get("queue") or "").strip() or False,
            "pbx_ring_seconds": ring,
            "pbx_disposition": disposition,
            "pbx_after_hours": bool(after_hours),
            "pbx_tags": tags or False,
            "pbx_recording_file": recording or False,
            "pbx_has_recording": bool(recording),
            # the connector links the caller's message (voicemail/<ctx>/<box>/<id>)
            "pbx_has_voicemail": disposition == "voicemail"
            and recording.startswith("voicemail/"),
            "pbx_lead_id": lead.id if lead else False,
            **(Call._pbx_extra_links(phone, partner) if external else {}),
            "pbx_team_id": (user.pbx_team_id or did.team_id).id or False,
            # our extensions on the call: who is a party (private recordings)
            "pbx_party_numbers": Call._pbx_party_numbers(
                payload.get("extension"), payload.get("endpoint"),
                m.group(2) if m else "", list(payload.get("rang") or []),
                payload.get("callee"), payload.get("caller") if not external else ""),
            "start_date": start if answered else False,
            "end_date": start + timedelta(seconds=duration) if answered else start,
        }

        # Link to the softphone's own voip.call row when the same call was
        # handled in the browser, instead of logging it twice.
        call = c2c_call
        # a click-to-call with a DID fixed by the caller (not the
        # Call API, which uses the next-call DID) leaves the next-call DID alone
        fixed_did = bool(c2c_call and c2c_call.pbx_did_id and not c2c_call.pbx_api_key_id)
        if not call and user and external and phone:
            # the browser softphone logged it too (same user, same number,
            # within 60 s of the PBX start, allowing for the ring time)
            candidates = Call.search(
                [
                    ("user_id", "=", user.id),
                    ("pbx_pbx_uniqueid", "=", False),
                    ("create_date", ">=", start - timedelta(seconds=60)),
                    ("create_date", "<=", start + timedelta(seconds=ring + 60)),
                ],
                order="create_date desc",
            )
            call = candidates.filtered(
                lambda c: normalize_phone(c.phone_number, self.env) == phone
            )[:1]
        vals["state"] = state  # the PBX record is authoritative
        if call:
            vals.pop("phone_number")
            if call.pbx_source == "click_to_call":
                vals.pop("pbx_source")
                if not vals["pbx_did_id"]:
                    vals.pop("pbx_did_id")  # keep the line the Call API chose
            call.write(vals)
        else:
            call = Call.create(vals)
        if call.pbx_api_key_id:
            # Call API: tell the app the call is over (webhook, sent by cron)
            call._pbx_api_queue_webhook()

        if direction == "outbound" and user and user.pbx_outbound_did_id and not fixed_did:
            # FreePBX may not have asked /outbound_cid: the next-call DID is
            # used up by this call either way.
            user._pbx_consume_outbound_did()
        result = {"ok": True, "call_id": call.id, "affinity_id": 0, "activity_id": 0}
        if not external:
            return result
        # staff numbers never become "last spoke to"
        attempts = not self._get_setting("affinity_answered_only")
        staff = self._pbx_is_staff_phone(phone)
        Affinity = env["pbx.telephony.affinity"]
        if answered:
            if user and phone and not staff and (duration >= self._get_setting("min_talk_seconds")
                                   or (attempts and direction == "outbound")):
                aff = Affinity._pbx_touch(
                    phone, user, start, direction, partner=partner, call=call,
                    duration=duration,
                )
                result["affinity_id"] = aff.id
        elif direction == "outbound":
            # the agent who called owns the customer even when they
            # did not pick up, so the customer's call-back comes to that agent
            if attempts and user and phone and not staff:
                result["affinity_id"] = Affinity._pbx_touch(
                    phone, user, start, "outbound", partner=partner, call=call, duration=0).id
        elif direction == "inbound":
            owner = Users.browse()
            if payload.get("owner_user_id"):
                owner = Users.browse(int(payload["owner_user_id"])).exists()
            owner_is_person = bool(owner)  # not a team/DID fallback
            if not owner:
                # the device(s) the PBX actually rang (e.g. a desk whose
                # analog phone did not answer) - only if that is one person
                rang = Users.browse()
                for ext in payload.get("rang") or []:
                    rang |= Users._pbx_find_by_extension(str(ext))
                if len(rang) == 1:
                    owner = rang
                    owner_is_person = True
            if not owner:
                routed = self.resolve(phone, payload.get("did"))
                owner = Users.browse(routed.get("owner_user_id") or 0).exists()
                owner_is_person = bool(owner)
            if not owner and did:
                owner = did.user_id or did.team_id.user_id
            if owner:
                call.write(
                    {
                        "user_id": owner.id,
                        "pbx_team_id": (owner.pbx_team_id or did.team_id).id or False,
                    }
                )
                if not backfill:  # no call-back tasks for old history
                    activity = self._create_missed_activity(
                        owner, partner, call,
                        "voicemail" if call.pbx_has_voicemail
                        else "after_hours" if after_hours else "missed",
                    )
                    result["activity_id"] = activity.id
                # the customer's next call goes to this same person
                # (not when a shared line just fell back to its owner/leader)
                if attempts and owner_is_person and phone and not staff:
                    result["affinity_id"] = Affinity._pbx_touch(
                        phone, owner, start, "inbound", partner=partner, call=call, duration=0).id
        call._pbx_link_callbacks()
        if not backfill:
            call._pbx_log_on_records()
            if direction == "inbound" and not answered:
                call._pbx_bus_missed()  # Odoo phone badge
        return result

    @api.model
    def _parse_when(self, value):
        if not value:
            return None
        try:
            if str(value).replace(".", "", 1).isdigit():
                return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(
                    tzinfo=None
                )
            return fields.Datetime.to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None

    @api.model
    def _call_activity_type(self):
        env = self.env(su=True)
        act_type = env.ref("mail.mail_activity_data_call", raise_if_not_found=False)
        if not act_type:
            act_type = env["mail.activity.type"].search(
                [("category", "=", "phonecall")], limit=1
            )
        return act_type or env.ref("mail.mail_activity_data_todo")

    @api.model
    def _create_missed_activity(self, owner, partner, call, event):
        env = self.env(su=True)
        record = partner if partner else call
        # the party's own salesperson (POC) gets the call-back, not the colleague whose line was dialled
        poc = call.pbx_lead_id.user_id or (partner.user_id if partner else owner)
        if poc.active and not poc.share:
            owner = poc
        act_type = self._call_activity_type()
        model_id = env["ir.model"]._get_id(record._name)
        Activity = env["mail.activity"]
        existing = Activity.search(
            [
                ("res_model_id", "=", model_id),
                ("res_id", "=", record.id),
                ("user_id", "=", owner.id),
                ("activity_type_id", "=", act_type.id),
            ],
            limit=1,
        )
        label = {"after_hours": "After-hours call", "voicemail": "Voicemail"}.get(
            event, "Missed call"
        )
        text = f"{label} from {call.phone_number}"
        if call.pbx_did_id:
            text += f" on {call.pbx_did_id.display_name}"
        note = escape(text)
        if event == "voicemail" and call._pbx_recording_playable_by(owner):
            note += Markup(
                ' (<a href="/pbx_telephony/recording/%s" target="_blank">play message</a>)'
            ) % call.id
        if existing:
            # One open call-back per customer and owner; just note the retry.
            existing.note = Markup(existing.note or "") + Markup("<p>%s</p>") % note
            return existing
        return Activity.create(
            {
                "res_model_id": model_id,
                "res_id": record.id,
                "activity_type_id": act_type.id,
                "summary": f"Call back {partner.name if partner else call.phone_number}",
                "note": Markup("<p>%s</p>") % note,
                "user_id": owner.id,
                "date_deadline": fields.Date.context_today(self),
            }
        )
