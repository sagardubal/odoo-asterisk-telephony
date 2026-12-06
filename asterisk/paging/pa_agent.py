#!/usr/bin/env python3
# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""PA player for the Raspberry Pi (Odoo the Odoo telephony addon > PA / Announcements).

Standard library only (Python >= 3.11). Runs as a systemd *user* service next
to baresip (live paging on the PA extension), so both play through PipeWire.

Every 30 s: POST /pbx_pa/api/v1/heartbeat (status + what was played) ->
commands (Play now / Stop) and the config version; a new version -> GET
/config, kept on disk so schedules still play when Odoo or the network is
down. Uploaded files are cached by checksum; "File on the player" audio is a
local file or folder (the USB music drive); text-to-speech uses Piper when it
is installed.

Schedules run on the Pi's clock in the company time zone. A schedule that
starts stops whatever is playing (latest wins). Music loops its playlist for
duration_minutes (0 = once). While someone speaks on the paging number
(baresip ctrl_tcp events) the music pauses and the paging volume applies.
1.1.0 (12 Oct 2026): an announcement or Play now no longer ends the music
slot - when it is over, the music schedule that is still within its time
starts again for the minutes left (a Stop command ends the slot).

Config: ~/.config/pbx-pa/agent.ini
    [odoo]
    url = https://odoo.example.com
    key = <device key from PA > Players > New key>
    [player]
    cache_dir = ~/.cache/pbx-pa
    baresip_ctrl = 127.0.0.1:4444
    piper = /opt/piper/piper
    piper_voices = /opt/piper/voices
"""

import configparser
import hashlib
import json
import logging
import os
import random
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

VERSION = "1.1.0"
AUDIO_EXT = (".mp3", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".flac", ".opus", ".mpeg", ".mp4")
HEARTBEAT_S = 30
_log = logging.getLogger("pbx-pa")


# ----------------------------------------------------------------------
# pure helpers (unit tested)
# ----------------------------------------------------------------------
def due_schedules(schedules, now_local, fired, window_s=120):
    """Schedules that start now: same weekday (0 = Monday), within dates,
    HH:MM reached less than ``window_s`` ago, not fired today. ``fired`` is
    a set of "id@YYYY-MM-DD" keys (updated by the caller)."""
    out = []
    today = now_local.date()
    for sch in schedules:
        if now_local.weekday() not in (sch.get("days") or []):
            continue
        if sch.get("date_from") and today.isoformat() < sch["date_from"]:
            continue
        if sch.get("date_to") and today.isoformat() > sch["date_to"]:
            continue
        try:
            h, m = (int(x) for x in str(sch.get("time") or "").split(":"))
        except ValueError:
            continue
        start = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
        age = (now_local - start).total_seconds()
        key = f"{sch.get('id')}@{today.isoformat()}"
        if 0 <= age < window_s and key not in fired:
            out.append(sch)
    return out


def expand_local(path, shuffle=False, rng=random):
    """A local file -> [file]; a folder -> its audio files (name order or shuffled)."""
    if os.path.isdir(path):
        files = sorted(os.path.join(path, f) for f in os.listdir(path)
                       if f.lower().endswith(AUDIO_EXT) and not f.startswith("."))
        if shuffle:
            rng.shuffle(files)
        return files
    return [path] if os.path.isfile(path) else []


def build_playlist(item_ids, audios, resolve, chime=None, repeat=1, shuffle=False, rng=random):
    """[(audio_id, file)] for a play: chime first, the items ``repeat`` times.
    ``resolve(audio) -> [files]`` (empty when not available)."""
    by_id = {a["id"]: a for a in audios}
    out = []
    if chime and chime in by_id:
        out += [(chime, f) for f in resolve(by_id[chime])]
    items = [i for i in item_ids if i in by_id]
    if shuffle:
        items = items[:]
        rng.shuffle(items)
    for _n in range(max(1, int(repeat or 1))):
        for i in items:
            out += [(i, f) for f in resolve(by_id[i], shuffle=shuffle)]
    return out


def netstrings(buf):
    """Split baresip ctrl_tcp netstrings: (messages, rest)."""
    msgs = []
    while True:
        colon = buf.find(b":")
        if colon <= 0 or not buf[:colon].isdigit():
            return msgs, buf
        n = int(buf[:colon])
        end = colon + 1 + n
        if len(buf) < end + 1:
            return msgs, buf
        msgs.append(buf[colon + 1:end])
        buf = buf[end + 1:]  # skip the trailing ","


def utc_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ----------------------------------------------------------------------
# audio output
# ----------------------------------------------------------------------
def set_volume(percent):
    try:
        p = max(0, min(100, int(percent)))
        subprocess.run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{p}%"],
                       check=False, timeout=5, capture_output=True)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        _log.warning("volume: %s", e)


def media_seconds(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", path],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        return float(out) if out else 0.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


class Player:
    """Plays one playlist at a time in a thread; stop() ends it, pause() /
    resume() hold it (SIGSTOP / SIGCONT on ffplay) for live paging."""

    def __init__(self, report):
        self.report = report  # report(dict) -> queued for the heartbeat
        self.lock = threading.Lock()
        self.thread = None
        self.stop_evt = threading.Event()
        self.proc = None
        self.paused = False
        self.title = ""
        self.volume = None

    def busy(self):
        return bool(self.thread and self.thread.is_alive())

    def start(self, title, playlist, volume, loop_until=None, meta=None):
        self.stop()
        self.stop_evt = threading.Event()
        self.title = title
        self.volume = volume
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       args=(title, playlist, volume, loop_until, meta or {},
                                             self.stop_evt))
        self.thread.start()

    def _run(self, title, playlist, volume, loop_until, meta, stop_evt):
        played_any = False
        error = ""
        if not playlist:
            self.report(dict(meta, at=utc_iso(), name=title, result="failed",
                             message="nothing to play (file missing?)"))
            return
        if not self.paused:
            set_volume(volume)
        while not stop_evt.is_set():
            for _aid, path in playlist:
                if stop_evt.is_set():
                    break
                if loop_until and time.time() >= loop_until:
                    stop_evt.set()
                    break
                env = dict(os.environ, SDL_AUDIODRIVER=os.environ.get("SDL_AUDIODRIVER", "pulseaudio"))
                try:
                    with self.lock:
                        self.proc = subprocess.Popen(
                            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error", path],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=env)
                    while self.proc.poll() is None:
                        if stop_evt.wait(0.5):
                            break
                        if loop_until and time.time() >= loop_until:
                            stop_evt.set()
                            break
                    self._kill()
                    played_any = True
                except OSError as e:
                    error = str(e)[:150]
                    stop_evt.set()
                    break
            if not loop_until:
                break
        self.report(dict(meta, at=utc_iso(), name=title,
                         result="ok" if played_any else "failed", message=error))
        self.title = ""

    def _kill(self):
        with self.lock:
            proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGCONT)
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()

    def stop(self):
        self.stop_evt.set()
        self._kill()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)

    def pause(self, paging_volume):
        self.paused = True
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.send_signal(signal.SIGSTOP)
        set_volume(paging_volume)

    def resume(self, default_volume):
        self.paused = False
        set_volume(self.volume if self.busy() and self.volume is not None else default_volume)
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.send_signal(signal.SIGCONT)


# ----------------------------------------------------------------------
# the agent
# ----------------------------------------------------------------------
class Agent:
    def __init__(self, ini):
        cp = configparser.ConfigParser(interpolation=None)
        cp.read(os.path.expanduser(ini))
        self.url = cp.get("odoo", "url", fallback="").rstrip("/")
        self.key = cp.get("odoo", "key", fallback="")
        self.cache = os.path.expanduser(cp.get("player", "cache_dir", fallback="~/.cache/pbx-pa"))
        self.ctrl = cp.get("player", "baresip_ctrl", fallback="127.0.0.1:4444")
        self.piper = cp.get("player", "piper", fallback="/opt/piper/piper")
        self.voices = cp.get("player", "piper_voices", fallback="/opt/piper/voices")
        os.makedirs(os.path.join(self.cache, "audio"), exist_ok=True)
        self.cfg_path = os.path.join(self.cache, "config.json")
        self.cfg = self._load_json(self.cfg_path) or {}
        self.version = self.cfg.get("config_version")
        self.reports = []
        self.durations = {}
        self.sent_durations = set()
        self.fired = set()
        self.status = "starting"
        self.rlock = threading.Lock()
        self.player = Player(self._report)
        self.paging = False
        self.music = None  # (schedule, loop_until) of the music slot running now

    # --- helpers ------------------------------------------------------
    @staticmethod
    def _load_json(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _report(self, item):
        with self.rlock:
            self.reports.append(item)
        _log.info("played: %s (%s) %s", item.get("name"), item.get("result"), item.get("message") or "")

    def _req(self, path, body=None, timeout=20):
        req = urllib.request.Request(self.url + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Authorization", f"Bearer {self.key}")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        return urllib.request.urlopen(req, timeout=timeout)

    def tz(self):
        try:
            return ZoneInfo(self.cfg.get("timezone") or "UTC")
        except Exception:  # noqa: BLE001 - unknown zone name
            return ZoneInfo("UTC")

    def device(self):
        return self.cfg.get("device") or {}

    # --- audio --------------------------------------------------------
    def _audio_file(self, audio):
        ext = os.path.splitext(audio.get("filename") or "")[1].lower() or ".audio"
        return os.path.join(self.cache, "audio", f"{audio.get('checksum')}{ext}")

    def resolve(self, audio, shuffle=False):
        src = audio.get("source")
        if src == "local":
            return expand_local(audio.get("local_path") or "", shuffle=shuffle)
        if src == "file":
            path = self._audio_file(audio)
            return [path] if os.path.isfile(path) else []
        if src == "tts":
            path = os.path.join(self.cache, "audio", f"{audio.get('checksum')}.wav")
            return [path] if os.path.isfile(path) or self._tts(audio, path) else []
        return []

    def _tts(self, audio, path):
        if not os.path.isfile(self.piper):
            return False
        voice = audio.get("tts_voice") or {"hi": "hi_IN"}.get(audio.get("tts_lang"), "en_")
        models = sorted(f for f in os.listdir(self.voices) if f.endswith(".onnx")) \
            if os.path.isdir(self.voices) else []
        model = next((m for m in models if m.startswith(voice)), models[0] if models else None)
        if not model:
            return False
        try:
            subprocess.run([self.piper, "--model", os.path.join(self.voices, model),
                            "--output_file", path], input=(audio.get("tts_text") or "").encode(),
                           check=True, timeout=120, capture_output=True)
            return os.path.isfile(path)
        except (OSError, subprocess.SubprocessError) as e:
            _log.warning("tts %s: %s", audio.get("id"), e)
            return False

    def sync_audio(self, audios):
        for audio in audios:
            if audio.get("source") == "file" and audio.get("url"):
                path = self._audio_file(audio)
                if os.path.isfile(path):
                    continue
                try:
                    with self._req(audio["url"], timeout=300) as resp:
                        raw = resp.read()
                    if audio.get("checksum") and hashlib.sha256(raw).hexdigest() != audio["checksum"]:
                        _log.warning("audio %s: checksum differs, not kept", audio["id"])
                        continue
                    tmp = path + ".part"
                    with open(tmp, "wb") as fh:
                        fh.write(raw)
                    os.replace(tmp, path)
                    _log.info("downloaded %s", audio.get("name"))
                except (urllib.error.URLError, OSError) as e:
                    _log.warning("download %s: %s", audio.get("id"), e)
            elif audio.get("source") == "tts":
                self.resolve(audio)
            if audio["id"] not in self.durations:
                files = self.resolve(audio)
                if len(files) == 1:
                    self.durations[audio["id"]] = media_seconds(files[0])

    # --- Odoo ---------------------------------------------------------
    def fetch_config(self):
        with self._req("/pbx_pa/api/v1/config") as resp:
            cfg = json.loads(resp.read())
        self.cfg = cfg
        self.version = cfg.get("config_version")
        tmp = self.cfg_path + ".part"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        os.replace(tmp, self.cfg_path)
        _log.info("config %s: %d schedules, %d audios", self.version,
                  len(cfg.get("schedules") or []), len(cfg.get("audios") or []))
        self.sync_audio(cfg.get("audios") or [])

    def heartbeat(self):
        with self.rlock:
            played, self.reports = self.reports, []
        durations = [{"audio_id": k, "seconds": v} for k, v in self.durations.items()
                     if v and k not in self.sent_durations]
        body = {"version": VERSION, "status": self.status,
                "playing": ("paging" if self.paging else self.player.title) or "",
                "played": played, "durations": durations}
        try:
            with self._req("/pbx_pa/api/v1/heartbeat", body) as resp:
                answer = json.loads(resp.read())
        except (urllib.error.URLError, OSError, ValueError) as e:
            with self.rlock:
                self.reports = played + self.reports  # send again next time
            self.status = f"Odoo unreachable: {e}"[:200]
            return
        self.sent_durations |= {d["audio_id"] for d in durations}
        self.status = "ok"
        if answer.get("config_version") and answer["config_version"] != self.version:
            try:
                self.fetch_config()
            except (urllib.error.URLError, OSError, ValueError) as e:
                _log.warning("config: %s", e)
        for cmd in answer.get("commands") or []:
            self.run_command(cmd)

    # --- playing ------------------------------------------------------
    def run_command(self, cmd):
        meta = {"command_id": cmd.get("id"), "trigger": "manual",
                "schedule_id": cmd.get("schedule_id") or False}
        if cmd.get("kind") == "stop":
            self.music = None
            self.player.stop()
            self._report(dict(meta, at=utc_iso(), name="Stop", result="ok"))
            return
        audios = cmd.get("audios") or []
        self.sync_audio(audios)
        playlist = build_playlist(cmd.get("items") or [], audios, self.resolve,
                                  chime=cmd.get("chime"), repeat=cmd.get("repeat") or 1)
        names = ", ".join(a.get("name", "?") for a in audios if a["id"] in (cmd.get("items") or []))
        self.player.start(f"Play now: {names}"[:200], playlist,
                          cmd.get("volume") or self.device().get("volume") or 70, meta=meta)

    def run_schedule(self, sch):
        audios = self.cfg.get("audios") or []
        music = sch.get("kind") == "music"
        playlist = build_playlist(sch.get("items") or [], audios, self.resolve,
                                  chime=sch.get("chime"),
                                  repeat=1 if music else sch.get("repeat") or 1,
                                  shuffle=bool(sch.get("shuffle")))
        minutes = int(sch.get("duration_minutes") or 0) if music else 0
        loop_until = time.time() + minutes * 60 if minutes else None
        if music:
            self.music = (sch, loop_until) if loop_until else None
        self.player.start(sch.get("name") or "Schedule", playlist,
                          sch.get("volume") or self.device().get("volume") or 70,
                          loop_until=loop_until,
                          meta={"schedule_id": sch.get("id"), "trigger": "schedule"})

    def resume_music(self, now_ts=None):
        """After an announcement / Play now: start the interrupted music slot
        again for the time it has left (not when less than a minute is left)."""
        now_ts = now_ts if now_ts is not None else time.time()
        if not self.music or self.player.busy() or self.paging:
            return False
        sch, until = self.music
        if until - now_ts < 60:
            self.music = None
            return False
        audios = self.cfg.get("audios") or []
        playlist = build_playlist(sch.get("items") or [], audios, self.resolve,
                                  shuffle=bool(sch.get("shuffle")))
        _log.info("music %s resumes for %d min", sch.get("name"), (until - now_ts) // 60)
        self.player.start(sch.get("name") or "Music", playlist,
                          sch.get("volume") or self.device().get("volume") or 70,
                          loop_until=until, meta={"schedule_id": sch.get("id"), "trigger": "schedule"})
        return True

    def catch_up(self, now=None):
        """At start-up: a music slot that is on now (started earlier today,
        not over yet) starts for the minutes left - e.g. after a reboot."""
        now = now or datetime.now(self.tz())
        best = None
        for sch in self.cfg.get("schedules") or []:
            if sch.get("kind") != "music" or not int(sch.get("duration_minutes") or 0):
                continue
            if now.weekday() not in (sch.get("days") or []):
                continue
            try:
                h, m = (int(x) for x in str(sch.get("time")).split(":"))
            except ValueError:
                continue
            start = now.replace(hour=h, minute=m, second=0, microsecond=0)
            end = start + timedelta(minutes=int(sch["duration_minutes"]))
            if start <= now < end - timedelta(minutes=1) and (best is None or start > best[1]):
                best = (sch, start, end)
        if not best:
            return False
        sch, _start, end = best
        self.fired.add(f"{sch.get('id')}@{now.date().isoformat()}")
        self.music = (sch, time.time() + (end - now).total_seconds())
        return self.resume_music()

    def tick(self):
        self.resume_music()
        now = datetime.now(self.tz())
        for sch in due_schedules(self.cfg.get("schedules") or [], now, self.fired):
            self.fired.add(f"{sch.get('id')}@{now.date().isoformat()}")
            _log.info("schedule %s at %s", sch.get("name"), sch.get("time"))
            self.run_schedule(sch)
        today = now.date().isoformat()
        self.fired = {k for k in self.fired if k.endswith(today)}

    # --- live paging (baresip ctrl_tcp events) ------------------------
    def paging_loop(self):
        host, _sep, port = self.ctrl.rpartition(":")
        while True:
            try:
                with socket.create_connection((host or "127.0.0.1", int(port)), timeout=10) as s:
                    s.settimeout(None)
                    buf = b""
                    while True:
                        data = s.recv(4096)
                        if not data:
                            break
                        msgs, buf = netstrings(buf + data)
                        for raw in msgs:
                            self._on_baresip(raw)
            except (OSError, ValueError):
                pass
            time.sleep(5)

    def _on_baresip(self, raw):
        try:
            ev = json.loads(raw)
        except ValueError:
            return
        kind = ev.get("type")
        if kind == "CALL_ESTABLISHED" and not self.paging:
            self.paging = True
            self.player.pause(self.device().get("paging_volume") or 80)
            self._report({"at": utc_iso(), "name": "Live paging from %s" % (ev.get("peeruri") or "?"),
                          "trigger": "paging", "result": "ok"})
        elif kind == "CALL_CLOSED" and self.paging:
            self.paging = False
            self.player.resume(self.device().get("volume") or 70)

    def run(self):
        threading.Thread(target=self.paging_loop, daemon=True).start()
        if not self.cfg:
            try:
                self.fetch_config()
            except (urllib.error.URLError, OSError, ValueError) as e:
                _log.warning("first config: %s", e)
        set_volume(self.device().get("volume") or 70)
        self.catch_up()
        next_hb = 0.0
        while True:
            if time.time() >= next_hb:
                next_hb = time.time() + HEARTBEAT_S
                self.heartbeat()
            self.tick()
            time.sleep(5)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Agent(os.environ.get("PBX_PA_INI", "~/.config/pbx-pa/agent.ini")).run()


if __name__ == "__main__":
    main()
