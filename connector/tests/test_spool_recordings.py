import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from pbx_connector.odoo import OdooClient
from pbx_connector.queues import render
from pbx_connector.recordings import make_server, resolve, sign
from pbx_connector.spool import Spool

from .helpers import FakeOdoo, make_cfg, write_file


class TestSpool(unittest.TestCase):
    def setUp(self):
        self.odoo = FakeOdoo()
        self.cfg = make_cfg(base_url=self.odoo.url)
        self.clock = [100.0]
        self.spool = Spool(self.cfg, OdooClient(self.cfg), now=lambda: self.clock[0])

    def tearDown(self):
        self.odoo.close()

    def test_retry_backoff_and_dead_letter(self):
        self.spool.put({"uniqueid": "a.1"})
        self.clock[0] += 0.01
        self.spool.put({"uniqueid": "b/2"})  # unsafe chars in file name
        self.odoo.responses = [(503, {}, 0)]
        self.assertEqual(self.spool.flush(), (0, 0, 2))  # Odoo down -> keep both
        self.assertEqual(self.spool.flush(), (0, 0, 2))  # backing off: no request
        self.assertEqual(len(self.odoo.requests), 1)
        self.clock[0] += 3
        self.odoo.responses = [(200, {"ok": True}, 0), (400, {"ok": False}, 0)]
        self.assertEqual(self.spool.flush(), (1, 1, 0))
        self.assertEqual(os.listdir(self.spool.dead)[0].endswith("-b_2.json"), True)
        self.assertEqual(self.odoo.requests[-2]["json"], {"uniqueid": "a.1"})
        self.assertEqual(self.odoo.requests[-1]["token"], "tok")

    def test_survives_restart(self):
        self.spool.put({"uniqueid": "c.3"})
        again = Spool(self.cfg, OdooClient(self.cfg))
        self.assertEqual(again.flush(), (1, 0, 0))


class TestRecordings(unittest.TestCase):
    def setUp(self):
        self.mon = tempfile.mkdtemp(prefix="pbx-mon-")
        self.cfg = make_cfg(monitor_dir=self.mon, rec_secret="rs", rec_bind="127.0.0.1",
                            rec_port=0, rec_allowed_ips=["127.0.0.1"])
        self.rel = "2026/09/21/in-1.wav"
        write_file(os.path.join(self.mon, self.rel), b"RIFF0123456789")
        write_file(os.path.join(os.path.dirname(self.mon), "secret.wav"), b"nope")

    def _url(self, rel, exp=None, sig=None):
        exp = exp or int(time.time()) + 60
        sig = sig or sign("rs", rel, exp)
        return f"/recording?file={rel}&exp={exp}&sig={sig}"

    def test_resolve_rules(self):
        now = int(time.time())
        ok = resolve(self.cfg, self.rel, now + 60, sign("rs", self.rel, now + 60), "127.0.0.1")
        self.assertEqual(ok[0], 200)
        self.assertEqual(resolve(self.cfg, self.rel, now - 1, sign("rs", self.rel, now - 1), "127.0.0.1")[0], 403)
        self.assertEqual(resolve(self.cfg, self.rel, now + 3600, sign("rs", self.rel, now + 3600), "127.0.0.1")[0], 403)
        self.assertEqual(resolve(self.cfg, self.rel, now + 60, "0" * 64, "127.0.0.1")[0], 403)
        self.assertEqual(resolve(self.cfg, self.rel, now + 60, sign("rs", self.rel, now + 60), "10.9.9.9")[0], 403)
        bad = "../secret.wav"
        self.assertEqual(resolve(self.cfg, bad, now + 60, sign("rs", bad, now + 60), "127.0.0.1")[0], 404)
        other = "2026/09/21/../../../../etc/passwd"
        self.assertEqual(resolve(self.cfg, other, now + 60, sign("rs", other, now + 60), "127.0.0.1")[0], 404)
        self.cfg.rec_secret = ""
        self.assertEqual(resolve(self.cfg, self.rel, now + 60, "x", "127.0.0.1")[0], 503)

    def test_http_full_and_range(self):
        server = make_server(self.cfg)
        import threading

        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(base + self._url(self.rel)) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers["Content-Type"], "audio/wav")
                self.assertEqual(r.read(), b"RIFF0123456789")
            req = urllib.request.Request(base + self._url(self.rel), headers={"Range": "bytes=4-7"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.headers["Content-Range"], "bytes 4-7/14")
                self.assertEqual(r.read(), b"0123")
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + self._url(self.rel, sig="f" * 64))
            self.assertEqual(e.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()


class TestQueues(unittest.TestCase):
    def test_render(self):
        data = {"default_queue": "400", "queues": [
            {"queue_extension": "410", "name": "Tele Sales", "strategy": "ringall",
             "members": [{"extension": "301"}, {"extension": "302"}]}]}
        md = render(data)
        self.assertIn("| 410 | Tele Sales | ringall | 301,0<br>302,0 |", md)
        self.assertIn('"queue_extension": "410"', render(data, "json"))
