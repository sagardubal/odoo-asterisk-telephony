# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import json
import os
import tempfile
import unittest

from pbx_connector import pickupgroups

GROUPS = [
    {"name": "Sales", "members": [
        {"name": "Vera Chambers", "devices": ["132", "99132"]},
        {"name": "Abe Sample", "devices": ["148", "99148"]},
        {"name": "Vic Sample", "devices": ["99149"]},
    ]},
    {"name": "HR", "members": [{"name": "Uma Sample", "devices": ["121", "99121"]}]},
]


class TestPickupGroups(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = os.path.join(self.dir, "directory.json")
        self.target = os.path.join(self.dir, "extensions_pbx_pickup.conf")
        self.reloads = []

    def runner(self, args, **kw):
        self.reloads.append(args)

    def write_cache(self, data):
        with open(self.cache, "w") as fh:
            json.dump(data, fh)

    def test_render_others_only_and_single_member_groups_skipped(self):
        text = pickupgroups.render(GROUPS)
        self.assertIn("exten => 132,1,Set(DP_PG=PJSIP/148&PJSIP/99148&PJSIP/99149)", text)
        self.assertIn("exten => 99149,1,Set(DP_PG=PJSIP/132&PJSIP/99132&PJSIP/148&PJSIP/99148)", text)
        self.assertNotIn("exten => 121,", text)  # HR has one person: nobody to pick up from

    def test_junk_from_odoo_never_reaches_the_dialplan(self):
        text = pickupgroups.render([{"name": "Evil\n[ctx]", "members": [
            {"name": "A;b\nexten => x", "devices": ["101", "1)&System(rm"]},
            {"name": "B", "devices": ["102"]}]}])
        self.assertNotIn("System", text)
        self.assertNotIn("[ctx]", text)
        self.assertEqual(text.count("exten =>"), 2)

    def test_sync_writes_once_and_reloads_only_on_change(self):
        self.write_cache({"people": [], "pickup_groups": GROUPS})
        self.assertEqual(pickupgroups.sync(self.cache, self.target, self.runner), "updated")
        self.assertEqual(pickupgroups.sync(self.cache, self.target, self.runner), "unchanged")
        self.assertEqual(len(self.reloads), 1)
        self.assertEqual(self.reloads[0], ["asterisk", "-rx", "dialplan reload"])

    def test_older_odoo_without_groups_leaves_the_file_alone(self):
        with open(self.target, "w") as fh:
            fh.write("hand-made\n")
        self.write_cache({"people": [{"name": "x"}]})
        self.assertEqual(pickupgroups.sync(self.cache, self.target, self.runner), "no-data")
        with open(self.target) as fh:
            self.assertEqual(fh.read(), "hand-made\n")
        self.assertEqual(self.reloads, [])


if __name__ == "__main__":
    unittest.main()
