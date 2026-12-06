import os
import random
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import pa_agent as pa

TZ = ZoneInfo("Europe/Berlin")


class DueTest(unittest.TestCase):
    def sch(self, **kw):
        base = {"id": 1, "time": "13:30", "days": [0, 1, 2, 3, 4, 5], "date_from": False,
                "date_to": False}
        base.update(kw)
        return base

    def test_fires_once_in_window(self):
        mon = datetime(2026, 10, 12, 13, 30, 20, tzinfo=TZ)  # Monday
        fired = set()
        self.assertEqual(len(pa.due_schedules([self.sch()], mon, fired)), 1)
        fired.add("1@2026-10-12")
        self.assertEqual(pa.due_schedules([self.sch()], mon, fired), [])

    def test_not_before_or_long_after(self):
        self.assertEqual(pa.due_schedules([self.sch()], datetime(2026, 10, 12, 13, 29, 59, tzinfo=TZ), set()), [])
        self.assertEqual(pa.due_schedules([self.sch()], datetime(2026, 10, 12, 13, 33, tzinfo=TZ), set()), [])

    def test_days_and_dates(self):
        sun = datetime(2026, 10, 18, 13, 30, 5, tzinfo=TZ)
        self.assertEqual(pa.due_schedules([self.sch()], sun, set()), [])
        mon = datetime(2026, 10, 12, 13, 30, 5, tzinfo=TZ)
        self.assertEqual(pa.due_schedules([self.sch(date_from="2026-10-13")], mon, set()), [])
        self.assertEqual(pa.due_schedules([self.sch(date_to="2026-10-11")], mon, set()), [])
        self.assertEqual(len(pa.due_schedules([self.sch(date_to="2026-10-12")], mon, set())), 1)


class PlaylistTest(unittest.TestCase):
    def test_folder_and_repeat_and_chime(self):
        d = tempfile.mkdtemp()
        for n in ("b.mp3", "a.MP3", "notes.pdf", ".hidden.mp3"):
            open(os.path.join(d, n), "w").close()
        self.assertEqual([os.path.basename(f) for f in pa.expand_local(d)], ["a.MP3", "b.mp3"])
        self.assertEqual(pa.expand_local(os.path.join(d, "missing.mp3")), [])
        audios = [{"id": 1, "source": "local", "local_path": d},
                  {"id": 2, "source": "local", "local_path": os.path.join(d, "a.MP3")},
                  {"id": 9, "source": "local", "local_path": os.path.join(d, "b.mp3")}]

        def resolve(a, shuffle=False):
            return pa.expand_local(a["local_path"], shuffle=shuffle)

        pl = pa.build_playlist([2, 7], audios, resolve, chime=9, repeat=2)
        self.assertEqual([i for i, _f in pl], [9, 2, 2])
        pl = pa.build_playlist([1], audios, resolve)
        self.assertEqual(len(pl), 2)
        shuffled = pa.build_playlist([1, 2], audios, resolve, shuffle=True, rng=random.Random(3))
        self.assertEqual(sorted(i for i, _f in shuffled), [1, 1, 2])


class NetstringTest(unittest.TestCase):
    def test_split_and_rest(self):
        msgs, rest = pa.netstrings(b'5:hello,3:abc,4:xy')
        self.assertEqual(msgs, [b"hello", b"abc"])
        self.assertEqual(rest, b"4:xy")
        msgs, rest = pa.netstrings(rest + b"zw,")
        self.assertEqual(msgs, [b"xyzw"])
        self.assertEqual(rest, b"")


class PagingTest(unittest.TestCase):
    def test_pause_and_resume(self):
        d = tempfile.mkdtemp()
        ini = os.path.join(d, "a.ini")
        with open(ini, "w") as fh:
            fh.write(f"[odoo]\nurl = http://127.0.0.1:9\nkey = k\n[player]\ncache_dir = {d}\n")
        agent = pa.Agent(ini)
        agent.cfg = {"device": {"volume": 40, "paging_volume": 90}}
        calls = []
        agent.player.pause = lambda v: calls.append(("pause", v))
        agent.player.resume = lambda v: calls.append(("resume", v))
        agent._on_baresip(b'{"event":true,"type":"CALL_ESTABLISHED","peeruri":"sip:100@x"}')
        agent._on_baresip(b'{"event":true,"type":"CALL_ESTABLISHED"}')
        agent._on_baresip(b'{"event":true,"type":"CALL_CLOSED"}')
        self.assertEqual(calls, [("pause", 90), ("resume", 40)])
        self.assertEqual(agent.reports[0]["trigger"], "paging")


class ResumeTest(unittest.TestCase):
    def test_music_resumes_after_announcement(self):
        d = tempfile.mkdtemp()
        ini = os.path.join(d, "a.ini")
        with open(ini, "w") as fh:
            fh.write(f"[odoo]\nurl = http://127.0.0.1:9\nkey = k\n[player]\ncache_dir = {d}\n")
        agent = pa.Agent(ini)
        song = os.path.join(d, "a.mp3")
        open(song, "w").close()
        agent.cfg = {"device": {"volume": 40}, "audios": [{"id": 1, "source": "local", "local_path": song}]}
        started = []
        agent.player.start = lambda title, pl, vol, loop_until=None, meta=None: started.append((title, loop_until))
        agent.player.busy = lambda: False
        sch = {"id": 6, "name": "Focus", "items": [1], "volume": 22}
        agent.music = (sch, 10000.0)
        self.assertTrue(agent.resume_music(now_ts=1000.0))
        self.assertEqual(started, [("Focus", 10000.0)])
        agent.music = (sch, 1030.0)  # under a minute left: not restarted
        self.assertFalse(agent.resume_music(now_ts=1000.0))
        self.assertIsNone(agent.music)
        agent.music = (sch, 10000.0)
        agent.player.busy = lambda: True  # announcement still playing
        self.assertFalse(agent.resume_music(now_ts=1000.0))
        agent.player.stop = lambda: None
        agent.run_command({"id": 1, "kind": "stop"})
        self.assertIsNone(agent.music)
        # start-up catch-up: 16:20 on a Monday is inside 14:35 + 220 min
        agent.player.busy = lambda: False
        started.clear()
        agent.cfg["schedules"] = [{"id": 6, "name": "Focus pm", "kind": "music", "time": "14:35",
                                   "days": [0], "items": [1], "duration_minutes": 220},
                                  {"id": 2, "name": "Anthem", "kind": "music", "time": "11:00",
                                   "days": [0], "items": [1], "duration_minutes": 0}]
        self.assertTrue(agent.catch_up(now=datetime(2026, 10, 12, 16, 20, tzinfo=TZ)))
        self.assertEqual(started[0][0], "Focus pm")
        self.assertIn("6@2026-10-12", agent.fired)
        self.assertFalse(agent.catch_up(now=datetime(2026, 10, 12, 18, 30, tzinfo=TZ)))


if __name__ == "__main__":
    unittest.main()
