# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""KPIs for the telephony dashboard.

Everything is read as the CURRENT user, so voip.call record rules apply:
agents get their own numbers, managers everything.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models
from odoo.exceptions import AccessError


class PbxTelephonyReport(models.AbstractModel):
    _name = "pbx.telephony.report"
    _description = "Telephony KPIs"

    @api.model
    def _period_bounds(self, period):
        tz = ZoneInfo(self.env["pbx.telephony.router"]._pbx_tz())
        today = datetime.now(tz).date()
        if period == "yesterday":  # the whole of yesterday, local time
            start_local = datetime.combine(today - timedelta(days=1), time.min, tzinfo=tz)
            end_local = datetime.combine(today, time.min, tzinfo=tz)
            to_utc = lambda d: d.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)  # noqa: E731
            return to_utc(start_local), to_utc(end_local)
        if period == "week":
            start = today - timedelta(days=today.weekday())
        elif period == "month":
            start = today.replace(day=1)
        elif period == "30d":
            start = today - timedelta(days=29)
        else:
            start = today
        start_local = datetime.combine(start, time.min, tzinfo=tz)
        start_utc = start_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        return start_utc, fields.Datetime.now() + timedelta(minutes=1)

    # ------------------------------------------------------------------
    # shared helpers
    # ------------------------------------------------------------------
    @api.model
    def _pbx_check_dashboard(self):
        """The cross-team boards (timeline, telecallers, phone board) are for
        the Dashboard & Phone Board group only."""
        if not (self.env.su or self.env.user.has_group("pbx_telephony.group_dashboard")):
            raise AccessError(_("This needs the 'Telephony Dashboard & Phone Board' right."))

    @api.model
    def _pbx_local_days(self, date_from, date_to=None, max_days=31):
        """Two local dates (either order, inclusive, at most ``max_days``)
        -> (first day, last day, UTC start, UTC end) in the calendar's time zone."""
        tz = ZoneInfo(self.env["pbx.telephony.router"]._pbx_tz())
        d_from = fields.Date.to_date(date_from) or datetime.now(tz).date()
        d_to = fields.Date.to_date(date_to) or d_from
        d_from, d_to = min(d_from, d_to), max(d_from, d_to)
        d_to = min(d_to, d_from + timedelta(days=max_days - 1))

        def to_utc(day):
            return datetime.combine(day, time.min, tzinfo=tz).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

        return d_from, d_to, to_utc(d_from), to_utc(d_to + timedelta(days=1))

    @staticmethod
    def _pbx_is_answered(disposition, state):
        """A call counts as answered when the PBX said so, or (no disposition,
        e.g. an Odoo phone call) when it ended normally."""
        return (disposition or "") == "answered" or (not disposition and state == "terminated")

    @api.model
    def _pbx_charts(self, period, base, start, end):
        """data for the dashboard charts (local time buckets).

        trend: per hour (today) or per day: in_answered / in_missed /
        outbound / internal, each bucket with its UTC start/end so a click
        can open exactly those calls. hours: calls per hour of the day.
        results: external calls per disposition."""
        tz = ZoneInfo(self.env["pbx.telephony.router"]._pbx_tz())
        utc = ZoneInfo("UTC")
        # hourly when the window is one day (today, yesterday, or one day
        # picked by a crossfilter click), else per day
        hourly = (end - start) <= timedelta(days=1, minutes=1)
        rows = self.env["voip.call"].search_read(
            base, ["pbx_date", "pbx_direction", "pbx_disposition"], order="pbx_date")
        # buckets, also the empty ones so the axis has no gaps
        start_local = start.replace(tzinfo=utc).astimezone(tz)
        end_local = end.replace(tzinfo=utc).astimezone(tz)
        step = timedelta(hours=1) if hourly else timedelta(days=1)
        cur = start_local.replace(minute=0, second=0, microsecond=0)
        if not hourly:
            cur = cur.replace(hour=0)
        buckets = {}
        while cur < end_local:
            buckets[cur] = {"label": cur.strftime("%H:00" if hourly else "%d %b"),
                            "start": fields.Datetime.to_string(cur.astimezone(utc).replace(tzinfo=None)),
                            "end": fields.Datetime.to_string((cur + step).astimezone(utc).replace(tzinfo=None)),
                            "in_answered": 0, "in_missed": 0, "outbound": 0, "internal": 0}
            cur += step
        hours = [{"hour": h, "label": f"{h:02d}", "inbound": 0, "outbound": 0} for h in range(24)]
        results = {}
        for row in rows:
            when = row["pbx_date"]
            if not when:
                continue
            local = when.replace(tzinfo=utc).astimezone(tz)
            key = local.replace(minute=0, second=0, microsecond=0)
            if not hourly:
                key = key.replace(hour=0)
            bucket = buckets.get(key)
            direction = row["pbx_direction"]
            answered = row["pbx_disposition"] == "answered"
            if bucket:
                if direction == "inbound":
                    bucket["in_answered" if answered else "in_missed"] += 1
                elif direction in ("outbound", "internal"):
                    bucket[direction] += 1
            if direction in ("inbound", "outbound"):
                hours[local.hour][direction] += 1
                disp = row["pbx_disposition"] or "other"
                results[disp] = results.get(disp, 0) + 1
        labels = dict(self.env["voip.call"]._fields["pbx_disposition"].selection)
        return {
            "hourly": hourly,
            "trend": list(buckets.values()),
            "hours": hours,
            "results": [{"key": k, "label": labels.get(k, _("Other")), "calls": n}
                        for k, n in sorted(results.items(), key=lambda kv: -kv[1])],
        }

    # crossfilter. A click on a chart element or a table row adds
    # one of these; every KPI, chart and table is then computed on the calls
    # that match all of them, and "Open calls" opens exactly those calls.
    KINDS = {
        "inbound": [("pbx_direction", "=", "inbound")],
        "in_answered": [("pbx_direction", "=", "inbound"), ("pbx_disposition", "=", "answered")],
        "in_missed": [("pbx_direction", "=", "inbound"), ("pbx_disposition", "!=", "answered")],
        "outbound": [("pbx_direction", "=", "outbound")],
        "internal": [("pbx_direction", "=", "internal")],
    }

    @api.model
    def _pbx_filter_domain(self, start, end, filters):
        """(start, end, domain) for the period narrowed by the crossfilters."""
        f = filters or {}
        if f.get("date_from") and f.get("date_to"):
            start = max(start, fields.Datetime.to_datetime(f["date_from"]))
            end = min(end, fields.Datetime.to_datetime(f["date_to"]))
        # agent legs / duplicates are not calls of their own
        dom = [("pbx_date", ">=", start), ("pbx_date", "<", end), ("pbx_is_leg", "=", False)]
        dom += self.KINDS.get(f.get("kind") or "", [])
        if f.get("disposition"):
            dom.append(("pbx_disposition", "=", False if f["disposition"] == "other" else f["disposition"]))
            dom.append(("pbx_direction", "in", ["inbound", "outbound"]))
        if f.get("user_id"):
            dom.append(("user_id", "=", int(f["user_id"])))
        if f.get("did_id"):
            dom.append(("pbx_did_id", "=", int(f["did_id"])))
        if f.get("line"):
            dom.append(("pbx_line", "=", False if f["line"] == "other" else f["line"]))
        if f.get("phone"):
            dom.append(("phone_number", "=", f["phone"]))
        # Phone User department (0 = calls without one)
        if f.get("department_id") is not None:
            dom.append(("pbx_department_id", "=", int(f["department_id"]) or False))
        # team (a call without a team counts for its agent's team) and hour of
        # the day (local) cannot be a plain domain: narrow to the matching ids
        if "team_id" in f and f["team_id"] is not None or f.get("hour") is not None:
            tz = ZoneInfo(self.env["pbx.telephony.router"]._pbx_tz())
            utc = ZoneInfo("UTC")
            want_team = int(f["team_id"]) if f.get("team_id") is not None else None
            want_hour = int(f["hour"]) if f.get("hour") is not None else None
            # three columns per call instead of whole records, and
            # each agent's team looked up once
            rows = self.env["voip.call"].search_read(dom, ["pbx_date", "pbx_team_id", "user_id"])
            user_team = {}
            if want_team is not None:
                users = self.env["res.users"].sudo().browse({r["user_id"][0] for r in rows if r["user_id"]})
                user_team = {u.id: u.pbx_team_id.id or 0 for u in users}
            ids = []
            for r in rows:
                if want_team is not None:
                    team = r["pbx_team_id"][0] if r["pbx_team_id"] else \
                        user_team.get(r["user_id"][0] if r["user_id"] else 0, 0)
                    if team != want_team:
                        continue
                if want_hour is not None and r["pbx_date"]:
                    if r["pbx_date"].replace(tzinfo=utc).astimezone(tz).hour != want_hour:
                        continue
                ids.append(r["id"])
            dom = [("id", "in", ids)]
        return start, end, dom

    @api.model
    def get_dashboard(self, period="today", team_id=False, filters=None):
        Call = self.env["voip.call"]
        start, end = self._period_bounds(period)
        filters = dict(filters or {})
        if team_id and "team_id" not in filters:
            filters["team_id"] = int(team_id)
        start, end, base = self._pbx_filter_domain(start, end, filters)
        ext = base + [("pbx_direction", "!=", "internal")]
        inbound = ext + [("pbx_direction", "=", "inbound")]
        answered_in = inbound + [("pbx_disposition", "=", "answered")]

        def avg(domain, field):
            rows = Call._read_group(domain, [], [f"{field}:avg"])
            return round(rows[0][0] or 0, 1) if rows else 0

        # one grouped query for the counts (was ten search_count);
        # the call-back percentages are 0 or 100 per call, so their sum / 100
        # is the number of calls called back in time
        n = dict.fromkeys(("inbound", "outbound", "internal", "answered", "missed",
                           "not_called_back", "after_hours"), 0)
        cb_1h = cb_day = 0.0
        for direction, disposition, is_missed, called_back, after_hours, cnt, sum_1h, sum_day in \
                Call._read_group(base, ["pbx_direction", "pbx_disposition", "pbx_is_missed",
                                        "pbx_called_back", "pbx_after_hours"],
                                 ["__count", "pbx_callback_1h_pct:sum",
                                  "pbx_callback_same_day_pct:sum"]):
            if direction in ("inbound", "outbound", "internal"):
                n[direction] += cnt
            if direction != "inbound":
                continue
            n["answered"] += cnt if disposition == "answered" else 0
            n["after_hours"] += cnt if after_hours else 0
            if is_missed == 1:
                n["missed"] += cnt
                n["not_called_back"] += 0 if called_back else cnt
                cb_1h += sum_1h or 0
                cb_day += sum_day or 0
        kpis = {
            "inbound": n["inbound"],
            "outbound": n["outbound"],
            "internal": n["internal"],
            "answered": n["answered"],
            "answered_pct": round(100.0 * n["answered"] / n["inbound"], 1) if n["inbound"] else 0,
            "missed": n["missed"],
            "not_called_back": n["not_called_back"],
            "callback_1h": round(cb_1h / 100),
            "callback_same_day": round(cb_day / 100),
            "avg_ring": avg(answered_in, "pbx_ring_seconds"),
            "avg_talk": avg(ext + [("pbx_disposition", "=", "answered")], "pbx_duration"),
            "after_hours": n["after_hours"],
        }

        agents = []
        for user, direction, disposition, n, talk in Call._read_group(
            ext + [("user_id", "!=", False)],
            ["user_id", "pbx_direction", "pbx_disposition"],
            ["__count", "pbx_duration:sum"],
        ):
            row = next((a for a in agents if a["user_id"] == user.id), None)
            if not row:
                row = {"user_id": user.id, "name": user.name, "inbound": 0,
                       "outbound": 0, "answered": 0, "missed": 0, "talk": 0}
                agents.append(row)
            row[direction] = row.get(direction, 0) + n
            if disposition == "answered":
                row["answered"] += n
                row["talk"] += talk or 0
            elif direction == "inbound":
                row["missed"] += n
        agents.sort(key=lambda r: -(r["inbound"] + r["outbound"]))

        # per DID incoming / outgoing calls and talk time, and the total
        dids = {}
        for did, direction, n, talk in Call._read_group(
            ext + [("pbx_did_id", "!=", False)], ["pbx_did_id", "pbx_direction"],
            ["__count", "pbx_duration:sum"],
        ):
            row = dids.setdefault(did.id, {
                "did_id": did.id, "name": did.sudo().display_name, "state": did.sudo().state,
                "in_calls": 0, "in_talk": 0, "out_calls": 0, "out_talk": 0})
            side = "in" if direction == "inbound" else "out"
            row[f"{side}_calls"] += n
            row[f"{side}_talk"] += talk or 0
        dids = list(dids.values())
        for row in dids:
            row["calls"] = row["in_calls"] + row["out_calls"]
            row["talk"] = row["in_talk"] + row["out_talk"]
        dids.sort(key=lambda r: -r["calls"])

        # per Phone User department (was: CRM team), internal and
        # external (in / out) calls. The call's department is its agent's, or
        # for desk calls the owner of our extension on the call.
        departments = {}
        for dept, direction, n, talk in Call._read_group(
            base, ["pbx_department_id", "pbx_direction"], ["__count", "pbx_duration:sum"],
        ):
            key = dept.id or 0
            row = departments.setdefault(key, {
                "department_id": key,
                "name": dept.sudo().name if dept else _("No department"),
                "internal": 0, "internal_talk": 0, "inbound": 0, "inbound_talk": 0,
                "outbound": 0, "outbound_talk": 0})
            if direction in ("internal", "inbound", "outbound"):
                row[direction] += n
                row[f"{direction}_talk"] += talk or 0
        departments = list(departments.values())
        for row in departments:
            row["external"] = row["inbound"] + row["outbound"]
            row["external_talk"] = row["inbound_talk"] + row["outbound_talk"]
            row["total"] = row["external"] + row["internal"]
        departments.sort(key=lambda r: (r["department_id"] == 0, -r["total"]))

        callers = []
        for phone, partner, n in Call._read_group(
            inbound, ["phone_number", "partner_id"], ["__count"], order="__count desc",
            limit=10,
        ):
            callers.append({"phone": phone, "partner": partner.sudo().display_name or "", "calls": n})

        lines = [
            {"line": line or "other", "calls": n}
            for line, n in Call._read_group(ext, ["pbx_line"], ["__count"])
        ]
        charts = self._pbx_charts(period, base, start, end)
        return {
            "charts": charts,
            "period": period,
            "start": fields.Datetime.to_string(start),
            "end": fields.Datetime.to_string(end),
            "filters": filters,
            # the calls behind every number on the page (drill down)
            "domain": base,
            "kpis": kpis,
            "agents": agents,
            "dids": dids,
            "departments": departments,
            "top_callers": callers,
            "lines": lines,
            # every team's calls (record rule) for the Dashboard group
            "is_manager": self.env.user.has_group("pbx_telephony.group_dashboard"),
            "numbers": [
                {"number": g.number, "name": g.name, "kind": "chat group"}
                for g in self.env["pbx.telephony.chat_group"].search([])
            ]
            + [
                {"number": c.number, "name": c.name, "kind": "conference"}
                for c in self.env["pbx.telephony.conference"].search([])
            ],
        }

    # ------------------------------------------------------------------
    # call timeline - every call of every
    # Phone User as a bar in time, rows grouped by department
    # ------------------------------------------------------------------
    TIMELINE_MAX_DAYS = 31
    TIMELINE_MAX_CALLS = 30000

    @api.model
    def _pbx_timeline_people(self):
        """(user id -> row, number -> row) over every Phone User (archived
        ones too: a leaver's old calls stay theirs); an active one wins."""
        by_user, by_number = {}, {}
        Person = self.env["pbx.telephony.person"].sudo().with_context(active_test=False)
        for p in Person.search([], order="active desc, id"):
            row = {"key": f"p{p.id}", "name": p.name, "dept_id": p.department_id.id or 0,
                   "dept": p.department_id.name or ""}
            if p.user_id:
                by_user.setdefault(p.user_id.id, row)
            for number in p._pbx_numbers().values():
                by_number.setdefault(number, row)
        return by_user, by_number

    @api.model
    def get_timeline(self, date_from, date_to=False, scope="all"):
        """Calls between two local dates (inclusive, at most a month) for
        the timeline: departments -> people -> calls. Each call is
        [id, start (epoch s), ring s, talk s, kind, other party]; kind is
        in / out / missed / busy / noans (outgoing, not answered), seen
        from that person. An internal call shows on both people's rows.
        scope: all | external | internal. Read as the current user (record
        rules apply)."""
        self._pbx_check_dashboard()
        tz = ZoneInfo(self.env["pbx.telephony.router"]._pbx_tz())
        utc = ZoneInfo("UTC")
        d_from, d_to, start, end = self._pbx_local_days(date_from, date_to, self.TIMELINE_MAX_DAYS)
        domain = [("pbx_date", ">=", start), ("pbx_date", "<", end), ("pbx_is_leg", "=", False)]
        if scope == "external":
            domain.append(("pbx_direction", "in", ["inbound", "outbound"]))
        elif scope == "internal":
            domain.append(("pbx_direction", "=", "internal"))
        Call = self.env["voip.call"]
        calls = Call.search_read(
            domain,
            ["pbx_date", "pbx_direction", "pbx_disposition", "pbx_ring_seconds",
             "pbx_duration", "user_id", "phone_number", "pbx_callee", "pbx_party_numbers",
             "partner_id"],
            order="pbx_date", limit=self.TIMELINE_MAX_CALLS,
        )
        by_user, by_number = self._pbx_timeline_people()
        rows = {}
        names = {}  # user id -> name, for agents without a Phone User

        def row_for(user_id=None, numbers=()):
            row = by_user.get(user_id) if user_id else None
            row = row or next((by_number[n] for n in numbers if n in by_number), None)
            if not row:
                if user_id:
                    row = {"key": f"u{user_id}", "name": names.get(user_id) or str(user_id),
                           "dept_id": 0, "dept": ""}
                else:
                    num = next(iter(numbers), "")
                    if not num:
                        return None
                    row = {"key": f"n{num}", "name": _("Ext %s", num), "dept_id": 0, "dept": ""}
            return rows.setdefault(row["key"], dict(row, calls=[]))

        def add(row, call, kind, other):
            if row is None:
                return
            when = call["pbx_date"].replace(tzinfo=utc).timestamp()
            row["calls"].append([call["id"], int(when), call["pbx_ring_seconds"] or 0,
                                 call["pbx_duration"] or 0, kind, other or ""])

        for call in calls:
            if call["user_id"]:
                names[call["user_id"][0]] = call["user_id"][1]
            direction = call["pbx_direction"]
            disp = call["pbx_disposition"] or ""
            answered = disp == "answered"
            busy = disp == "busy"
            party = (call["pbx_party_numbers"] or "").split()
            phone = (call["phone_number"] or "").strip()
            callee = (call["pbx_callee"] or "").strip()
            user_id = call["user_id"][0] if call["user_id"] else None
            if direction == "internal":
                caller_row = row_for(numbers=[phone]) if phone else None
                callee_row = row_for(numbers=[callee]) if callee else None
                if caller_row is None and callee_row is None:
                    caller_row = row_for(user_id, party)
                add(caller_row, call, "busy" if busy else "out" if answered else "noans",
                    callee_row["name"] if callee_row else callee)
                if callee_row is not None and callee_row is not caller_row:
                    add(callee_row, call, "busy" if busy else "in" if answered else "missed",
                        caller_row["name"] if caller_row else phone)
                continue
            other = call["partner_id"][1] if call["partner_id"] else phone
            if direction == "inbound":
                kind = "busy" if busy else "in" if answered else "missed"
            else:
                kind = "busy" if busy else "out" if answered else "noans"
            add(row_for(user_id, party), call, kind, other)

        departments = {}
        for row in rows.values():
            dept = departments.setdefault(row["dept_id"], {
                "id": row["dept_id"], "name": row["dept"] or _("No department"), "rows": []})
            dept["rows"].append({"key": row["key"], "name": row["name"], "calls": row["calls"]})
        out = sorted(departments.values(), key=lambda d: (d["id"] == 0, d["name"].lower()))
        for dept in out:
            dept["rows"].sort(key=lambda r: r["name"].lower())
        return {
            "date_from": fields.Date.to_string(d_from),
            "date_to": fields.Date.to_string(d_to),
            "start": int(start.replace(tzinfo=utc).timestamp()),
            "end": int(end.replace(tzinfo=utc).timestamp()),
            "tz": str(tz),
            "scope": scope,
            "departments": out,
            "calls": len(calls),
            "truncated": len(calls) >= self.TIMELINE_MAX_CALLS,
        }
