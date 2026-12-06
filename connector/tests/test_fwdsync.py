# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import os
import tempfile
import unittest
from types import SimpleNamespace

from pbx_connector.fwdsync import FwdSync, desired, render_moh
from pbx_connector.odoo import OdooError

P = "Local/123@ring-device/n&Local/99216@ring-device/n"
S = "Local/100@ring-device/n"


class FakeClient:
    def __init__(self, data):
        self.data = data

    def get(self, path, params, timeout):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class Runner:
    def __init__(self, ffmpeg_ok=True):
        self.cmds, self.ffmpeg_ok = [], ffmpeg_ok

    def __call__(self, args, **kw):
        if args[0] == "ffmpeg":
            if self.ffmpeg_ok:
                open(args[-1], "wb").write(b"RIFF")
            return SimpleNamespace(returncode=0 if self.ffmpeg_ok else 1)
        self.cmds.append(args[2])
        return SimpleNamespace(returncode=0)


def row(**kw):
    base = {"id": 11, "did": "9876520020", "forward": True, "tune": "default", "tune_version": 0,
            "stages": [{"targets": P, "seconds": 20}, {"targets": S, "seconds": 30}]}
    base.update(kw)
    return base


class TestFwdSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.paths = dict(state_path=os.path.join(d, "state.json"), moh_dir=os.path.join(d, "moh"),
                          moh_conf=os.path.join(d, "moh_did.conf"), moh_custom=os.path.join(d, "moh_custom.conf"))
        self.cfg = SimpleNamespace(base_url="http://odoo", token="t", event_timeout=5,
                                   fwdsync_outcid_did_prefix="")

    def tearDown(self):
        self.tmp.cleanup()

    def sync(self, data, runner=None, fetch=lambda i: b"ID3"):
        runner = runner or Runner()
        res = FwdSync(self.cfg, client=FakeClient(data), runner=runner, fetch=fetch, **self.paths).sync()
        return res, runner.cmds

    def test_desired(self):
        bad = [{"targets": "rm -rf /;", "seconds": 20}]
        want = desired([row(), row(id=12, did="9876520021", forward=False, tune="none"),
                        row(did="bad"), row(id=13, did="9876520022", stages=bad)])
        self.assertEqual(want[("PBX/fwd1", "9876520020")], P)
        self.assertEqual(want[("PBX/fwd1s", "9876520020")], "20")
        self.assertEqual(want[("PBX/fwd2", "9876520020")], S)
        self.assertEqual(want[("PBX/did_tune", "9876520021")], "none")
        self.assertNotIn(("PBX/fwd1", "9876520021"), want)
        self.assertNotIn(("PBX/fwd1", "9876520022"), want)  # unsafe target dropped
        self.assertEqual(len([k for k in want if k[1] == "bad"]), 0)

    def test_desired_persons(self):
        want = desired([], [
            {"id": 7, "devices": P, "mobile": "919990011111", "ext": "123"},
            {"id": 8, "devices": "", "mobile": "919876520016", "ext": ""},
            {"id": 9, "devices": P, "mobile": "12345"},          # bad mobile: skipped
            {"id": 10, "devices": "x;y", "mobile": "919876520023", "ext": "1;2"},
        ])
        self.assertEqual(want[("PBX/person", "7")], f"{P}|919990011111|123")
        self.assertEqual(want[("PBX/person", "8")], "|919876520016|")
        self.assertNotIn(("PBX/person", "9"), want)
        self.assertEqual(want[("PBX/person", "10")], "|919876520023|")  # unsafe parts dropped

    def test_desired_outcid(self):
        person = "Local/7@ring-person/n"
        want = desired([
            row(did="9876520021", stages=[{"targets": S, "seconds": 20}]),
            row(did="9876520020", stages=[{"targets": person, "seconds": 20}, {"targets": S}]),
            row(did="9111100005", stages=[{"targets": "Local/131@ring-device/n"}]),
        ], [{"id": 7, "devices": P, "mobile": "919990011111", "ext": "123"}], outcid_prefix="987652")
        self.assertEqual(want[("PBX/outcid", "123")], "9876520020")    # via the person
        self.assertEqual(want[("PBX/outcid", "99216")], "9876520020")
        self.assertEqual(want[("PBX/outcid", "100")], "9876520021")    # P2 of 0011 ignored
        self.assertNotIn(("PBX/outcid", "131"), want)                   # not on the prefix

    def test_old_odoo_or_unreachable_changes_nothing(self):
        self.assertEqual(self.sync({"people": []}), ("no-data", []))
        self.assertEqual(self.sync(OdooError("down")), ("no-data", []))

    def test_put_then_unchanged_then_delete(self):
        res, cmds = self.sync({"did_forwarding": [row()]})
        self.assertEqual(res, "updated")
        self.assertIn(f'database put PBX/fwd1 9876520020 "{P}"', cmds)
        self.assertIn('database put PBX/fwd2s 9876520020 "30"', cmds)
        res, cmds = self.sync({"did_forwarding": [row()]})
        self.assertEqual((res, [c for c in cmds if c.startswith("database")]), ("unchanged", []))
        res, cmds = self.sync({"did_forwarding": []})
        self.assertEqual(res, "updated")
        self.assertIn("database del PBX/fwd1 9876520020", cmds)
        self.assertIn("database del PBX/fwd2 9876520020", cmds)
        person = {"id": 7, "devices": P, "mobile": "919990011111", "ext": "123"}
        res, cmds = self.sync({"did_forwarding": [], "ring_persons": [person]})
        self.assertIn(f'database put PBX/person 7 "{P}|919990011111|123"', cmds)
        res, cmds = self.sync({"did_forwarding": [], "ring_persons": []})
        self.assertIn("database del PBX/person 7", cmds)

    def test_custom_tune_installed_once(self):
        r = row(tune="custom", tune_version=2)
        res, cmds = self.sync({"did_forwarding": [r]})
        self.assertIn('database put PBX/did_tune 9876520020 "did-11"', cmds)
        self.assertIn("moh reload", cmds)
        self.assertTrue(os.path.exists(os.path.join(self.paths["moh_dir"], "did-11", "tune.wav")))
        conf = open(self.paths["moh_conf"]).read()
        self.assertIn("[did-11]", conf)
        self.assertIn("#include moh_did.conf", open(self.paths["moh_custom"]).read())
        fetched = []
        res, cmds = self.sync({"did_forwarding": [r]}, fetch=lambda i: fetched.append(i) or b"x")
        self.assertEqual((res, fetched), ("unchanged", []))
        self.sync({"did_forwarding": [row(tune="custom", tune_version=3)]},
                  fetch=lambda i: fetched.append(i) or b"x")
        self.assertEqual(fetched, [11])

    def test_failed_tune_keeps_default(self):
        res, cmds = self.sync({"did_forwarding": [row(tune="custom", tune_version=1)]},
                              runner=Runner(ffmpeg_ok=False))
        self.assertFalse(any("PBX/did_tune" in c for c in cmds))
        self.assertNotIn("[did-11]", open(self.paths["moh_conf"]).read())

    def test_render_moh(self):
        self.assertIn("directory=/var/lib/asterisk/moh/did-5", render_moh({5}))


if __name__ == "__main__":
    unittest.main()
