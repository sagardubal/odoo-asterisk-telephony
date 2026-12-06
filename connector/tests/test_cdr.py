import json
import os
import stat
import unittest
from types import SimpleNamespace

from pbx_connector import mysqlcli
from pbx_connector.cdr import CdrAggregator, CdrPoller

from . import fixtures as F
from .helpers import make_cfg


class TestAggregate(unittest.TestCase):
    def setUp(self):
        self.agg = CdrAggregator(make_cfg())

    def test_inbound_answered(self):
        p = self.agg.aggregate(F.INBOUND_ANSWERED)
        self.assertEqual(p["uniqueid"], "1726896600.1")
        self.assertEqual(p["direction"], "inbound")
        self.assertEqual(p["caller"], "+919000012345")
        self.assertEqual(p["did"], "+919876520001")
        self.assertEqual(p["trunk"], "Plivo")
        self.assertEqual(p["extension"], "101")
        self.assertEqual((p["answered"], p["disposition"]), (1, "answered"))
        self.assertEqual((p["duration"], p["ring_seconds"]), (52, 8))
        self.assertEqual(p["start"], "2026-09-21 05:30:00")  # IST -> UTC
        self.assertEqual(
            p["recording"],
            "2026/09/21/in-+919876520001-+919000012345-20260921-110000-1726896600.1.wav",
        )
        self.assertEqual(p["legs"], 2)

    def test_inbound_voicemail(self):
        p = self.agg.aggregate(F.INBOUND_VOICEMAIL)
        self.assertEqual((p["answered"], p["disposition"]), (0, "voicemail"))
        self.assertEqual(p["extension"], "")
        self.assertEqual(p["duration"], 0)
        self.assertEqual(p["ring_seconds"], 35)

    def test_outbound_browser_phone(self):
        p = self.agg.aggregate(F.OUTBOUND_BROWSER)
        self.assertEqual(p["direction"], "outbound")
        self.assertEqual(p["caller"], "919990012345")
        self.assertEqual(p["extension"], "101")
        self.assertEqual(p["did"], "919876520001")
        self.assertEqual((p["duration"], p["ring_seconds"]), (33, 7))
        self.assertTrue(p["recording"].startswith("2026/09/21/out-"))

    def test_outbound_from_matrix_analog_desk(self):
        p = self.agg.aggregate(F.OUTBOUND_ANALOG_BUSY)
        self.assertEqual(p["direction"], "outbound")
        self.assertEqual(p["extension"], "101")  # 301 - 200
        self.assertEqual(p["caller"], "919991111111")
        self.assertEqual((p["answered"], p["disposition"]), (0, "busy"))
        self.assertIn("MATRIX-DESK", p["tags"])

    def test_inbound_gsm(self):
        p = self.agg.aggregate(F.INBOUND_GSM_MISSED)
        self.assertEqual(p["direction"], "inbound")
        self.assertEqual(p["line"], "gsm")
        self.assertEqual(p["did"], "9876520005")
        self.assertEqual(p["disposition"], "no_answer")

    def test_internal(self):
        p = self.agg.aggregate(F.INTERNAL)
        self.assertEqual(p["direction"], "internal")
        self.assertEqual((p["caller"], p["callee"], p["extension"]), ("101", "102", "101"))
        self.assertEqual(p["duration"], 25)

    def test_browser_presenting_desk_number(self):
        """browser 99117 presents its person's desk 117 as caller
        ID (AMPUSER cidnum). The CDR src/cnum say 117; the channel still
        names the browser endpoint, so Odoo credits the right person even on
        a shared desk."""
        internal = [dict(F.INTERNAL[0], src="117", cnum="117", channel="PJSIP/99117-00000020",
                         dst="139", dstchannel="PJSIP/139-00000021")]
        p = self.agg.aggregate(internal)
        self.assertEqual((p["direction"], p["caller"], p["callee"]), ("internal", "117", "139"))
        self.assertEqual((p["endpoint"], p["extension"]), ("99117", "117"))
        outbound = [dict(F.OUTBOUND_BROWSER[0], src="117", cnum="117",
                         channel="PJSIP/99117-0000000a")]
        p = self.agg.aggregate(outbound)
        self.assertEqual((p["direction"], p["endpoint"], p["extension"]), ("outbound", "99117", "117"))
        self.assertEqual(p["caller"], "919990012345")


class TestPoller(unittest.TestCase):
    def test_settle_dedupe_and_restart(self):
        cfg = make_cfg(settle_seconds=120)
        clock = [1000.0]
        rows = []
        poller = CdrPoller(cfg, fetch=lambda: list(rows), now=lambda: clock[0])
        rows.extend(F.INTERNAL)  # already there at first start: never replayed
        self.assertEqual(poller.poll(), [])
        rows.append(F.INBOUND_ANSWERED[0])
        clock[0] += 10
        self.assertEqual(poller.poll(), [])  # still settling
        clock[0] += 100
        rows.append(F.INBOUND_ANSWERED[1])  # late leg resets the timer
        self.assertEqual(poller.poll(), [])
        clock[0] += 110
        self.assertEqual(poller.poll(), [])
        # restart: state survives
        poller2 = CdrPoller(cfg, fetch=lambda: list(rows), now=lambda: clock[0])
        clock[0] += 15
        done = poller2.poll()
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["uniqueid"], "1726896600.1")
        self.assertEqual(done[0]["legs"], 2)
        clock[0] += 500
        self.assertEqual(poller2.poll(), [])  # nothing sent twice
        with open(os.path.join(cfg.state_dir, "cdr_state.json")) as fh:
            self.assertEqual(json.load(fh)["pending"], {})


class TestMysqlCli(unittest.TestCase):
    def test_parse_batch(self):
        out = "calldate\tsrc\tuserfield\n2026-09-21 11:00:00\t+9190\tNULL\nx\ta\\tb\tc\\\\d\n"
        rows = mysqlcli.parse_batch(out)
        self.assertEqual(rows[0], {"calldate": "2026-09-21 11:00:00", "src": "+9190",
                                   "userfield": None})
        self.assertEqual(rows[1]["src"], "a\tb")
        self.assertEqual(rows[1]["userfield"], "c\\d")

    def test_password_never_on_command_line(self):
        cfg = make_cfg(db_user="pbxcdr", db_password="s3cr3t!")
        seen = {}

        def runner(argv, **kw):
            seen["argv"] = argv
            path = next(a.split("=", 1)[1] for a in argv if a.startswith("--defaults-extra-file="))
            seen["mode"] = stat.S_IMODE(os.stat(path).st_mode)
            with open(path) as fh:
                seen["cnf"] = fh.read()
            return SimpleNamespace(returncode=0, stdout="a\n1\n", stderr="")

        self.assertEqual(mysqlcli.query(cfg, "SELECT 1 AS a", runner=runner), [{"a": "1"}])
        self.assertNotIn("s3cr3t!", " ".join(seen["argv"]))
        self.assertEqual(seen["mode"], 0o600)
        self.assertIn("password=s3cr3t!", seen["cnf"])
        path = next(a.split("=", 1)[1] for a in seen["argv"] if a.startswith("--defaults"))
        self.assertFalse(os.path.exists(path))  # removed afterwards

    def test_error(self):
        cfg = make_cfg()
        with self.assertRaises(mysqlcli.MySQLError):
            mysqlcli.query(cfg, "x", runner=lambda *a, **k: SimpleNamespace(
                returncode=1, stdout="", stderr="ERROR 1045 (28000): Access denied"))


class TestWithoutMatrix(unittest.TestCase):
    """After the Matrix is replaced by FXS gateways (own extensions)."""

    def test_analog_mapping_can_be_switched_off(self):
        from pbx_connector.extmap import desk_extension

        cfg = make_cfg(analog_ext_regex="", matrix_trunk="")
        self.assertEqual(desk_extension("301", cfg), "301")
        self.assertEqual(desk_extension("991012", cfg), "101")
        fxs_out = [dict(F.OUTBOUND_BROWSER[0], src="301", cnum="301",
                        channel="PJSIP/301-00000044")]
        p = CdrAggregator(cfg).aggregate(fxs_out)
        self.assertEqual((p["direction"], p["extension"]), ("outbound", "301"))
        self.assertNotIn("MATRIX-DESK", p["tags"])

    def test_dinstar_gsm_trunk_name_is_config(self):
        cfg = make_cfg(trunk_channel_regex=r"^(?:PJSIP|SIP)/(?P<trunk>Plivo|Dinstar\w*)-")
        rows = [dict(F.INBOUND_GSM_MISSED[0], channel="PJSIP/Dinstar1-00000050")]
        p = CdrAggregator(cfg).aggregate(rows)
        self.assertEqual((p["direction"], p["trunk"], p["line"]), ("inbound", "Dinstar1", "gsm"))


class TestRound6(unittest.TestCase):
    def setUp(self):
        self.agg = CdrAggregator(make_cfg())

    def test_raw_endpoint_and_rang(self):
        p = self.agg.aggregate(F.INBOUND_ANSWERED)
        self.assertEqual((p["extension"], p["endpoint"]), ("101", "101"))
        p = self.agg.aggregate(F.INBOUND_ANALOG_MISSED)
        self.assertEqual(p["disposition"], "no_answer")
        self.assertEqual(p["rang"], ["339"])
        p = self.agg.aggregate(F.OUTBOUND_BROWSER)
        self.assertEqual((p["extension"], p["endpoint"]), ("101", "991012"))

    def test_click_to_call_cdr(self):
        p = self.agg.aggregate(F.CLICK_TO_CALL)
        self.assertEqual(p["direction"], "outbound")
        self.assertEqual(p["caller"], "919990012345")
        self.assertEqual(p["endpoint"], "339")
        self.assertEqual(p["trunk"], "Plivo")
        self.assertIn("C2C-41-139", p["tags"])
        self.assertEqual((p["answered"], p["duration"]), (1, 60))
        self.assertTrue(p["recording"].startswith("2026/09/26/out-"))

    def test_backfill(self):
        from pbx_connector.cdr import backfill_payloads, fetch_range

        rows = F.INBOUND_ANSWERED + F.CLICK_TO_CALL + F.INTERNAL
        out = backfill_payloads(make_cfg(), rows)
        self.assertEqual(len(out), 3)
        self.assertTrue(all(p["backfill"] == 1 for p in out))
        seen = {}

        def runner(argv, **kw):
            seen["sql"] = argv[-1]
            return SimpleNamespace(returncode=0, stdout="calldate\n", stderr="")

        fetch_range(make_cfg(), "2026-09-24", "2026-09-26 00:00:00", runner=runner)
        self.assertIn("calldate >= '2026-09-24' AND calldate < '2026-09-26 00:00:00'", seen["sql"])
        with self.assertRaises(ValueError):
            fetch_range(make_cfg(), "2026-09-24'; DROP TABLE cdr; --")
