# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import json

from odoo.tests import HttpCase, tagged

from .pa_common import make_audio, make_tts, new_key


@tagged("post_install", "-at_install")
class TestPaApi(HttpCase):
    def setUp(self):
        super().setUp()
        self.chime = make_audio(self.env, data=b"chime-bytes")
        self.tts = make_tts(self.env)
        self.other = make_audio(self.env, "Not scheduled", "music", b"secret-song")
        self.dev = self.env["pbx.pa.device"].create({"name": "Floor"})
        self.env["pbx.pa.schedule"].create({
            "name": "Tea", "start_time": 11.0, "chime_id": self.chime.id,
            "item_ids": [(6, 0, self.tts.ids)]})
        self.key = new_key(self.dev)
        self.hdr = {"Authorization": "Bearer " + self.key}

    def test_auth(self):
        self.assertEqual(self.url_open("/pbx_pa/api/v1/config").status_code, 401)
        r = self.url_open("/pbx_pa/api/v1/config", headers={"Authorization": "Bearer pbx_pa_nope"})
        self.assertEqual(r.status_code, 401)
        self.dev.active = False
        self.assertEqual(self.url_open("/pbx_pa/api/v1/config", headers=self.hdr).status_code, 401)

    def test_config(self):
        r = self.url_open("/pbx_pa/api/v1/config", headers=self.hdr)
        self.assertEqual(r.status_code, 200)
        cfg = r.json()
        self.assertEqual(cfg["device"]["name"], "Floor")
        self.assertEqual(len(cfg["schedules"]), 1)
        ids = {a["id"] for a in cfg["audios"]}
        self.assertEqual(ids, {self.chime.id, self.tts.id})
        tts = [a for a in cfg["audios"] if a["id"] == self.tts.id][0]
        self.assertEqual((tts["source"], tts["url"], tts["tts_text"]), ("tts", False, "Tea break starts now."))

    def test_audio_download_scoped(self):
        r = self.url_open("/pbx_pa/api/v1/audio/%d" % self.chime.id, headers=self.hdr)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"chime-bytes")
        self.assertEqual(r.headers["X-Checksum-Sha256"], self.chime.checksum)
        self.assertEqual(self.url_open("/pbx_pa/api/v1/audio/%d" % self.other.id,
                                       headers=self.hdr).status_code, 404, "not used by this player")
        self.assertEqual(self.url_open("/pbx_pa/api/v1/audio/%d" % self.chime.id).status_code, 401)
        # a Play now makes the audio downloadable for that player
        self.env["pbx.pa.command"].create({"device_id": self.dev.id, "audio_ids": [(6, 0, self.other.ids)]})
        self.assertEqual(self.url_open("/pbx_pa/api/v1/audio/%d" % self.other.id,
                                       headers=self.hdr).status_code, 200)

    def test_heartbeat(self):
        self.dev.action_stop()
        body = json.dumps({"version": "0.1", "playing": "Song 1", "status": "ok"})
        r = self.url_open("/pbx_pa/api/v1/heartbeat", data=body, headers=self.hdr)
        self.assertEqual(r.status_code, 200)
        out = r.json()
        self.assertEqual([c["kind"] for c in out["commands"]], ["stop"])
        self.assertTrue(out["config_version"])
        self.dev.invalidate_recordset()
        self.assertEqual((self.dev.agent_version, self.dev.now_playing), ("0.1", "Song 1"))
        self.assertEqual(self.url_open("/pbx_pa/api/v1/heartbeat", data="{bad",
                                       headers=self.hdr).status_code, 400)
