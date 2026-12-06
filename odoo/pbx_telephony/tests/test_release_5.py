# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""analog gateway ports, number directory, dashboard per DID /
team, departments, History name, QR without reportlab fonts."""

import base64
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase
from .test_extensions import FakePbx

NUMBERS = ["181", "182", "183", "184", "185"]


@tagged("post_install", "-at_install", "pbx_telephony")
class TestRelease5(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Person = cls.env["pbx.telephony.person"]
        cls.Ext = cls.env["pbx.telephony.extension"]
        cls.Person.with_context(active_test=False).search([]).unlink()
        cls.Ext.with_context(active_test=False).search([("number", "in", NUMBERS)]).unlink()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://pbx.test:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        cls.dept_sales = cls.env["hr.department"].create({"name": "R5 Sales"})
        cls.dept_lab = cls.env["hr.department"].create({"name": "R5 Lab"})
        cls.dave = new_test_user(cls.env, "r5_dave", groups="base.group_user", name="Dave Sample")
        cls.env["hr.employee"].create({"name": "Dave Sample", "user_id": cls.dave.id,
                                       "department_id": cls.dept_sales.id})
        cls.gw = cls.env["pbx.telephony.gateway"].create(
            {"name": "Dinstar 1", "key": "unit1", "host": "10.0.9.2"})

    @contextmanager
    def pbx(self):
        fake = FakePbx([])
        calls = []
        Api = type(self.env["pbx.telephony.pbx.api"])

        def fake_call(s, method, path, payload=None, params=None, timeout=15):
            calls.append((method, path, payload))
            if path == "/pbx/gateways":
                return {"ok": True, "gateways": [{"key": "unit1", "reachable": True, "port_list": [
                    {"index": 0, "number": "421", "name": "Test421"}]}]}
            return {"ok": True}

        with patch.object(Api, "_pbx_list_extensions", lambda s, number=None: fake.list(number)), \
                patch.object(Api, "_pbx_apply", lambda s, actions: fake.apply(actions)), \
                patch.object(Api, "_pbx_call", fake_call):
            yield fake, calls

    def port(self, index):
        return self.gw.port_ids.filtered(lambda p: p.index == index)

    # ------------------------------------------------------------------
    # gateways
    # ------------------------------------------------------------------
    def test_gateway_makes_its_ports(self):
        self.assertEqual(len(self.gw.port_ids), 24)
        self.assertEqual(self.port(0).label, "Port 1")
        self.assertEqual(self.port(23).name, "Dinstar 1 · Port 24")
        self.gw.port_count = 26
        self.assertEqual(len(self.gw.port_ids), 26)
        with self.assertRaises(ValidationError):
            self.env["pbx.telephony.gateway"].create({"name": "x", "key": "Bad Key"})

    def test_assign_person_to_port_pushes_after_freepbx(self):
        with self.pbx() as (fake, calls):
            person = self.Person.create({"user_id": self.dave.id, "analog_number": "181",
                                         "fxs_port_id": self.port(4).id})
        self.assertEqual(person.analog_type, "fxs")
        self.assertEqual(person.analog_ext_id.kind, "fxs")
        self.assertEqual(person.analog_ext_id.pbx_state, "synced")
        self.assertIn("181", fake.ext)
        pushes = [c[2] for c in calls if c[1] == "/pbx/gateways/port"]
        self.assertEqual(pushes, [{"gateway": "unit1", "port": 4, "number": "181",
                                   "name": "Dave Sample"}])
        port = self.port(4)
        self.assertEqual(port.person_id, person)
        self.assertEqual(port.number, "181")
        self.assertEqual(port.push_state, "ok")
        self.assertEqual(port.device_number, "181")
        self.assertFalse(port.differs)
        self.assertTrue(self.env["pbx.telephony.audit"].search(
            [("action", "=", "gateway"), ("summary", "ilike", "Port 5")]))

    def test_move_person_clears_old_port_and_number_change_repushes(self):
        with self.pbx() as (_fake, calls):
            person = self.Person.create({"name": "Desk Analog", "analog_number": "182",
                                         "fxs_port_id": self.port(1).id})
            calls.clear()
            person.write({"fxs_port_id": self.port(2).id})
            self.assertEqual([c[2]["port"] for c in calls if c[1] == "/pbx/gateways/port"], [1, 2])
            self.assertEqual(calls[0][2]["number"], "")
            calls.clear()
            person.write({"analog_number": "183"})
            pushes = [c[2] for c in calls if c[1] == "/pbx/gateways/port"]
            self.assertEqual(pushes[-1]["number"], "183")
            calls.clear()
            person.write({"name": "Desk Analog Renamed"})  # nothing about the port changed
            self.assertFalse([c for c in calls if c[1] == "/pbx/gateways/port"])

    def test_assign_from_the_port_and_release(self):
        with self.pbx() as (_fake, calls):
            person = self.Person.create({"name": "Port Side", "analog_type": "fxs",
                                         "analog_number": "184"})
            self.port(7).person_id = person
            self.assertEqual(person.fxs_port_id, self.port(7))
            self.assertEqual(calls[-1][2], {"gateway": "unit1", "port": 7, "number": "184",
                                            "name": "Port Side"})
            other = self.Person.create({"name": "Other", "analog_type": "fxs", "analog_number": "185"})
            self.port(7).person_id = other  # takes the port over
            self.assertFalse(person.fxs_port_id)
            self.assertEqual(other.fxs_port_id, self.port(7))
            self.port(7).action_pbx_release()
            self.assertFalse(other.fxs_port_id)
            self.assertEqual(calls[-1][2]["number"], "")
            self.assertFalse(self.port(7).person_id)

    def test_port_needs_number_and_is_unique(self):
        with self.pbx():
            with self.assertRaises(ValidationError):
                self.Person.create({"name": "No Number", "fxs_port_id": self.port(9).id})
            self.Person.create({"name": "First", "analog_number": "181", "fxs_port_id": self.port(9).id})
            with self.assertRaises(Exception), self.cr.savepoint():
                self.Person.create({"name": "Second", "analog_number": "182",
                                    "fxs_port_id": self.port(9).id})

    def test_push_waits_for_freepbx(self):
        Ext = type(self.Ext)
        with self.pbx() as (_fake, calls), patch.object(
                Ext, "_pbx_push", lambda s, raise_on_error=False: (0, [])):
            person = self.Person.create({"name": "Not Pushed", "analog_number": "183",
                                         "fxs_port_id": self.port(3).id})
        self.assertFalse([c for c in calls if c[1] == "/pbx/gateways/port"])
        self.assertEqual(self.port(3).push_state, "error")
        self.assertIn("not on FreePBX", self.port(3).push_error)
        self.assertEqual(person.fxs_port_state, "error")

    def test_gateway_error_is_shown_not_raised(self):
        from ..models.pbx_telephony_pbx_api import PbxPbxError

        Api = type(self.env["pbx.telephony.pbx.api"])
        fake = FakePbx([])

        def boom(s, method, path, payload=None, params=None, timeout=15):
            raise PbxPbxError("gateway unit1 unreachable")

        with patch.object(Api, "_pbx_list_extensions", lambda s, number=None: fake.list(number)), \
                patch.object(Api, "_pbx_apply", lambda s, actions: fake.apply(actions)), \
                patch.object(Api, "_pbx_call", boom):
            self.Person.create({"name": "Unlucky", "analog_number": "184",
                                "fxs_port_id": self.port(5).id})
        self.assertEqual(self.port(5).push_state, "error")
        self.assertIn("unreachable", self.port(5).push_error)

    def test_read_from_gateway(self):
        with self.pbx():
            self.gw.action_pbx_read()
        self.assertEqual(self.port(0).device_number, "421")
        self.assertEqual(self.port(0).device_name, "Test421")
        self.assertFalse(self.gw.sync_error)
        self.assertTrue(self.port(0).differs is False or not self.port(0).person_id)

    # ------------------------------------------------------------------
    # departments, directory
    # ------------------------------------------------------------------
    def test_department_from_employee_and_manual(self):
        with self.pbx():
            dave = self.Person.create({"user_id": self.dave.id, "voip_number": "181"})
            desk = self.Person.create({"name": "Lab Desk", "voip_number": "182",
                                       "department_id": self.dept_lab.id})
        self.assertEqual(dave.department_id, self.dept_sales)
        self.assertEqual(desk.department_id, self.dept_lab)
        self.dave.employee_ids.department_id = self.dept_lab
        self.assertEqual(dave.department_id, self.dept_lab)

    def test_directory_pdf(self):
        with self.pbx():
            self.Person.create({"user_id": self.dave.id, "voip_number": "181"})
            self.Person.create({"name": "Lab Desk", "voip_number": "182",
                                "department_id": self.dept_lab.id})
            self.Person.create({"name": "Nobody's", "analog_number": "183", "analog_type": "fxs"})
            pri = new_test_user(self.env, "r5_pri", groups="base.group_user", name="Primary Analog")
            self.Person.create({"user_id": pri.id, "voip_number": "184",
                                "analog_number": "185", "analog_type": "fxs",
                                "primary_slot": "analog", "department_id": self.dept_lab.id})
        Wiz = self.env["pbx.telephony.directory.wizard"]
        self.assertNotIn("Other", dict(Wiz.create({})._pbx_sections()))  # off by default
        wiz = Wiz.create({"include_no_department": True})
        sections = dict(wiz._pbx_sections())
        self.assertEqual(sections["R5 Sales"], [("181", "Dave Sample", "V")])
        self.assertEqual(sections["R5 Lab"], [("182", "Lab Desk", "V"), ("185", "Primary Analog", "A")])
        self.assertEqual(sections["Other"], [("183", "Nobody's", "A")])
        only_lab = Wiz.create({"department_ids": [(6, 0, [self.dept_lab.id])],
                               "include_no_department": False})
        self.assertEqual([s[0] for s in only_lab._pbx_sections()], ["R5 Lab"])
        cols = Wiz.create({"columns": "2", "include_no_department": True})._pbx_columns()
        self.assertEqual(len(cols), 2)
        html, _type = self.env["ir.actions.report"]._render_qweb_html(
            "pbx_telephony.report_pbx_directory", wiz.ids)
        self.assertIn(b"Dave Sample", html)
        self.assertIn(b"R5 Lab", html)
        self.assertEqual(wiz.action_print()["type"], "ir.actions.report")

    def test_directory_one_page_rules_and_columns(self):
        """own one-page paper format, How to dial + request codes
        (remembered), a long department continues in the next column."""
        Wiz = self.env["pbx.telephony.directory.wizard"]
        report = self.env.ref("pbx_telephony.action_report_pbx_directory")
        self.assertEqual(report.paperformat_id, self.env.ref("pbx_telephony.paperformat_pbx_directory"))
        wiz = Wiz.create({})
        self.assertIn(("Through the GSM SIM", "8 + number"), wiz._pbx_rules())
        self.assertEqual(wiz._pbx_requests()[0][0], ("511", "Tea"))
        self.assertEqual([len(c) for c in wiz._pbx_requests()], [4, 3])  # 7 codes, two even columns
        wiz.write({"rules": "Mobile | 10 digits\nno pipe here", "requests": ""})
        self.assertEqual(wiz._pbx_rules(), [("Mobile", "10 digits"), ("no pipe here", "")])
        wiz.action_print()
        again = Wiz.create({})
        self.assertEqual(again.rules, "Mobile | 10 digits\nno pipe here")
        self.assertEqual(again._pbx_requests(), [])  # a blank list stays blank
        html, _type = self.env["ir.actions.report"]._render_qweb_html(
            "pbx_telephony.report_pbx_directory", again.ids)
        self.assertIn(b"10 digits", html)
        self.assertNotIn("\u00b7".encode(), html)  # no middle dot (showed as mojibake)
        # order: listed departments first (any case), the rest A-Z
        w = Wiz.create({"department_order": "zeta\nalpha"})
        names = ["Beta", "alpha", "Zeta", "Gamma"]
        self.assertEqual(sorted(names, key=w._pbx_dept_rank), ["Zeta", "alpha", "Beta", "Gamma"])
        self.assertEqual(len(w._pbx_legend()), 4)
        self.assertEqual(Wiz.create({"show_phone_type": False})._pbx_legend(), [])
        # one department of 50 people over 3 columns: split evenly, marked (cont.)
        sections = [("Big", [(str(100 + i), "P%d" % i) for i in range(50)])]
        with patch.object(type(Wiz), "_pbx_sections", lambda self: sections):
            cols = Wiz.create({"columns": "3"})._pbx_columns()
        self.assertEqual([sum(len(r) for _l, r, _c in col) for col in cols], [17, 17, 16])
        self.assertEqual([col[0][0] for col in cols], ["Big", "Big (cont.)", "Big (cont.)"])

    def test_directory_shared_desk_and_hidden_line(self):
        """A shared desk prints the colleague's number (printout only); a DID
        with 'Show in Phone Directory' off is left out (the GSM SIM)."""
        with self.pbx():
            self.Person.create({"name": "Desk Owner", "analog_number": "147", "analog_type": "fxs",
                                "department_id": self.dept_lab.id})
            sharer = self.Person.create({"name": "Desk Sharer", "linphone_number": "98134",
                                         "department_id": self.dept_lab.id})
        Wiz = self.env["pbx.telephony.directory.wizard"]
        rows = dict(Wiz.create({"shared_desks": "desk sharer | Desk Owner"})._pbx_sections())["R5 Lab"]
        self.assertIn(("147", "Desk Sharer", "A"), rows)
        self.assertEqual(sharer.linphone_number, "98134")  # nothing changed on the person
        rows = dict(Wiz.create({"shared_desks": ""})._pbx_sections())["R5 Lab"]
        self.assertIn(("98134", "Desk Sharer", "L"), rows)
        # a category letter (M = ONU / MikroTik) replaces the slot letter
        onu = self.env["pbx.telephony.extension.category"].create(
            {"name": "ONU (MikroTik)", "directory_letter": "M"})
        self.env["pbx.telephony.extension"].search([("number", "=", "147")]).category_id = onu
        w = Wiz.create({"shared_desks": ""})
        self.assertIn(("147", "Desk Owner", "M"), dict(w._pbx_sections())["R5 Lab"])
        self.assertIn(("M", "ONU (MikroTik)"), w._pbx_legend())
        Did = self.env["pbx.telephony.did"]
        gsm = Did.search([("number", "=", "+919876520005")]) or Did.create(
            {"number": "+919876520005", "name": "GSM SIM", "state": "active"})
        gsm.write({"state": "active", "in_directory": True})
        self.assertIn(gsm.number, [n for _l, n in Wiz.create({})._pbx_lines()])
        gsm.in_directory = False
        self.assertNotIn(gsm.number, [n for _l, n in Wiz.create({})._pbx_lines()])

    # ------------------------------------------------------------------
    # History, QR
    # ------------------------------------------------------------------
    def test_history_name_not_res_partner(self):
        with self.pbx():
            self.Person.create({"user_id": self.dave.id, "voip_number": "181"})
        Call = self.env["voip.call"]
        internal = Call.create({"phone_number": "181", "type_call": "outgoing", "state": "missed"})
        res = internal.format_call()
        self.assertIs(res["partner"], False)
        self.assertEqual(res["pbxName"], "Dave Sample")
        partner = self.env["res.partner"].create({"name": "Example Buyer", "phone": "+919800000001"})
        external = Call.create({"phone_number": "+919800000001", "type_call": "incoming",
                                "state": "terminated", "partner_id": partner.id})
        self.assertEqual(external.format_call()["pbxName"], "Example Buyer")
        self.assertEqual(external.format_call()["partner"]["name"], "Example Buyer")
        unknown = Call.create({"phone_number": "+919800000999", "type_call": "incoming",
                               "state": "missed"})
        self.assertEqual(unknown.format_call()["pbxName"], "")

    def test_qr_png_without_reportlab_fonts(self):
        wiz = self.env["pbx.telephony.provision.wizard"]
        data = base64.b64decode(wiz._pbx_qr_png("https://crm.example.com/pbx_telephony/lp/abc", 300))
        self.assertTrue(data.startswith(b"\x89PNG") or b"<svg" in data[:300])
        with patch.dict("sys.modules", {"qrcode": None}):
            svg = base64.b64decode(wiz._pbx_qr_png("https://x/lp/abc", 300))
        self.assertIn(b"<svg", svg[:500])

    # ------------------------------------------------------------------
    # dashboard
    # ------------------------------------------------------------------
    def test_dashboard_did_and_team_totals(self):
        team = self.env["crm.team"].create({"name": "R5 Team"})
        did = self.env["pbx.telephony.did"].create({"number": "+919876520007", "name": "R5 DID",
                                                     "team_id": team.id})
        Call = self.env["voip.call"].sudo()
        now = fields.Datetime.now() - timedelta(minutes=5)
        base = {"pbx_date": now, "user_id": self.dave.id, "pbx_disposition": "answered"}
        Call.create([
            dict(base, phone_number="+919800000001", pbx_direction="inbound", pbx_did_id=did.id,
                 pbx_team_id=team.id, pbx_duration=60),
            dict(base, phone_number="+919800000002", pbx_direction="inbound", pbx_did_id=did.id,
                 pbx_team_id=team.id, pbx_duration=30),
            dict(base, phone_number="+919800000003", pbx_direction="outbound", pbx_did_id=did.id,
                 pbx_team_id=team.id, pbx_duration=120),
            dict(base, phone_number="182", pbx_direction="internal", pbx_duration=45),
        ])
        team.write({"member_ids": [(4, self.dave.id)]})  # internal calls count for the agent's team
        self.assertEqual(self.dave.pbx_team_id, team)
        data = self.env["pbx.telephony.report"].get_dashboard("today")
        row = next(d for d in data["dids"] if d["did_id"] == did.id)
        self.assertEqual((row["in_calls"], row["in_talk"], row["out_calls"], row["out_talk"]),
                         (2, 90, 1, 120))
        self.assertEqual((row["calls"], row["talk"]), (3, 210))
        # by Phone User department (Dave's employee is in R5 Sales)
        desk = Call.create(dict(pbx_date=now, phone_number="182", pbx_callee="100",
                                pbx_direction="internal", pbx_duration=10))
        self.assertFalse(desk.pbx_department_id)  # no Phone User yet
        with self.pbx():  # creating the Phone User files the calls it is a party of
            self.Person.create({"user_id": self.dave.id, "analog_number": "182"})
        self.assertEqual(desk.pbx_department_id, self.dept_sales)  # desk call, by number
        data = self.env["pbx.telephony.report"].get_dashboard("today")
        trow = next(t for t in data["departments"] if t["department_id"] == self.dept_sales.id)
        self.assertEqual(trow["name"], "R5 Sales")
        self.assertEqual((trow["inbound"], trow["outbound"], trow["external"]), (2, 1, 3))
        self.assertEqual((trow["internal"], trow["internal_talk"]), (2, 55))
        d = self.env["pbx.telephony.report"].get_dashboard(
            "today", False, {"department_id": self.dept_sales.id})
        self.assertEqual(d["kpis"]["internal"], 2)
        self.assertIn(desk, Call.search(d["domain"]))
        self.assertEqual(trow["external_talk"], 210)
        # chart data
        ch = data["charts"]
        self.assertTrue(ch["hourly"])
        self.assertEqual(sum(b["in_answered"] + b["in_missed"] + b["outbound"] + b["internal"]
                             for b in ch["trend"]), 5)
        self.assertEqual(sum(h["inbound"] + h["outbound"] for h in ch["hours"]), 3)
        self.assertEqual(len(ch["hours"]), 24)
        self.assertEqual({r["key"]: r["calls"] for r in ch["results"]}, {"answered": 3})
        b = next(b for b in ch["trend"] if b["in_answered"])
        self.assertLess(b["start"], b["end"])
        month = self.env["pbx.telephony.report"].get_dashboard("30d")["charts"]
        self.assertFalse(month["hourly"])
        self.assertGreaterEqual(len(month["trend"]), 29)


    def test_dashboard_yesterday_and_crossfilter(self):
        """Yesterday; crossfilters narrow every number; the domain
        sent back is exactly the calls behind the page; one day -> hourly."""
        team = self.env["crm.team"].create({"name": "R5 XF Team"})
        team.write({"member_ids": [(4, self.dave.id)]})
        Call = self.env["voip.call"].sudo()
        now = fields.Datetime.now() - timedelta(minutes=5)
        yday = now - timedelta(days=1)
        base = {"user_id": self.dave.id, "pbx_team_id": team.id}
        calls = Call.create([
            dict(base, start_date=now, phone_number="+919800000011", pbx_direction="inbound",
                 pbx_disposition="answered", pbx_duration=60),
            dict(base, start_date=now, phone_number="+919800000012", pbx_direction="inbound",
                 pbx_disposition="missed"),
            dict(base, start_date=now, phone_number="+919800000013", pbx_direction="outbound",
                 pbx_disposition="answered", pbx_duration=30),
            dict(base, start_date=yday, phone_number="+919800000014", pbx_direction="inbound",
                 pbx_disposition="answered", pbx_duration=20),
        ])
        Report = self.env["pbx.telephony.report"]
        y = Report.get_dashboard("yesterday")
        self.assertTrue(y["charts"]["hourly"])
        self.assertEqual(y["kpis"]["inbound"], 1)
        self.assertNotIn(calls[0], Call.search(y["domain"]))
        self.assertIn(calls[3], Call.search(y["domain"]))
        # kind filter: incoming missed only
        d = Report.get_dashboard("today", False, {"kind": "in_missed"})
        self.assertEqual((d["kpis"]["inbound"], d["kpis"]["outbound"]), (1, 0))
        self.assertEqual(Call.search(d["domain"]), calls[1])
        # disposition + agent combine
        d = Report.get_dashboard("today", False, {"disposition": "answered", "user_id": self.dave.id})
        self.assertEqual(Call.search(d["domain"]), calls[0] | calls[2])
        # team filter (id list) and an hour that has none of today's calls
        d = Report.get_dashboard("today", False, {"team_id": team.id})
        self.assertEqual(d["kpis"]["inbound"], 2)
        local_hour = Report._pbx_filter_domain(  # noqa: SLF001 - the helper itself
            now - timedelta(hours=1), now + timedelta(hours=1), {})[2]
        self.assertTrue(local_hour)
        b = next(b for b in Report.get_dashboard("today")["charts"]["trend"] if b["in_answered"])
        d = Report.get_dashboard("30d", False, {"date_from": b["start"], "date_to": b["end"]})
        self.assertTrue(d["charts"]["hourly"])  # one hour picked -> hourly buckets
        self.assertEqual(d["filters"]["date_from"], b["start"])
        other_hour = (now.hour + 12) % 24
        d = Report.get_dashboard("today", False, {"hour": other_hour, "team_id": team.id})
        self.assertEqual(d["kpis"]["inbound"] + d["kpis"]["outbound"], 0)


    def test_call_timeline(self):
        """rows per Phone User grouped by department, kinds from
        each person's side, internal calls on both rows, scope filter."""
        with self.pbx():
            self.Person.create({"user_id": self.dave.id, "analog_number": "182"})
            self.Person.create({"name": "Lab Desk", "analog_number": "183",
                                "department_id": self.dept_lab.id})
        Call = self.env["voip.call"].sudo()
        Report = self.env["pbx.telephony.report"]
        tz = ZoneInfo(self.env["pbx.telephony.router"]._pbx_tz())
        day = datetime.now(tz).date()  # noon local, whatever time the test runs
        now = datetime.combine(day, time(12, 0), tzinfo=tz).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        calls = Call.create([
            dict(start_date=now, phone_number="+919800000021", pbx_direction="inbound",
                 user_id=self.dave.id, pbx_disposition="answered", pbx_ring_seconds=7,
                 pbx_duration=60),
            dict(start_date=now, phone_number="+919800000022", pbx_direction="inbound",
                 pbx_party_numbers="183", pbx_disposition="missed", pbx_ring_seconds=20),
            dict(start_date=now, phone_number="+919800000023", pbx_direction="outbound",
                 user_id=self.dave.id, pbx_disposition="busy"),
            dict(start_date=now, phone_number="182", pbx_callee="183", pbx_direction="internal",
                 pbx_disposition="answered", pbx_ring_seconds=3, pbx_duration=30),
        ])
        today = day
        data = Report.get_timeline(fields.Date.to_string(today))

        def rows(d):
            return {r["name"]: (dept["name"], sorted(c[4] for c in r["calls"]))
                    for dept in d["departments"] for r in dept["rows"]}

        got = rows(data)
        self.assertEqual(got["Dave Sample"], ("R5 Sales", ["busy", "in", "out"]))
        self.assertEqual(got["Lab Desk"], ("R5 Lab", ["in", "missed"]))
        dave = next(r for d in data["departments"] for r in d["rows"] if r["name"] == "Dave Sample")
        answered = next(c for c in dave["calls"] if c[0] == calls[0].id)
        self.assertEqual(answered[2:4], [7, 60])
        self.assertEqual(answered[5], "+919800000021")
        internal_out = next(c for c in dave["calls"] if c[0] == calls[3].id)
        self.assertEqual(internal_out[5], "Lab Desk")  # the other party's name
        ext = rows(Report.get_timeline(fields.Date.to_string(today), False, "external"))
        self.assertEqual(ext["Dave Sample"][1], ["busy", "in"])
        self.assertEqual(ext["Lab Desk"][1], ["missed"])
        internal = rows(Report.get_timeline(fields.Date.to_string(today), False, "internal"))
        self.assertEqual(internal, {"Dave Sample": ("R5 Sales", ["out"]), "Lab Desk": ("R5 Lab", ["in"])})
        # at most a month, dates may come in either order
        wide = Report.get_timeline("2026-01-31", "2025-11-01")
        self.assertEqual((wide["date_from"], wide["date_to"]), ("2025-11-01", "2025-12-01"))


@tagged("post_install", "-at_install", "pbx_telephony")
class TestLoginFailures(PbxTelephonyCase):
    def test_fetch_classify_and_add_up(self):
        Fail = self.env["pbx.telephony.login.failure"]
        Fail.search([]).unlink()
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.auth_failures_since", "0")
        self.env["pbx.telephony.gateway"].create({"name": "D1", "key": "lfunit1", "host": "10.0.9.2"})
        Ext = self.env["pbx.telephony.extension"].with_context(active_test=False)
        Ext.search([("number", "=", "193")]).unlink()
        ext = Ext.create({"number": "193", "name": "Abe Desk"})
        t = 1791546000.0  # an epoch; rows are bucketed per hour
        answers = [{"ok": True, "until": t + 60, "banned": ["45.1.2.3"], "rows": [
            {"ip": "10.0.9.2", "account": "heartbeat", "event": "InvalidAccountID",
             "transport": "udp", "count": 90, "first": t, "last": t + 60},
            {"ip": "45.1.2.9", "account": "193", "event": "ChallengeResponseFailed",
             "transport": "tls", "count": 6, "first": t, "last": t + 30},
            {"ip": "45.1.2.3", "account": "admin", "event": "InvalidAccountID",
             "transport": "udp", "count": 40, "first": t, "last": t + 50},
            {"ip": "10.0.8.1", "account": "", "event": "InvalidAccountID",
             "transport": "udp", "count": 30, "first": t, "last": t + 55},
        ]}, {"ok": True, "until": t + 120, "banned": [], "rows": [
            {"ip": "10.0.9.2", "account": "heartbeat", "event": "InvalidAccountID",
             "transport": "udp", "count": 6, "first": t + 61, "last": t + 120}]}]
        seen = []
        Api = type(self.env["pbx.telephony.pbx.api"])

        def fake(s, method, path, payload=None, params=None, timeout=15):
            seen.append(params)
            return answers[len(seen) - 1]

        with patch.object(Api, "_pbx_call", fake):
            Fail._cron_pbx_fetch()
            Fail._cron_pbx_fetch()
        self.assertEqual([p["since"] for p in seen], [0.0, t + 60])
        rows = {r.ip: r for r in Fail.search([])}
        self.assertEqual((rows["10.0.9.2"].source, rows["10.0.9.2"].count), ("gateway", 96))
        self.assertIn("keep-alive", rows["10.0.9.2"].diagnosis)
        wrong = rows["45.1.2.9"]
        self.assertEqual((wrong.source, wrong.extension_id, wrong.event),
                         ("internet", ext, "ChallengeResponseFailed"))
        self.assertIn("Wrong password for extension 193", wrong.diagnosis)
        self.assertTrue(rows["45.1.2.3"].banned)
        self.assertIn("scanner", rows["45.1.2.3"].diagnosis)
        self.assertEqual(rows["10.0.8.1"].source, "lan")
        self.assertEqual(self.env["ir.config_parameter"].sudo().get_param(
            "pbx_telephony.auth_failures_since"), repr(t + 120))

    def test_internet_summary(self):
        Fail = self.env["pbx.telephony.login.failure"]
        Fail.search([]).unlink()
        now = fields.Datetime.now()
        hour = now.replace(minute=0, second=0, microsecond=0)
        Fail.create([{"hour": hour, "ip": ip, "account": "x", "event": "InvalidAccountID",
                      "count": n, "source": src, "first_seen": now, "last_seen": now}
                     for ip, n, src in (("1.1.1.1", 7, "internet"), ("10.0.9.2", 99, "gateway"))])
        total, top = Fail._pbx_internet_summary(15)
        self.assertEqual(total, 7)
        self.assertIn("1.1.1.1", top)


@tagged("post_install", "-at_install", "pbx_telephony")
class TestCallsOnRecords(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from .common import public_recordings

        public_recordings(cls.env, cls.tele_user | cls.sales_user)
        cls.lead = cls.env["crm.lead"].create({"name": "Corner Grocery", "phone": "91-9876520008",
                                               "user_id": cls.tele_user.id})
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://pbx.test:8765")
        icp.set_param("pbx_telephony.recording_secret", "rec-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")

    def call_messages(self, record):
        call_type = self.env.ref("mail.mail_activity_data_call")
        return record.message_ids.filtered(lambda m: m.mail_activity_type_id == call_type)

    def test_click_to_call_links_lead_and_posts_a_call_activity(self):
        c2c = self.env["voip.call"].sudo().create({
            "phone_number": "+919876520008", "type_call": "outgoing", "user_id": self.tele_user.id,
            "pbx_source": "click_to_call"})
        # the PBX reports the agent's leg: caller / callee = the desk 301
        res = self.Router.record_call_event({
            "uniqueid": "c2c-1", "disposition": "answered", "direction": "outbound",
            "caller": "301", "callee": "301", "extension": "301", "duration": "95",
            "ring_seconds": "12", "tags": f"C2C-{c2c.id}-301", "recording": "2026/10/09/x.wav"})
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call, c2c)
        self.assertEqual(call.pbx_lead_id, self.lead)
        msgs = self.call_messages(self.lead)
        self.assertEqual(len(msgs), 1)
        body = msgs.body
        self.assertIn("Outgoing call", body)
        self.assertIn("1m 35s", body)
        self.assertIn("Ring time", body)
        self.assertIn(f"/pbx_telephony/recording/{call.id}", body)
        self.assertEqual(msgs.author_id, self.tele_user.partner_id)
        self.assertEqual(msgs.date, call.start_date)
        # and a DONE Call activity of the agent, dated at the call
        acts = self.env["mail.activity"].with_context(active_test=False).search(
            [("res_model", "=", "crm.lead"), ("res_id", "=", self.lead.id), ("active", "=", False)])
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts.activity_type_id, self.env.ref("mail.mail_activity_data_call"))
        self.assertEqual(acts.user_id, self.tele_user)
        self.assertEqual(acts.date_done, call.start_date.date())
        self.assertEqual(acts.summary, "Outgoing call · Answered · 1m 35s")
        self.assertTrue(self.env.ref("mail.mail_activity_data_call").keep_done)
        self.assertFalse(self.lead.activity_ids)  # nothing left open
        # and the owner is the agent who clicked (affinity on the customer)
        self.assertTrue(self.Affinity.search([("phone", "=", "+919876520008"),
                                              ("user_id", "=", self.tele_user.id)]))
        call._pbx_log_on_records()  # never twice
        self.assertEqual(len(self.call_messages(self.lead)), 1)

    def _recorded_call(self):
        return self.env["voip.call"].sudo().create({
            "phone_number": "+919876520008", "type_call": "outgoing", "user_id": self.tele_user.id,
            "pbx_direction": "outbound", "pbx_disposition": "answered", "pbx_duration": 60,
            "pbx_lead_id": self.lead.id, "pbx_has_recording": True,
            "pbx_recording_file": "2026/10/09/y.wav", "start_date": fields.Datetime.now()})

    def test_analysis_not_configured(self):
        from odoo.exceptions import UserError

        with self.assertRaises(UserError):
            self._recorded_call().action_pbx_send_analysis()

    def test_analysis_sync_result_and_callback(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.analysis_url", "https://analysis.test/calls")
        icp.set_param("pbx_telephony.analysis_api_key", "k-123")
        call = self._recorded_call()
        sent = {}

        class Resp:
            status_code = 202

            def json(self):
                return {"accepted": True}

        def fake_post(url, json=None, timeout=None, headers=None):
            sent.update(url=url, json=json, headers=headers)
            return Resp()

        with patch("odoo.addons.pbx_telephony.models.voip_call_crm.requests.post", fake_post):
            call.with_user(self.tele_user).action_pbx_send_analysis()
        self.assertEqual(sent["headers"]["Authorization"], "Bearer k-123")
        payload = sent["json"]
        self.assertEqual(payload["call_id"], call.id)
        self.assertEqual(payload["records"][0]["model"], "crm.lead")
        self.assertIn("/pbx_telephony/analysis/", payload["recording_url"])
        self.assertEqual(call.pbx_analysis_state, "sent")
        token = payload["callback_url"].split("/analysis/")[1].split("/")[0]
        self.assertEqual(self.env["voip.call"]._pbx_analysis_call(token), call)
        self.assertFalse(self.env["voip.call"]._pbx_analysis_call("wrong"))
        call._pbx_store_analysis({"result": {"summary": "Wants 50 g packs", "score": 8.5,
                                              "sentiment": "positive",
                                              "next_steps": ["Send quotation"],
                                              "transcript": "Agent: hello"}})
        self.assertEqual((call.pbx_analysis_state, call.pbx_analysis_score), ("done", 8.5))
        self.assertIn("Wants 50 g packs", call.pbx_analysis_summary)
        self.assertTrue(self.lead.message_ids.filtered(lambda m: "Call analysis" in (m.body or "")))
        # expired link
        call.sudo().pbx_analysis_expires = fields.Datetime.now() - timedelta(minutes=1)
        self.assertFalse(self.env["voip.call"]._pbx_analysis_call(token))

    def test_analysis_api_error_and_private(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.analysis_url", "https://analysis.test/calls")
        icp.set_param("pbx_telephony.analysis_api_key", "k-123")
        call = self._recorded_call()

        class Resp:
            status_code = 500

            def json(self):
                return {}

        from odoo.exceptions import UserError

        with patch("odoo.addons.pbx_telephony.models.voip_call_crm.requests.post",
                   lambda *a, **k: Resp()), self.assertRaises(UserError):
            call.with_user(self.tele_user).action_pbx_send_analysis()
        call.sudo().pbx_recording_private = True
        call.invalidate_recordset()
        with self.assertRaises(UserError):
            call.with_user(self.tele_user).action_pbx_send_analysis()

