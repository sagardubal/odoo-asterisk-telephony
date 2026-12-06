# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import base64
from datetime import datetime, timedelta

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

from ..models.pbx_pa_device import hash_key
from .pa_common import make_audio, make_tts, new_key


@tagged("post_install", "-at_install")
class TestPaModels(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.partner_id.tz = "Asia/Kolkata"
        cls.chime = make_audio(cls.env)
        cls.tts = make_tts(cls.env)
        cls.song = make_audio(cls.env, "Song 1", "music", b"ID3song")
        cls.dev = cls.env["pbx.pa.device"].create({"name": "Floor"})
        cls.dev2 = cls.env["pbx.pa.device"].create({"name": "Canteen"})

    # audio -------------------------------------------------------------
    def test_audio_validation(self):
        with self.assertRaises(ValidationError):
            self.env["pbx.pa.audio"].create({"name": "x", "source": "file"})
        with self.assertRaises(ValidationError):
            self.env["pbx.pa.audio"].create({"name": "x", "source": "tts", "tts_text": "  "})
        with self.assertRaises(ValidationError):
            make_audio(self.env, "Doc", filename="notes.pdf")

    def test_local_file_on_player(self):
        """audio already on the Pi (USB music) by path."""
        with self.assertRaises(ValidationError):
            self.env["pbx.pa.audio"].create({"name": "x", "source": "local", "local_path": "Music"})
        focus = self.env["pbx.pa.audio"].create({
            "name": "Focus music", "kind": "music", "source": "local",
            "local_path": " /media/ab/Music/Focus Music "})
        js = focus._pbx_pa_json()
        self.assertEqual((js["source"], js["local_path"], js["url"]),
                         ("local", "/media/ab/Music/Focus Music", False))
        before = focus.checksum
        focus.local_path = "/media/ab/Music/Morning Song"
        self.assertNotEqual(focus.checksum, before)
        self.assertEqual(self.dev.paging_volume, 80)
        self.assertEqual(self.dev._pbx_pa_config()["device"]["paging_volume"], 80)

    def test_checksum_changes_with_content(self):
        before_file, before_tts = self.chime.checksum, self.tts.checksum
        self.assertTrue(before_file and before_tts)
        self.chime.data = base64.b64encode(b"other bytes")
        self.tts.tts_text = "Lunch break starts now."
        self.assertNotEqual(self.chime.checksum, before_file)
        self.assertNotEqual(self.tts.checksum, before_tts)
        same = self.tts.checksum
        self.tts.tts_lang = "hi"
        self.assertNotEqual(self.tts.checksum, same)

    # schedule ----------------------------------------------------------
    def _sch(self, **kw):
        vals = {"name": "Tea", "start_time": 11.0, "item_ids": [(6, 0, self.tts.ids)],
                "chime_id": self.chime.id}
        vals.update(kw)
        return self.env["pbx.pa.schedule"].create(vals)

    def test_schedule_needs_items_and_valid_time(self):
        with self.assertRaises(ValidationError):
            self._sch(item_ids=[(5, 0, 0)])
        with self.assertRaises(ValidationError):
            self._sch(start_time=24.5)
        with self.assertRaises(ValidationError):
            self._sch(date_from="2026-10-20", date_to="2026-10-10")

    def test_schedule_json_and_days(self):
        sch = self._sch(start_time=13.5, sun=False)
        js = sch._pbx_pa_json()
        self.assertEqual(js["time"], "13:30")
        self.assertEqual(js["days"], [0, 1, 2, 3, 4, 5])
        self.assertEqual(js["items"], self.tts.ids)
        self.assertEqual(js["chime"], self.chime.id)
        self.assertEqual(sch.days_label, "Mon-Sat")

    def test_next_run_in_india_time(self):
        sch = self._sch(start_time=11.0)
        # Sat 10 Oct 2026 05:00 UTC = 10:30 IST -> today 11:00 IST = 05:30 UTC
        self.assertEqual(sch._pbx_next_run(datetime(2026, 10, 10, 5, 0)), datetime(2026, 10, 10, 5, 30))
        # Sat 06:00 UTC = 11:30 IST -> Sunday is off -> Monday 12 Oct 05:30 UTC
        self.assertEqual(sch._pbx_next_run(datetime(2026, 10, 10, 6, 0)), datetime(2026, 10, 12, 5, 30))
        sch.date_to = "2026-10-11"
        self.assertFalse(sch._pbx_next_run(datetime(2026, 10, 10, 6, 0)))

    def test_device_scope(self):
        everyone = self._sch(name="All")
        only2 = self._sch(name="Canteen only", device_ids=[(6, 0, self.dev2.ids)])
        self.assertIn(everyone, self.dev._pbx_pa_schedules())
        self.assertNotIn(only2, self.dev._pbx_pa_schedules())
        self.assertIn(only2, self.dev2._pbx_pa_schedules())
        cfg = self.dev._pbx_pa_config()
        self.assertEqual({a["id"] for a in cfg["audios"]}, {self.chime.id, self.tts.id})
        self.assertEqual(cfg["timezone"], "Asia/Kolkata")
        self.assertTrue(cfg["config_version"])

    def test_config_version_changes(self):
        self._sch()
        v1 = self.dev._pbx_pa_config()["config_version"]
        self.tts.tts_text = "Changed"
        self.assertNotEqual(self.dev._pbx_pa_config()["config_version"], v1)

    # key ---------------------------------------------------------------
    def test_key_only_hash_stored(self):
        key = new_key(self.dev)
        self.assertTrue(key.startswith("pbx_pa_"))
        self.assertEqual(self.dev.sudo().key_hash, hash_key(key))
        self.assertNotIn(key, self.dev.key_prefix)
        self.assertEqual(self.env["pbx.pa.device"]._pbx_pa_from_key(key), self.dev)
        self.assertFalse(self.env["pbx.pa.device"]._pbx_pa_from_key("pbx_pa_wrong"))
        new_key(self.dev)
        self.assertFalse(self.env["pbx.pa.device"]._pbx_pa_from_key(key), "old key revoked")

    # commands / heartbeat -------------------------------------------------
    def test_play_now_wizard_and_heartbeat(self):
        action = self.tts.action_play_now()
        wiz = self.env["pbx.pa.play.wizard"].with_context(action["context"]).create({"repeat": 2})
        self.assertEqual(wiz.device_ids, self.dev | self.dev2)
        wiz.action_send()
        cmd = self.env["pbx.pa.command"].search([("device_id", "=", self.dev.id)])
        self.assertEqual(cmd.state, "pending")
        out = self.dev._pbx_pa_heartbeat({"version": "1.0", "playing": "idle"}, ip="10.0.8.50")
        self.assertEqual([c["id"] for c in out["commands"]], cmd.ids)
        self.assertEqual(out["commands"][0]["repeat"], 2)
        self.assertEqual(cmd.state, "sent")
        self.assertTrue(self.dev.online)
        self.assertEqual(self.dev.last_ip, "10.0.8.50")
        self.assertFalse(self.dev._pbx_pa_heartbeat({})["commands"], "sent only once")
        self.dev._pbx_pa_heartbeat({"played": [{"at": "2026-10-11T11:00:02", "name": "Break start",
                                                 "command_id": cmd.id, "result": "ok"}],
                                     "durations": [{"audio_id": self.tts.id, "seconds": 4.2}]})
        self.assertEqual(cmd.state, "done")
        log = self.env["pbx.pa.log"].search([("device_id", "=", self.dev.id)])
        self.assertEqual((log.name, log.trigger, log.result), ("Break start", "manual", "ok"))
        self.assertEqual(self.tts.duration, 4.2)

    def test_foreign_command_not_acked(self):
        self.dev2.action_stop()
        cmd = self.env["pbx.pa.command"].search([("device_id", "=", self.dev2.id)])
        self.dev._pbx_pa_heartbeat({"played": [{"name": "x", "command_id": cmd.id}]})
        self.assertEqual(cmd.state, "pending", "a player cannot ack another player's command")

    def test_run_now_and_expiry(self):
        sch = self._sch(device_ids=[(6, 0, self.dev.ids)])
        sch.action_run_now()
        cmd = self.env["pbx.pa.command"].search([("schedule_id", "=", sch.id)])
        self.assertEqual(cmd.device_id, self.dev)
        self.assertEqual(cmd.chime_id, self.chime)
        cmd.flush_recordset()
        self.env.cr.execute("UPDATE pbx_pa_command SET create_date = %s WHERE id = %s",
                            (fields.Datetime.now() - timedelta(minutes=15), cmd.id))
        cmd.invalidate_recordset()
        self.env["pbx.pa.command"]._cron_expire()
        self.assertEqual(cmd.state, "expired")

    # dashboard ---------------------------------------------------------
    def test_dashboard(self):
        sch = self._sch(name="Lunch", start_time=13.0, mon=True, tue=True, wed=True, thu=True,
                        fri=True, sat=True, sun=True, device_ids=[(6, 0, self.dev.ids)])
        self.dev._pbx_pa_heartbeat({"played": [{"at": fields.Datetime.to_string(fields.Datetime.now()),
                                                 "name": "Lunch", "schedule_id": sch.id}]})
        data = self.env["pbx.pa.device"].get_pa_dashboard()
        self.assertEqual(data["kpis"]["players_total"], 2)
        self.assertEqual(data["kpis"]["players_online"], 1)
        row = [r for r in data["today"] if r["id"] == sch.id][0]
        self.assertEqual(row["status"], "played")
        self.assertEqual(row["players"], "Floor")
        self.assertEqual(data["recent"][0]["name"], "Lunch")
        self.assertIn(self.tts.id, [q["id"] for q in data["quick"]])
        self.assertNotIn(self.song.id, [q["id"] for q in data["quick"]], "music is not quick-play")
