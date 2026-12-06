# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""My Phone: one page, mainly for mobile,
with my call history, who to call next and my contacts.

Decisions: every user sees only their OWN calls (managers
too; they keep the dashboards); "To call" = missed and not called back, call
activities due, my unanswered calls of today. All reads run as the user, so
record rules apply on top of the user_id filters below.
"""
from datetime import datetime, time, timedelta

import pytz

from odoo import _, api, fields, models

RETRY_DISPOSITIONS = ("missed", "busy", "failed")
CALL_LIMIT_MAX = 100


class PbxTelephonyMyPhone(models.AbstractModel):
    _name = "pbx.telephony.my.phone"
    _description = "My Phone page (history, to call, contacts)"

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @api.model
    def _today_start_utc(self):
        """Midnight today in the user's timezone, as naive UTC."""
        tz = pytz.timezone(self.env.user.tz or "UTC")
        local = datetime.combine(fields.Datetime.now().replace(tzinfo=pytz.utc).astimezone(tz).date(),
                                 time.min)
        return tz.localize(local).astimezone(pytz.utc).replace(tzinfo=None)

    @api.model
    def _my_calls_domain(self):
        return [("user_id", "=", self.env.uid), ("pbx_is_leg", "=", False)]

    @api.model
    def _readable_lead(self, lead):
        """The lead if the user may read it, else an empty recordset (users
        without CRM rights, or a lead of another team)."""
        if not lead or not self.env["crm.lead"].has_access("read"):
            return self.env["crm.lead"]
        return lead._filtered_access("read")

    @api.model
    def _call_row(self, call, hidden):
        Person = self.env["pbx.telephony.person"]
        number = Person._pbx_visible_number(call.phone_number, hidden)
        # only a contact I may read
        partner = call._pbx_readable_partner()
        if partner:
            name = partner.display_name
        else:
            name = call.env["voip.call"].pbx_caller_name(number)["name"]
        lead = self._readable_lead(call.pbx_lead_id)
        direction = call.pbx_direction or (
            "inbound" if call.type_call == "incoming" else "outbound")
        return {
            "id": call.id,
            "date": fields.Datetime.to_string(call.pbx_date or call.create_date),
            "direction": direction,
            "missed": bool(call.pbx_is_missed),
            "answered": (call.pbx_disposition == "answered"
                         or (not call.pbx_disposition and bool(call.start_date))),
            "disposition": call.pbx_disposition or "",
            "duration": call.pbx_duration or 0,
            "name": name or "",
            "number": number or "",
            "partner_id": partner.id or False,
            "lead_id": lead.id or False,
            "lead_name": lead.display_name or "",
            "can_play": bool(call.pbx_can_play_recording),
            "voicemail": bool(call.pbx_has_voicemail),
            "called_back": bool(call.pbx_callback_call_id),
        }

    # ------------------------------------------------------------------
    # page data
    # ------------------------------------------------------------------
    @api.model
    def get_summary(self):
        """Today's figures and the three To call lists, most urgent first."""
        Call = self.env["voip.call"]
        hidden = self.env["pbx.telephony.person"]._pbx_hidden_numbers()
        start = self._today_start_utc()
        today = Call.search(self._my_calls_domain() + [("pbx_date", ">=", start)])

        missed = Call.search(Call._pbx_missed_domain() + [("pbx_is_leg", "=", False)],
                             order="pbx_date desc", limit=50)
        # one row per number: the newest missed call, with how often they rang
        missed_rows, seen = [], {}
        for call in missed:
            key = call.phone_number or f"call-{call.id}"
            if key in seen:
                seen[key]["count"] += 1
                continue
            row = dict(self._call_row(call, hidden), count=1)
            seen[key] = row
            missed_rows.append(row)

        activities = self._call_activities()
        retry = self._retry_rows(start, hidden)
        talk = sum(today.mapped("pbx_duration"))
        return {
            "kpis": {
                "calls_today": len(today),
                "talk_seconds": talk,
                "missed_open": len(missed_rows),
                "to_call": len(missed_rows) + len(activities) + len(retry),
            },
            "missed": missed_rows,
            "activities": activities,
            "retry": retry,
            "today": fields.Date.to_string(fields.Date.context_today(self)),
        }

    @api.model
    def _call_activities(self):
        """My Call activities due today or overdue (records I may read)."""
        types = self.env["mail.activity.type"].search([("category", "=", "phonecall")])
        if not types:
            return []
        acts = self.env["mail.activity"].search([
            ("user_id", "=", self.env.uid),
            ("activity_type_id", "in", types.ids),
            ("date_deadline", "<=", fields.Date.context_today(self)),
        ], order="date_deadline, id", limit=50)
        today = fields.Date.context_today(self)
        rows = []
        for act in acts:
            record = self.env[act.res_model].browse(act.res_id)
            if not record._filtered_access("read"):
                continue
            partner = act.main_partner_id
            number = (partner.mobile or partner.phone) if partner else ""
            rows.append({
                "id": act.id,
                "name": partner.display_name if partner else (act.res_name or ""),
                "number": number or "",
                "partner_id": partner.id if partner else False,
                "summary": act.summary or act.activity_type_id.name or "",
                "res_model": act.res_model,
                "res_id": act.res_id,
                "res_name": act.res_name or "",
                "overdue_days": (today - act.date_deadline).days,
            })
        return rows

    @api.model
    def _retry_rows(self, start, hidden):
        """My outgoing calls of today nobody answered, one row per number,
        unless that number was reached later today (by anyone)."""
        Call = self.env["voip.call"]
        failed = Call.search(self._my_calls_domain() + [
            ("pbx_date", ">=", start),
            ("pbx_direction", "=", "outbound"),
            ("pbx_disposition", "in", RETRY_DISPOSITIONS),
            ("phone_number", "!=", False),
        ], order="pbx_date desc", limit=200)
        if not failed:
            return []
        numbers = list(set(failed.mapped("phone_number")))
        reached = Call.sudo().search([
            ("pbx_date", ">=", start),
            ("phone_number", "in", numbers),
            ("pbx_disposition", "=", "answered"),
        ])
        last_ok = {}
        for call in reached:
            when = call.pbx_date
            if when and (call.phone_number not in last_ok or when > last_ok[call.phone_number]):
                last_ok[call.phone_number] = when
        rows, seen = [], {}
        for call in failed:  # newest first
            num = call.phone_number
            if num in seen:
                seen[num]["tries"] += 1
                continue
            if num in last_ok and last_ok[num] >= call.pbx_date:
                seen[num] = {"tries": 0}  # reached after the last try: skip the number
                continue
            row = dict(self._call_row(call, hidden), tries=1)
            seen[num] = row
            rows.append(row)
        return rows[:30]

    @api.model
    def get_calls(self, call_filter="all", search="", offset=0, limit=40):
        """My calls, newest first. call_filter: all | missed | inbound | outbound."""
        Call = self.env["voip.call"]
        domain = self._my_calls_domain()
        if call_filter == "missed":
            domain += [("pbx_is_missed", "=", 1)]
        elif call_filter in ("inbound", "outbound"):
            domain += [("pbx_direction", "=", call_filter)]
        search = (search or "").strip()
        if search:
            terms = [("phone_number", "ilike", search), ("partner_id.name", "ilike", search)]
            if self.env["crm.lead"].has_access("read"):
                terms.append(("pbx_lead_id.name", "ilike", search))
            domain += ["|"] * (len(terms) - 1) + terms
        limit = max(1, min(int(limit or 40), CALL_LIMIT_MAX))
        calls = Call.search(domain, offset=max(0, int(offset or 0)), limit=limit + 1,
                            order="pbx_date desc, id desc")
        hidden = self.env["pbx.telephony.person"]._pbx_hidden_numbers()
        return {
            "calls": [self._call_row(c, hidden) for c in calls[:limit]],
            "has_more": len(calls) > limit,
        }

    # ------------------------------------------------------------------
    # contacts (filters)
    # ------------------------------------------------------------------
    @api.model
    def _my_partner_ids(self):
        """Customers I own in Customer Ownership or where I am the salesperson."""
        aff = self.env["pbx.telephony.affinity"].search(
            [("user_id", "=", self.env.uid), ("partner_id", "!=", False)],
            order="last_contact desc", limit=1000)
        ids = set(aff.mapped("partner_id").ids)
        ids |= set(self.env["res.partner"].search(
            [("user_id", "=", self.env.uid), "|", ("phone", "!=", False), ("mobile", "!=", False)],
            limit=2000).ids)
        return ids

    @api.model
    def _my_last_calls(self, partner_ids=None):
        """{partner id: my newest call date} (my own calls only)."""
        domain = self._my_calls_domain() + [("partner_id", "!=", False)]
        if partner_ids is not None:
            domain += [("partner_id", "in", list(partner_ids))]
        rows = self.env["voip.call"]._read_group(domain, ["partner_id"], ["pbx_date:max"])
        return {partner.id: last for partner, last in rows if last}

    @api.model
    def get_contact_filter_options(self):
        """Choices for the Contacts filters, from the data (tags and states that
        partners with a phone number actually use)."""
        Partner = self.env["res.partner"]
        phone = ["|", ("phone", "!=", False), ("mobile", "!=", False)]
        tags = [
            {"id": tag.id, "name": tag.display_name, "count": count}
            for tag, count in Partner._read_group(phone + [("category_id", "!=", False)],
                                                  ["category_id"], ["__count"])
            if count >= 5
        ]
        tags.sort(key=lambda t: -t["count"])
        states = [
            {"id": state.id, "name": state.name, "count": count}
            for state, count in Partner._read_group(phone + [("state_id", "!=", False)],
                                                    ["state_id"], ["__count"])
        ]
        states.sort(key=lambda t: -t["count"])
        return {
            "tags": tags[:8],
            "states": states[:40],
            "leads": self.env["crm.lead"].has_access("read"),
        }

    @api.model
    def get_contacts(self, scope="mine", search="", limit=40, filters=None):
        """Contacts with a phone number.

        scope: mine (my Customer Ownership + my salesperson customers) | all.
        filters: kind (all | tag:<id> | lead), last (any | week | quiet | never),
        state_id, sort (recent | name). Colleagues come from the phone
        directory on the client."""
        filters = filters or {}
        search = (search or "").strip()
        limit = max(1, min(int(limit or 40), CALL_LIMIT_MAX))
        kind = filters.get("kind") or "all"
        if kind == "lead":
            return self._lead_contacts(scope, search, limit, filters)
        Partner = self.env["res.partner"]
        domain = ["|", ("phone", "!=", False), ("mobile", "!=", False)]
        if scope == "mine":
            domain += [("id", "in", list(self._my_partner_ids()))]
        if search:
            domain += ["|", "|", "|", ("name", "ilike", search), ("phone", "ilike", search),
                       ("mobile", "ilike", search), ("parent_id.name", "ilike", search)]
        if kind.startswith("tag:"):
            domain += [("category_id", "in", [int(kind[4:])])]
        if filters.get("state_id"):
            domain += [("state_id", "=", int(filters["state_id"]))]
        last_call = self._my_last_calls()
        last = filters.get("last") or "any"
        now = fields.Datetime.now()
        if last == "week":
            domain += [("id", "in", [pid for pid, d in last_call.items()
                                     if d >= now - timedelta(days=7)])]
        elif last == "quiet":
            domain += [("id", "in", [pid for pid, d in last_call.items()
                                     if d < now - timedelta(days=30)])]
        elif last == "never":
            domain += [("id", "not in", list(last_call))]
        if filters.get("sort") == "name" or last == "never":
            partners = Partner.search(domain, limit=limit, order="name")
        else:
            # most recently called first, then the rest by name
            called = Partner.search(domain + [("id", "in", list(last_call))])
            called = called.sorted(lambda p: last_call[p.id], reverse=True)[:limit]
            rest = Partner.browse()
            if len(called) < limit:
                rest = Partner.search(domain + [("id", "not in", list(last_call))],
                                      limit=limit - len(called), order="name")
            partners = called | rest
        return [self._contact_row(p, last_call.get(p.id)) for p in partners]

    @api.model
    def _contact_row(self, partner, last_call):
        tags = partner.category_id[:2].mapped("name")
        place = ", ".join(x for x in (partner.city, partner.state_id.name) if x)
        return {
            "key": f"p{partner.id}",
            "partner_id": partner.id,
            "lead_id": False,
            "name": partner.display_name or "",
            "number": partner.mobile or partner.phone or "",
            "company": partner.parent_id.name or "",
            "tags": tags,
            "place": place,
            "last_contact": fields.Datetime.to_string(last_call) if last_call else False,
        }

    @api.model
    def _lead_contacts(self, scope, search, limit, filters):
        """My open leads / opportunities with a phone number (CRM rights needed)."""
        Lead = self.env["crm.lead"]
        if not Lead.has_access("read"):
            return []
        domain = ["|", ("phone", "!=", False), ("mobile", "!=", False)]
        if scope == "mine":
            domain += [("user_id", "=", self.env.uid)]
        if search:
            domain += ["|", "|", "|", ("name", "ilike", search), ("partner_name", "ilike", search),
                       ("phone", "ilike", search), ("mobile", "ilike", search)]
        if filters.get("state_id"):
            domain += [("state_id", "=", int(filters["state_id"]))]
        order = "name" if filters.get("sort") == "name" else "write_date desc"
        rows = []
        for lead in Lead.search(domain, limit=limit, order=order):
            place = ", ".join(x for x in (lead.city, lead.state_id.name) if x)
            rows.append({
                "key": f"l{lead.id}",
                "partner_id": lead.partner_id.id or False,
                "lead_id": lead.id,
                "name": lead.partner_name or lead.contact_name or lead.name or "",
                "number": lead.mobile or lead.phone or "",
                "company": lead.name if (lead.partner_name or lead.contact_name) else "",
                "tags": [lead.stage_id.name] if lead.stage_id else [],
                "place": place,
                "last_contact": False,
            })
        return rows

    @api.model
    def get_person(self, partner_id=False, number=""):
        """One contact for the detail panel: number, links and MY last calls with them."""
        Call = self.env["voip.call"]
        partner = self.env["res.partner"].browse(int(partner_id)).exists() if partner_id else None
        if partner:
            partner = partner._filtered_access("read")
        number = (number or "").strip()
        if partner and not number:
            number = partner.mobile or partner.phone or ""
        domain = self._my_calls_domain()
        if partner:
            domain += ["|", ("partner_id", "=", partner.id), ("phone_number", "=", number or "-")]
        elif number:
            domain += [("phone_number", "=", number)]
        else:
            return {}
        hidden = self.env["pbx.telephony.person"]._pbx_hidden_numbers()
        calls = Call.search(domain, order="pbx_date desc, id desc", limit=5)
        name = partner.display_name if partner else Call.pbx_caller_name(number)["name"]
        lead = self._readable_lead(calls.filtered("pbx_lead_id")[:1].pbx_lead_id)
        return {
            "partner_id": partner.id if partner else False,
            "name": name or number,
            "number": number,
            "company": partner.parent_id.name if partner and partner.parent_id else "",
            "lead_id": lead.id or False,
            "lead_name": lead.display_name or "",
            "calls": [self._call_row(c, hidden) for c in calls],
        }

    @api.model
    def done_activity(self, activity_id):
        """Tick on a Call activity: mark it done (as the user)."""
        act = self.env["mail.activity"].browse(int(activity_id)).exists()
        if not act or act.user_id != self.env.user:
            return False
        act.action_feedback(feedback=_("Done from My Phone"))
        return True
