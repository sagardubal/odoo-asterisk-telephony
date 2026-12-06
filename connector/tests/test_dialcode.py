import hashlib
import hmac
import io
import json
import unittest
from datetime import datetime

from pbx_connector import dialcode
from pbx_connector.agi import AGI
from pbx_connector.config import Config


def make_agi(*args):
    env = "".join(f"agi_arg_{i}: {a}\n" for i, a in enumerate(args, 1)) + "\n"
    out = io.StringIO()
    stdin = io.StringIO(env + "200 result=1\n" * 10)
    return AGI(stdin=stdin, stdout=out), out


def cfg_with(lines):
    c = Config()
    c.notify_url = "https://notify.example.com/inbound"
    c.notify_secret = "s3cret"
    c.dialcodes = dialcode.parse_codes(lines)
    return c


class DialCodeTest(unittest.TestCase):
    def test_parse_skips_bad_lines(self):
        codes = dialcode.parse_codes([
            ("501", "gate-alerts | Visitor at gate {name} | 105, 305"),
            ("502", "Stores | Delivery arrived"),
            ("abc", "x | y"),
            ("503", "bad key! | text"),
            ("504", "only-target"),
        ])
        self.assertEqual(sorted(codes), ["501", "502"])
        self.assertEqual(codes["501"].allowed, ("105", "305"))
        self.assertEqual(codes["502"].target, "stores")
        self.assertEqual(codes["502"].allowed, ())

    def test_render_placeholders_and_unknown(self):
        dc = dialcode.DialCode("501", "g", "Gate {name} ext {ext} {time} {nope}", ())
        text = dialcode.render(dc, "105", "Security", now=datetime(2026, 10, 3, 16, 12))
        self.assertEqual(text, "Gate Security ext 105 16:12 ")
        self.assertIn("ext 105", dialcode.render(dc, "105", ""))

    def test_signature_matches_contract(self):
        req = dialcode.signed_request("https://x/y", "k", {"a": 1}, timestamp=1700000000)
        body = req.data
        want = hmac.new(b"k", b"1700000000." + body, hashlib.sha256).hexdigest()
        self.assertEqual(req.get_header("X-pbx-signature"), f"sha256={want}")
        self.assertEqual(req.get_header("X-pbx-timestamp"), "1700000000")

    def test_sent(self):
        cfg = cfg_with([("501", "gate-alerts | Visitor {name} | 105")])
        seen = []
        agi, out = make_agi("501", "105", "Security", "1791.1")
        r = dialcode.handle(agi, cfg, poster=lambda c, p: (seen.append(p), (True, ""))[1])
        self.assertEqual(r, "sent")
        self.assertEqual(seen[0]["target"], "gate-alerts")
        self.assertEqual(seen[0]["kind"], "telephony.staff_alert")
        self.assertEqual(seen[0]["reference"], "pbx:1791.1")
        self.assertIn('SET VARIABLE DP_DC_RESULT "sent"', out.getvalue())

    def test_denied_unknown_failed(self):
        cfg = cfg_with([("501", "gate-alerts | Visitor | 105")])
        never = lambda c, p: self.fail("must not post")  # noqa: E731
        agi, _ = make_agi("501", "151", "", "1")
        self.assertEqual(dialcode.handle(agi, cfg, poster=never), "denied")
        agi, _ = make_agi("599", "105", "", "1")
        self.assertEqual(dialcode.handle(agi, cfg, poster=never), "unknown")
        agi, _ = make_agi("501", "105", "", "1")
        self.assertEqual(dialcode.handle(agi, cfg, poster=lambda c, p: (False, "http_422")), "failed")

    def test_post_notify_reads_answer_and_errors(self):
        cfg = cfg_with([])

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        ok = dialcode.post_notify(cfg, {"x": 1}, opener=lambda r, t: Resp(json.dumps({"sent": True}).encode()))
        self.assertEqual(ok, (True, ""))
        no = dialcode.post_notify(cfg, {"x": 1}, opener=lambda r, t: Resp(b'{"sent": false, "reason": "switch_off"}'))
        self.assertEqual(no, (False, "switch_off"))
        cfg.notify_secret = ""
        self.assertEqual(dialcode.post_notify(cfg, {}), (False, "notify_not_configured"))


if __name__ == "__main__":
    unittest.main()
