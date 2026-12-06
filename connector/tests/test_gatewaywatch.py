import unittest

from pbx_connector.gatewaywatch import count_contacts, decide

SET = {"enabled": True, "auto_reboot": True, "target": "gateway-alerts", "down_checks": 3, "cooldown": 1800}
CONTACTS = """
  Contact:  101/sip:101@10.0.9.2:5060                     65c6478f86 Avail         1.940
  Contact:  108/sip:108@10.0.9.2:5060                     6ad86528a5 Unavail       0.000
  Contact:  141/sip:141@10.0.9.3:5060                     1d86528a5f Avail         2.100
  Contact:  99100/sip:abc@10.0.8.42:58232;transport=ws;x  3d86528a5f NonQual       nan
"""


class TestGatewayWatch(unittest.TestCase):
    def test_count(self):
        self.assertEqual(count_contacts(CONTACTS, "10.0.9.2"), (2, 1))
        self.assertEqual(count_contacts(CONTACTS, "10.0.9.3"), (1, 1))
        self.assertEqual(count_contacts(CONTACTS, "10.0.9.9"), (0, 0))

    def test_down_reboot_once_then_back(self):
        st, acts = {"seen": True}, []
        for minute in range(2):
            st, acts = decide(st, 18, 0, True, 1000 + minute * 60, SET)
            self.assertEqual(acts, [])
        st, acts = decide(st, 18, 0, True, 1120, SET)
        self.assertEqual([a[0] for a in acts], ["reboot", "alert"])
        self.assertEqual(acts[1][1], "restarted")
        st, acts = decide(st, 18, 0, True, 1180, SET)  # still down: no second alert / reboot
        self.assertEqual(acts, [])
        st, acts = decide(st, 18, 18, True, 1300, SET)
        self.assertEqual(acts, [("alert", "back", "18 of 18 phones answering again")])
        self.assertEqual(st["last_reboot"], 1120)
        # down again within the cooldown: alert, no reboot
        for t in (1400, 1460):
            st, acts = decide(st, 18, 0, True, t, SET)
        st, acts = decide(st, 18, 0, True, 1520, SET)
        self.assertEqual([a[0] for a in acts], ["alert"])
        self.assertIn("less than 30 min", acts[0][2])

    def test_no_ping_alerts_without_reboot(self):
        st = {"seen": True}
        for t in (0, 60, 120):
            st, acts = decide(st, 0, 0, False, t, SET)
        self.assertEqual([a[0] for a in acts], ["alert"])
        self.assertIn("does not ping", acts[0][2])

    def test_auto_reboot_off(self):
        st = {"seen": True}
        for t in (0, 60, 120):
            st, acts = decide(st, 10, 0, True, t, dict(SET, auto_reboot=False))
        self.assertEqual([a[0] for a in acts], ["alert"])
        self.assertIn("auto restart off", acts[0][2])

    def test_new_gateway_quiet_until_first_phone(self):
        st = None  # unit 3: added before it is cabled, no phones yet
        for t in range(0, 600, 60):
            st, acts = decide(st, 0, 0, False, t, SET)
            self.assertEqual(acts, [])
        for t in range(600, 6000, 60):  # cabled, pings, still no phones: never restarted
            st, acts = decide(st, 0, 0, True, t, SET)
            self.assertEqual(acts, [])
        st, acts = decide(st, 1, 1, True, 6000, SET)  # first phone answers: watched from now on
        self.assertEqual(acts, [])
        self.assertTrue(st["seen"])
        for t in (6060, 6120, 6180):
            st, acts = decide(st, 1, 0, True, t, SET)
        self.assertEqual([a[0] for a in acts], ["reboot", "alert"])

    def test_state_saved_before_1_6_6_counts_as_seen(self):
        st = {"bad": 0, "alerted": False, "last_reboot": 0}
        for t in (0, 60, 120):
            st, acts = decide(st, 18, 0, True, t, SET)
        self.assertEqual([a[0] for a in acts], ["reboot", "alert"])
