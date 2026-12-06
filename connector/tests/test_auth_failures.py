# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import unittest

from pbx_connector.pbxadmin import _event_epoch, auth_failures, parse_fail2ban_jail

LOG = """\
[2026-10-09 18:41:11] SECURITY[2041] res_security_log.c: SecurityEvent="InvalidAccountID",EventTV="2026-10-09T18:41:11.764+0530",Severity="Error",Service="PJSIP",EventVersion="1",AccountID="heartbeat",SessionID="x",LocalAddress="IPV4/UDP/192.0.2.10/5060",RemoteAddress="IPV4/UDP/10.0.9.3/5060"
[2026-10-09 18:41:21] SECURITY[2041] res_security_log.c: SecurityEvent="InvalidAccountID",EventTV="2026-10-09T18:41:21.100+0530",Severity="Error",Service="PJSIP",EventVersion="1",AccountID="heartbeat",SessionID="y",LocalAddress="IPV4/UDP/192.0.2.10/5060",RemoteAddress="IPV4/UDP/10.0.9.3/5060"
[2026-10-09 18:42:00] SECURITY[2041] res_security_log.c: SecurityEvent="ChallengeResponseFailed",EventTV="2026-10-09T18:42:00.000+0530",Severity="Error",Service="PJSIP",EventVersion="1",AccountID="193",SessionID="z",LocalAddress="IPV4/TLS/192.0.2.10/5061",RemoteAddress="IPV4/TLS/45.1.2.9/40211"
[2026-10-09 18:42:01] SECURITY[2041] res_security_log.c: SecurityEvent="SuccessfulAuth",EventTV="2026-10-09T18:42:01.000+0530",Severity="Informational",Service="PJSIP",EventVersion="1",AccountID="192",SessionID="w",LocalAddress="IPV4/TLS/192.0.2.10/5061",RemoteAddress="IPV4/TLS/45.1.2.9/40212"
garbage line
"""


class TestAuthFailures(unittest.TestCase):
    def test_epoch(self):
        self.assertEqual(_event_epoch("2026-10-09T18:41:11.764+0530"),
                         _event_epoch("2026-10-09T13:11:11+0000"))
        self.assertIsNone(_event_epoch("bad"))

    def test_grouped(self):
        rows, newest = auth_failures(LOG, 0)
        self.assertEqual(len(rows), 2)
        hb = rows[0]
        self.assertEqual((hb["ip"], hb["account"], hb["event"], hb["transport"], hb["count"]),
                         ("10.0.9.3", "heartbeat", "InvalidAccountID", "udp", 2))
        self.assertLess(hb["first"], hb["last"])
        bad = rows[1]
        self.assertEqual((bad["ip"], bad["account"], bad["event"], bad["transport"]),
                         ("45.1.2.9", "193", "ChallengeResponseFailed", "tls"))
        self.assertEqual(newest, _event_epoch("2026-10-09T18:42:00.000+0530"))

    def test_since_and_limit(self):
        rows, newest = auth_failures(LOG, _event_epoch("2026-10-09T18:41:11.764+0530"))
        self.assertEqual(sum(r["count"] for r in rows), 2)
        rows, newest = auth_failures(LOG, 0, limit=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(newest, _event_epoch("2026-10-09T18:41:21.100+0530"))

    def test_banned_ips(self):
        out = "Status for the jail: asterisk-iptables\n|- Filter\n|  |- Currently failed:\t1\n" \
              "`- Actions\n   |- Currently banned:\t2\n   |- Total banned:\t5\n" \
              "   `- Banned IP list:\t1.2.3.4 5.6.7.8\n"
        self.assertEqual(parse_fail2ban_jail(out)["ips"], ["1.2.3.4", "5.6.7.8"])


if __name__ == "__main__":
    unittest.main()
