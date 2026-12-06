# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import json
import threading
import time
import unittest
import urllib.error
import urllib.request

from pbx_connector import recordings
from pbx_connector.netacl import FailLimiter, check_entries, ip_allowed
from pbx_connector.recordings import make_server

from .helpers import make_cfg


class TestFailClosed(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg(rec_secret="s3cret-for-tests", monitor_dir="/nonexistent")
        self.exp = int(time.time()) + 60
        self.sig = recordings.sign(self.cfg.rec_secret, "2026/01/01/a.wav", self.exp)

    def test_empty_allow_list_allows_nobody(self):
        self.cfg.rec_allowed_ips = []
        status, _ = recordings.resolve(self.cfg, "2026/01/01/a.wav", self.exp, self.sig, "192.0.2.20")
        self.assertEqual(status, 403)

    def test_listed_client_passes_the_ip_check(self):
        self.cfg.rec_allowed_ips = ["192.0.2.20"]
        status, _ = recordings.resolve(self.cfg, "2026/01/01/a.wav", self.exp, self.sig, "192.0.2.20")
        self.assertEqual(status, 404)  # signature fine, file missing

    def test_compare_never_raises_on_non_ascii(self):
        self.assertFalse(recordings.secure_eq("café", "cafe"))
        self.assertTrue(recordings.secure_eq("café", "café"))

    def test_cidr_ranges_and_exact_ips(self):
        self.cfg.rec_allowed_ips = ["198.51.100.0/24", "192.0.2.20"]
        for ip, want in (("198.51.100.77", 404), ("192.0.2.20", 404), ("192.0.2.21", 403),
                         ("198.51.101.1", 403)):
            status, _ = recordings.resolve(self.cfg, "2026/01/01/a.wav", self.exp, self.sig, ip)
            self.assertEqual(status, want, ip)


class TestAllowList(unittest.TestCase):
    def test_ip_allowed(self):
        entries = ["10.0.0.0/16", "192.0.2.20", "2001:db8::/32"]
        self.assertTrue(ip_allowed("10.0.255.1", entries))
        self.assertFalse(ip_allowed("10.1.0.1", entries))
        self.assertTrue(ip_allowed("192.0.2.20", entries))
        self.assertTrue(ip_allowed("2001:db8::5", entries))
        self.assertTrue(ip_allowed("::ffff:10.0.0.9", entries))  # IPv4-mapped
        for bad in ("", "not-an-ip", None):
            self.assertFalse(ip_allowed(bad, entries))
        self.assertFalse(ip_allowed("10.0.0.1", []))
        self.assertFalse(ip_allowed("10.0.0.1", ["garbage"]))

    def test_check_entries(self):
        check_entries(["10.0.0.0/8", "192.0.2.1"])
        with self.assertRaises(ValueError):
            check_entries(["10.0.0.0/8", "odoo.example.com"])


class TestFailLimiter(unittest.TestCase):
    def test_window(self):
        now = [0.0]
        lim = FailLimiter(3, 100, clock=lambda: now[0])
        for _ in range(2):
            lim.fail("192.0.2.9")
        self.assertFalse(lim.blocked("192.0.2.9"))
        lim.fail("192.0.2.9")
        self.assertTrue(lim.blocked("192.0.2.9"))
        self.assertFalse(lim.blocked("192.0.2.10"))
        now[0] = 101.0  # the failures left the window
        self.assertFalse(lim.blocked("192.0.2.9"))

    def test_limit_zero_is_off(self):
        lim = FailLimiter(0, 100)
        for _ in range(50):
            lim.fail("192.0.2.9")
        self.assertFalse(lim.blocked("192.0.2.9"))


class TestAdminTokenSplit(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg(rec_secret="sign-secret", rec_admin_token="admin-token",
                            rec_bind="127.0.0.1", rec_port=0, rec_allowed_ips=["127.0.0.0/8"],
                            rec_fail_limit=3, rec_fail_window=300)
        self.server = make_server(self.cfg)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _status(self, token):
        req = urllib.request.Request(self.base + "/pbx/health", headers={"X-PBX-Connector-Token": token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            with e:
                return e.code

    def test_signing_secret_is_not_the_admin_token(self):
        self.assertEqual(self._status("sign-secret"), 403)
        self.assertEqual(self._status("admin-token"), 503)  # authorised; no admin service wired

    def test_no_admin_token_fails_closed(self):
        self.cfg.rec_admin_token = ""
        self.assertEqual(self._status(""), 403)

    def test_rate_limit_429_after_failures(self):
        self.assertEqual([self._status("bad") for _ in range(3)], [403, 403, 403])
        self.assertEqual(self._status("bad"), 429)
        self.assertEqual(self._status("admin-token"), 429)  # blocked even with the right token
        # a bad signature on /recording is limited too
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.base + "/recording?file=a.wav&exp=1&sig=x")
        self.assertEqual(cm.exception.code, 429)


if __name__ == "__main__":
    unittest.main()
