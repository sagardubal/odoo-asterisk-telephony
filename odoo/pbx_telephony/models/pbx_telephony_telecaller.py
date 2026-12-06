# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Telecaller dashboard.

Exact counts for the telecallers: one row per real call (agent legs and the
Odoo phone's duplicates are left out, see voip.call pbx_is_leg), as two
funnels for Sankey diagrams.

Outbound (calls the telecallers place):
    Attempted -> Agent not reached | Dialled
    Dialled   -> Not connected (switched off / invalid / network) | Connected
    Connected -> Answered | Busy | No answer
    Answered  -> Talked 1 min + | Under 1 min
    Busy + No answer -> Reached later (an answered call with that number later
                        in the period) | Not reached
Inbound (customers calling the telecallers):
    Received  -> Answered | Missed
    Missed    -> Called back | Not called back
Every node carries the ids of its calls, so a click opens exactly those.
"""

from odoo import _, api, fields, models

from ..tools.phone import normalize_phone

LONG_TALK = 60  # seconds: "Talked 1 min +"


class PbxTelephonyReport(models.AbstractModel):
    _inherit = "pbx.telephony.report"

    @api.model
    def _pbx_telecaller_departments(self):
        return self.env["hr.department"].sudo().search([("name", "=ilike", "%tele%call%")])

    @api.model
    def _pbx_telecaller_bounds(self, period, date_from=None, date_to=None):
        if period == "custom" and date_from:
            return self._pbx_local_days(date_from, date_to, max_days=93)[2:]
        return self._period_bounds(period)

    def _pbx_outbound_class(self, call):
        """One outbound call -> (stage, result): stage agent / not_connected /
        connected; result answered / busy / noanswer (connected only)."""
        status = call["pbx_c2c_status"] or ""
        disp = call["pbx_disposition"] or ""
        if self._pbx_is_answered(disp, call["state"]):
            return "connected", "answered"
        if status.startswith("desk:") or status == "requested":
            return "agent", None
        if status == "customer:congestion" or disp == "failed":
            return "not_connected", None
        if disp == "busy" or status == "customer:busy":
            return "connected", "busy"
        return "connected", "noanswer"

    @api.model
    def get_telecaller_dashboard(self, period="today", date_from=False, date_to=False, user_id=False,
                                 department_id=False):
        self._pbx_check_dashboard()
        Person = self.env["pbx.telephony.person"].sudo()
        depts = self.env["hr.department"].sudo().browse(int(department_id)).exists() if department_id \
            else self._pbx_telecaller_departments()
        people = Person.search([("department_id", "in", depts.ids), ("user_id", "!=", False)])
        users = people.user_id
        if user_id:
            users = users.filtered(lambda u: u.id == int(user_id))
        start, end = self._pbx_telecaller_bounds(period, date_from, date_to)
        base = [("pbx_date", ">=", start), ("pbx_date", "<", end), ("pbx_is_leg", "=", False),
                ("user_id", "in", users.ids)]
        fields_ = ["user_id", "phone_number", "pbx_date", "pbx_direction", "pbx_disposition",
                   "pbx_c2c_status", "state", "pbx_duration", "pbx_ring_seconds",
                   "pbx_called_back", "pbx_callback_call_id"]
        Call = self.env["voip.call"]
        out = Call.search_read(base + [("pbx_direction", "=", "outbound")], fields_, order="pbx_date")
        inb = Call.search_read(base + [("pbx_direction", "=", "inbound")], fields_, order="pbx_date")

        node = {}

        def put(key, call_id):
            node.setdefault(key, []).append(call_id)

        # answered later in the period, per customer number (outbound or inbound)
        answered_at = {}  # customer number -> latest answered call
        all_numbers = set()  # different customer numbers, all telecallers together
        for c in out + inb:
            num = normalize_phone(c["phone_number"] or "", self.env)
            if num and self._pbx_is_answered(c["pbx_disposition"], c["state"]):
                answered_at[num] = max(answered_at.get(num, c["pbx_date"]), c["pbx_date"])
        per_user = {}

        def row(uid, name):
            return per_user.setdefault(uid, {
                "user_id": uid, "name": name, "attempted": 0, "connected": 0, "answered": 0,
                "talk": 0, "received": 0, "in_answered": 0, "missed": 0, "called_back": 0,
                "numbers": set()})

        for c in out:
            r = row(c["user_id"][0], c["user_id"][1])
            r["attempted"] += 1
            num = normalize_phone(c["phone_number"] or "", self.env)
            if num:
                r["numbers"].add(num)
                all_numbers.add(num)
            put("attempted", c["id"])
            stage, result = self._pbx_outbound_class(c)
            if stage == "agent":
                put("agent", c["id"])
                continue
            put("dialled", c["id"])
            if stage == "not_connected":
                put("not_connected", c["id"])
                continue
            put("connected", c["id"])
            r["connected"] += 1
            put(result, c["id"])
            if result == "answered":
                r["answered"] += 1
                r["talk"] += c["pbx_duration"] or 0
                put("talk_long" if (c["pbx_duration"] or 0) >= LONG_TALK else "talk_short", c["id"])
            else:
                later = num in answered_at and answered_at[num] > c["pbx_date"]
                put("reached_later" if later else "not_reached", c["id"])
        for c in inb:
            r = row(c["user_id"][0], c["user_id"][1])
            r["received"] += 1
            put("received", c["id"])
            if self._pbx_is_answered(c["pbx_disposition"], c["state"]):
                r["in_answered"] += 1
                put("in_answered", c["id"])
                continue
            r["missed"] += 1
            put("in_missed", c["id"])
            if c["pbx_called_back"] or c["pbx_callback_call_id"]:
                r["called_back"] += 1
                put("called_back", c["id"])
            else:
                put("not_called_back", c["id"])

        def n(key):
            return len(node.get(key, []))

        labels = {
            "attempted": _("Attempted"), "agent": _("Agent not reached"), "dialled": _("Dialled"),
            "not_connected": _("Not connected"), "connected": _("Connected"),
            "answered": _("Answered"), "busy": _("Busy"), "noanswer": _("No answer"),
            "talk_long": _("Talked 1 min +"), "talk_short": _("Under 1 min"),
            "reached_later": _("Reached later"), "not_reached": _("Not reached"),
            "received": _("Received"), "in_answered": _("Answered"), "in_missed": _("Missed"),
            "called_back": _("Called back"), "not_called_back": _("Not called back"),
        }

        def sankey(spec):
            nodes, links = [], []
            for col, keys in enumerate(spec["columns"]):
                for key in keys:
                    if n(key):
                        nodes.append({"id": key, "label": labels[key], "column": col, "value": n(key),
                                      "tone": spec["tone"].get(key, "neutral")})
            ids = {x["id"] for x in nodes}
            for src, dst in spec["links"]:
                if src in ids and dst in ids:
                    links.append({"source": src, "target": dst, "value": n(dst)})
            return {"nodes": nodes, "links": links}

        outbound = sankey({
            "columns": [["attempted"], ["agent", "dialled"], ["not_connected", "connected"],
                        ["answered", "busy", "noanswer"],
                        ["talk_long", "talk_short", "reached_later", "not_reached"]],
            "links": [("attempted", "agent"), ("attempted", "dialled"), ("dialled", "not_connected"),
                      ("dialled", "connected"), ("connected", "answered"), ("connected", "busy"),
                      ("connected", "noanswer"), ("answered", "talk_long"), ("answered", "talk_short")],
            "tone": {"answered": "good", "talk_long": "good", "talk_short": "good", "connected": "good",
                     "agent": "bad", "not_connected": "bad", "busy": "warn", "noanswer": "warn",
                     "reached_later": "good", "not_reached": "bad"},
        })
        # "Busy" and "No answer" both feed "Reached later" / "Not reached": one
        # link per pair with its own count, so the diagram stays exact
        busy_ids, noans_ids = set(node.get("busy", [])), set(node.get("noanswer", []))
        for dst in ("reached_later", "not_reached"):
            for src, pool in (("busy", busy_ids), ("noanswer", noans_ids)):
                v = len(pool & set(node.get(dst, [])))
                if v:
                    outbound["links"].append({"source": src, "target": dst, "value": v})
        inbound = sankey({
            "columns": [["received"], ["in_answered", "in_missed"], ["called_back", "not_called_back"]],
            "links": [("received", "in_answered"), ("received", "in_missed"),
                      ("in_missed", "called_back"), ("in_missed", "not_called_back")],
            "tone": {"in_answered": "good", "in_missed": "bad", "called_back": "good",
                     "not_called_back": "bad"},
        })
        rows = []
        for r in sorted(per_user.values(), key=lambda r: -(r["attempted"] + r["received"])):
            r["unique_numbers"] = len(r.pop("numbers"))
            r["answer_rate"] = round(100.0 * r["answered"] / r["attempted"], 1) if r["attempted"] else 0
            r["avg_talk"] = round(r["talk"] / r["answered"]) if r["answered"] else 0
            rows.append(r)
        att = n("attempted")
        kpis = {
            "attempted": att,
            "unique_numbers": len(all_numbers),
            "connected": n("connected"),
            "connected_pct": round(100.0 * n("connected") / att, 1) if att else 0,
            "answered": n("answered"),
            "answered_pct": round(100.0 * n("answered") / att, 1) if att else 0,
            "talk": sum(r["talk"] for r in rows),
            "avg_talk": round(sum(r["talk"] for r in rows) / n("answered")) if n("answered") else 0,
            "received": n("received"),
            "missed": n("in_missed"),
            "called_back": n("called_back"),
            "called_back_pct": round(100.0 * n("called_back") / n("in_missed"), 1) if n("in_missed") else 0,
        }
        return {
            "period": period,
            "start": fields.Datetime.to_string(start),
            "end": fields.Datetime.to_string(end),
            "kpis": kpis,
            "outbound": outbound,
            "inbound": inbound,
            "node_ids": node,
            "rows": rows,
            "telecallers": [{"id": u.id, "name": u.name} for u in people.user_id.sorted("name")],
            "user_id": int(user_id) if user_id else False,
            "departments": [{"id": d.id, "name": d.name} for d in depts],
            "legs_excluded": Call.search_count(
                [("pbx_date", ">=", start), ("pbx_date", "<", end), ("pbx_is_leg", "=", True),
                 ("user_id", "in", users.ids)]),
        }
