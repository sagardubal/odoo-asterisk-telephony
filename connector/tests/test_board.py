import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from pbx_connector import board, dialcode
from pbx_connector.config import Config

from .test_dialcode import make_agi


def board_cfg(**kw):
    c = Config()
    c.board_spool_dir = tempfile.mkdtemp(prefix="pbx-board-")
    c.boards = {"pantry": "Pantry", "reception": "Reception"}
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class BoardDialCodeTest(unittest.TestCase):
    def test_parse_boards_and_board_only_codes(self):
        codes = dialcode.parse_codes([
            ("511", "- | Tea for {name} | | pantry"),
            ("512", "gate-alerts | Visitor | 105 | Reception, pantry, BAD NAME!"),
            ("513", "- | nowhere to go"),
            ("514", "stores | Delivery"),
        ])
        self.assertEqual(sorted(codes), ["511", "512", "514"])
        self.assertEqual(codes["511"].target, "")
        self.assertEqual(codes["511"].boards, ("pantry",))
        self.assertEqual(codes["512"].boards, ("reception", "pantry"))
        self.assertEqual(codes["514"].boards, ())

    def test_board_only_code_is_sent_without_notify(self):
        cfg = board_cfg()
        cfg.dialcodes = dialcode.parse_codes([("511", "- | Tea for {name} | | pantry")])
        agi, out = make_agi("511", "106", "Alex", "1791.5")
        never = lambda c, p: self.fail("no WhatsApp target: must not post")  # noqa: E731
        self.assertEqual(dialcode.handle(agi, cfg, poster=never), "sent")
        ev = board.Store(cfg).events("pantry")
        self.assertEqual([m["text"] for m in ev["open"]], ["Tea for Alex"])
        self.assertEqual(ev["open"][0]["ext"], "106")
        self.assertEqual(board.Store(cfg).events("reception")["open"], [])

    def test_board_counts_when_whatsapp_fails(self):
        cfg = board_cfg()
        cfg.dialcodes = dialcode.parse_codes([("512", "gate-alerts | Visitor | | reception")])
        agi, out = make_agi("512", "105", "Security", "1791.6")
        r = dialcode.handle(agi, cfg, poster=lambda c, p: (False, "http_404"))
        self.assertEqual(r, "sent")
        self.assertIn("board ok", out.getvalue())

    def test_unknown_board_name_fails(self):
        cfg = board_cfg(boards={"reception": "Reception"})
        cfg.dialcodes = dialcode.parse_codes([("511", "- | Tea | | pantry")])
        agi, _ = make_agi("511", "106", "", "1")
        self.assertEqual(dialcode.handle(agi, cfg), "failed")


class StoreTest(unittest.TestCase):
    def test_post_is_idempotent_per_call(self):
        cfg = board_cfg()
        self.assertTrue(board.post(cfg, "511", "Tea", "106", "A", "pbx:1.1", ["pantry"], now=1000))
        self.assertTrue(board.post(cfg, "511", "Tea", "106", "A", "pbx:1.1", ["pantry"], now=1001))
        self.assertEqual(len(board.Store(cfg).events("pantry", now=1002)["open"]), 1)

    def test_done_expired_and_order(self):
        cfg = board_cfg(board_auto_clear_minutes=60)
        board.post(cfg, "511", "Tea", "106", "A", "pbx:1", ["pantry"], now=5000)
        board.post(cfg, "512", "Water", "107", "B", "pbx:2", ["pantry"], now=6000)
        board.post(cfg, "513", "Old", "108", "C", "pbx:3", ["pantry"], now=10)
        s = board.Store(cfg)
        ev = s.events("pantry", now=7000)
        self.assertEqual([m["text"] for m in ev["open"]], ["Tea", "Water"])
        self.assertTrue(ev["recent"][0]["expired"])
        self.assertTrue(s.mark_done("pantry", "pbx_1", now=7100))
        self.assertFalse(s.mark_done("reception", "pbx_2"))
        self.assertFalse(s.mark_done("pantry", "nope"))
        ev = s.events("pantry", now=7200)
        self.assertEqual([m["text"] for m in ev["open"]], ["Water"])
        self.assertEqual(ev["recent"][0]["text"], "Tea")
        self.assertEqual(ev["recent"][0]["done_at"], 7100)

    def test_prune_old_files(self):
        cfg = board_cfg(board_retention_days=1)
        board.post(cfg, "511", "Tea", "106", "A", "pbx:1", ["pantry"])
        for n in os.listdir(cfg.board_spool_dir):
            os.utime(os.path.join(cfg.board_spool_dir, n), (1, 1))
        board.Store(cfg).prune()
        self.assertEqual(os.listdir(cfg.board_spool_dir), [])

    def test_ip_allowed(self):
        from pbx_connector.netacl import ip_allowed
        allow = ["10.0.0.0/16", "192.168.1.5"]
        self.assertTrue(ip_allowed("10.0.8.50", allow))
        self.assertTrue(ip_allowed("192.168.1.5", allow))
        self.assertFalse(ip_allowed("203.0.113.77", allow))
        self.assertFalse(ip_allowed("10.0.8.50", []))  # empty list denies


class HttpTest(unittest.TestCase):
    def serve(self, **kw):
        cfg = board_cfg(board_bind="127.0.0.1", board_port=0, board_allowed_ips=["127.0.0.0/8"], **kw)
        srv = board.make_server(cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return cfg, f"http://127.0.0.1:{srv.server_address[1]}"

    def get(self, url, data=None):
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    def test_page_events_done(self):
        cfg, base = self.serve()
        board.post(cfg, "511", "Tea for <b>Alex</b>", "106", "Alex", "pbx:9", ["pantry"])
        st, page = self.get(base + "/board/pantry")
        self.assertEqual(st, 200)
        self.assertIn(b"<title>Pantry board</title>", page)
        st, raw = self.get(base + "/board/pantry/events")
        data = json.loads(raw)
        self.assertEqual(data["title"], "Pantry")
        self.assertEqual(data["open"][0]["text"], "Tea for <b>Alex</b>")  # page uses textContent
        st, raw = self.get(base + "/board/pantry/done", json.dumps({"id": "pbx_9"}).encode())
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(self.get(base + "/board/pantry/events")[1])["open"], [])
        self.assertEqual(self.get(base + "/board/kitchen")[0], 404)

    def test_ip_and_key(self):
        cfg, base = self.serve(board_key="k1")
        self.assertEqual(self.get(base + "/board/pantry")[0], 403)
        self.assertEqual(self.get(base + "/board/pantry?k=k1")[0], 200)
        cfg.board_allowed_ips = ["10.0.0.0/16"]
        self.assertEqual(self.get(base + "/board/pantry?k=k1")[0], 403)
        cfg.board_allowed_ips = []  # empty allow-list denies everyone
        self.assertEqual(self.get(base + "/board/pantry?k=k1")[0], 403)


if __name__ == "__main__":
    unittest.main()
