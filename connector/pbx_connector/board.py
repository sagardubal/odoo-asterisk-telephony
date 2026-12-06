# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Staff boards: dial-code messages on a screen.

A dial code (dialcode.py) can name boards, e.g. the pantry and the
reception. The AGI (runs as asterisk) drops one JSON file per message in
the board spool; the connector service serves the screens on the LAN:

  GET  /board/<name>          full-screen page (a Raspberry Pi in kiosk mode)
  GET  /board/<name>/events   open + recently done messages (JSON, polled)
  POST /board/<name>/done     {"id": ...}  the "Done" button

Access: client IP in [board] allowed_ips (CIDRs) and, when [board] key is
set, ?k=<key> on every request. No external assets: the page works with
the internet down.

Files in spool_dir:
  <unix ms>-<id>.json   {id, at, code, text, ext, name, boards}
  <id>.done             {at}  written by the Done button
A card turns red after late_minutes; it leaves the board when done or
after auto_clear_minutes; files
older than retention_days are deleted.
"""

import hmac
import json
import logging
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .netacl import ip_allowed

_logger = logging.getLogger("pbx.board")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ID = re.compile(r"[^A-Za-z0-9_.-]")


def safe_id(ref):
    return _ID.sub("_", ref or "")[:80].strip("._") or str(int(time.time() * 1000))


def parse_boards(raw):
    return tuple(b for b in (x.strip().lower() for x in (raw or "").split(",")) if _NAME.match(b))


def post(cfg, code, text, ext, name, ref, boards, now=None):
    """Called by the AGI: put one message on its boards. -> bool (never raises)."""
    boards = [b for b in boards if b in cfg.boards]
    if not boards:
        return False
    now = now if now is not None else time.time()
    mid = safe_id(ref)
    data = {"id": mid, "at": now, "code": code, "text": text[:500], "ext": ext,
            "name": (name or "")[:60], "boards": boards}
    try:
        os.makedirs(cfg.board_spool_dir, exist_ok=True)
        final = os.path.join(cfg.board_spool_dir, f"{int(now * 1000)}-{mid}.json")
        if any(n.endswith(f"-{mid}.json") for n in os.listdir(cfg.board_spool_dir)):
            return True  # same call seen twice (AGI retried): already on the board
        tmp = os.path.join(cfg.board_spool_dir, f".{mid}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.chmod(tmp, 0o660)
        os.replace(tmp, final)
        return True
    except OSError as e:
        _logger.error("board write failed: %s", e)
        return False


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dir = cfg.board_spool_dir
        self._next_prune = 0.0

    def _messages(self):
        out = []
        try:
            names = os.listdir(self.dir)
        except OSError:
            return out
        done = {n[:-5] for n in names if n.endswith(".done")}
        for n in names:
            if not n.endswith(".json") or n.startswith("."):
                continue
            try:
                with open(os.path.join(self.dir, n), encoding="utf-8") as fh:
                    m = json.load(fh)
            except (OSError, ValueError):
                continue
            m["done"] = m.get("id") in done
            if m["done"]:
                try:
                    with open(os.path.join(self.dir, m["id"] + ".done"), encoding="utf-8") as fh:
                        m["done_at"] = json.load(fh).get("at")
                except (OSError, ValueError):
                    m["done_at"] = m.get("at")
            out.append(m)
        out.sort(key=lambda m: m.get("at") or 0)
        return out

    def events(self, board, now=None):
        now = now if now is not None else time.time()
        self.prune(now)
        clear = self.cfg.board_auto_clear_minutes * 60
        open_, recent = [], []
        for m in self._messages():
            if board not in (m.get("boards") or []):
                continue
            item = {k: m.get(k) for k in ("id", "at", "code", "text", "ext", "name")}
            if m["done"]:
                item["done_at"] = m.get("done_at")
                recent.append(item)
            elif now - (m.get("at") or 0) > clear:
                item["done_at"] = (m.get("at") or 0) + clear
                item["expired"] = True
                recent.append(item)
            else:
                open_.append(item)
        recent.sort(key=lambda m: m.get("done_at") or 0, reverse=True)
        return {"now": now, "board": board, "title": self.cfg.boards.get(board, board),
                "remind_minutes": self.cfg.board_remind_minutes,
                "late_minutes": self.cfg.board_late_minutes,
                "open": open_, "recent": recent[:6]}

    def mark_done(self, board, mid, now=None):
        mid = safe_id(mid)
        for m in self._messages():
            if m.get("id") == mid and board in (m.get("boards") or []):
                if not m["done"]:
                    path = os.path.join(self.dir, mid + ".done")
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump({"at": now if now is not None else time.time(), "board": board}, fh)
                    os.chmod(path, 0o660)
                return True
        return False

    def prune(self, now=None):
        now = now if now is not None else time.time()
        if now < self._next_prune:
            return
        self._next_prune = now + 3600
        cutoff = now - self.cfg.board_retention_days * 86400
        try:
            for n in os.listdir(self.dir):
                path = os.path.join(self.dir, n)
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
        except OSError as e:
            _logger.warning("board prune: %s", e)


def make_handler(cfg, store):
    class Handler(BaseHTTPRequestHandler):
        server_version = "pbx-board/1"

        def log_message(self, fmt, *args):
            _logger.debug("%s %s", self.client_address[0], self.path.split("?")[0])

        def _route(self):
            """-> (board, action, query) or None after answering an error."""
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if not ip_allowed(self.client_address[0], cfg.board_allowed_ips):
                _logger.warning("board refused from %s", self.client_address[0])
                self._send(403, "text/plain", b"forbidden")
                return None
            if cfg.board_key and not hmac.compare_digest(query.get("k", "").encode(), cfg.board_key.encode()):
                self._send(403, "text/plain", b"forbidden")
                return None
            parts = [p for p in url.path.split("/") if p]
            if len(parts) < 2 or parts[0] != "board" or parts[1] not in cfg.boards:
                self._send(404, "text/plain", b"no such board")
                return None
            return parts[1], (parts[2] if len(parts) > 2 else ""), query

        def _send(self, status, ctype, raw):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _json(self, status, data):
            self._send(status, "application/json", json.dumps(data, ensure_ascii=False).encode())

        def do_GET(self):
            r = self._route()
            if not r:
                return
            board, action, _q = r
            if action == "":
                page = PAGE.replace("__TITLE__", _html_escape(cfg.boards[board]))
                return self._send(200, "text/html; charset=utf-8", page.encode())
            if action == "events":
                return self._json(200, store.events(board))
            return self._send(404, "text/plain", b"not found")

        def do_POST(self):
            r = self._route()
            if not r:
                return
            board, action, _q = r
            if action != "done":
                return self._send(404, "text/plain", b"not found")
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._json(400, {"ok": False, "error": "bad json"})
            ok = store.mark_done(board, str(body.get("id") or ""))
            return self._json(200 if ok else 404, {"ok": ok})

    return Handler


def _html_escape(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def make_server(cfg):
    return ThreadingHTTPServer((cfg.board_bind, cfg.board_port), make_handler(cfg, Store(cfg)))


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__ board</title>
<style>
:root{--bg:#101418;--panel:#1b2128;--ink:#f4f1ec;--mute:#9aa4ae;--new:#f2a900;--ok:#2fb36d;--bad:#e5484d;--line:#2a323b}
*{box-sizing:border-box;margin:0}
html,body{height:100%;background:var(--bg);color:var(--ink);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow:hidden}
header{display:flex;align-items:baseline;justify-content:space-between;padding:2.2vh 3vw 1.4vh;border-bottom:1px solid var(--line)}
h1{font-size:5vh;font-weight:800;letter-spacing:.02em}
#clock{font-size:6vh;font-weight:700;font-variant-numeric:tabular-nums}
#date{font-size:2.4vh;color:var(--mute);text-align:right}
main{display:grid;grid-template-columns:1fr 26vw;gap:2vw;padding:2.4vh 3vw;height:calc(100% - 11vh)}
#open{display:flex;flex-direction:column;gap:1.8vh;overflow:hidden}
.card{background:var(--panel);border-left:1.2vh solid var(--new);border-radius:1.6vh;padding:2.2vh 2vw;display:grid;grid-template-columns:1fr auto;gap:1vh 2vw;align-items:center}
.card.late{border-left-color:var(--bad)}
.card.late .meta span{color:var(--bad);font-weight:700}
.card.fresh{animation:flash 1s ease-in-out 6}
@keyframes flash{50%{background:#3a2f12}}
.text{font-size:4.6vh;font-weight:700;line-height:1.15;grid-column:1}
.meta{font-size:2.6vh;color:var(--mute);grid-column:1}
.meta b{color:var(--ink);font-weight:600}
.done{grid-column:2;grid-row:1/3;font:inherit;font-size:3vh;font-weight:700;color:#06120b;background:var(--ok);border:0;border-radius:1.2vh;padding:2.2vh 2.4vw;cursor:pointer}
.done:active{transform:scale(.97)}
.empty{margin:auto;text-align:center;color:var(--mute)}
.empty .big{font-size:7vh;color:var(--ok);font-weight:800}
.empty p{font-size:3vh;margin-top:1vh}
aside h2{font-size:2.6vh;color:var(--mute);font-weight:600;margin-bottom:1.4vh;text-transform:uppercase;letter-spacing:.08em}
.past{padding:1.4vh 0;border-bottom:1px solid var(--line);font-size:2.4vh;color:var(--mute)}
.past b{display:block;color:var(--ink);font-weight:600;font-size:2.6vh}
#more{font-size:2.6vh;color:var(--new);text-align:center}
#offline{position:fixed;left:0;right:0;bottom:0;background:var(--bad);color:#fff;font-size:2.6vh;text-align:center;padding:1vh;display:none}
#count{background:var(--new);color:#1b1300;border-radius:99px;padding:.2vh 1.4vw;font-size:3.4vh;margin-left:1.2vw;vertical-align:middle;display:none}
</style></head>
<body>
<header><div><h1>__TITLE__<span id="count"></span></h1></div>
<div><div id="clock">--:--</div><div id="date"></div></div></header>
<main><section id="open"></section>
<aside><h2>Done</h2><div id="recent"></div></aside></main>
<div id="offline">Not connected to the phone system - retrying...</div>
<script>
(function(){
var key=new URLSearchParams(location.search).get("k");
var base=location.pathname.replace(/\/$/,"");
var q=key?"?k="+encodeURIComponent(key):"";
var seen=null, lastChime=0, remind=3, ctx=null;
function el(t,c,txt){var e=document.createElement(t);if(c)e.className=c;if(txt!=null)e.textContent=txt;return e}
function hhmm(ts){return new Date(ts*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"})}
function ago(now,ts){var m=Math.floor((now-ts)/60);return m<1?"just now":m===1?"1 min ago":m<60?m+" min ago":Math.floor(m/60)+" h ago"}
function chime(){
  try{ctx=ctx||new (window.AudioContext||window.webkitAudioContext)();
  [659,880,1047].forEach(function(f,i){var o=ctx.createOscillator(),g=ctx.createGain();o.type="sine";o.frequency.value=f;
  var t=ctx.currentTime+i*0.22;g.gain.setValueAtTime(0.0001,t);g.gain.exponentialRampToValueAtTime(0.5,t+0.02);g.gain.exponentialRampToValueAtTime(0.0001,t+0.5);
  o.connect(g);g.connect(ctx.destination);o.start(t);o.stop(t+0.55)});}catch(e){}
  lastChime=Date.now();
}
function tick(){var d=new Date();document.getElementById("clock").textContent=d.toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});
document.getElementById("date").textContent=d.toLocaleDateString([], {weekday:"long",day:"numeric",month:"long"})}
function done(id,btn){btn.disabled=true;btn.textContent="...";
  fetch(base+"/done"+q,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:id})}).then(load,load)}
function render(d){
  remind=d.remind_minutes||remind;
  var box=document.getElementById("open");box.textContent="";
  var ids=d.open.map(function(m){return m.id}), fresh=[];
  if(seen){ids.forEach(function(i){if(seen.indexOf(i)<0)fresh.push(i)})}
  seen=ids;
  var cnt=document.getElementById("count");cnt.style.display=d.open.length?"inline-block":"none";cnt.textContent=d.open.length;
  if(!d.open.length){var e=el("div","empty");e.appendChild(el("div","big","All clear"));e.appendChild(el("p","","New requests from the phones appear here"));box.appendChild(e)}
  var waiting=d.open, shown=waiting.slice(0,4);  // oldest first: first asked, first served
  shown.forEach(function(m){
    var late=d.now-m.at>(d.late_minutes||10)*60;
    var c=el("div","card"+(fresh.indexOf(m.id)>=0?" fresh":"")+(late?" late":""));
    c.appendChild(el("div","text",m.text));
    var meta=el("div","meta");var who=el("b",null,m.name||("ext "+m.ext));meta.appendChild(who);
    meta.appendChild(document.createTextNode("  ·  ext "+m.ext+"  ·  "+hhmm(m.at)+"  ·  "));meta.appendChild(el("span",null,ago(d.now,m.at)));c.appendChild(meta);
    var b=el("button","done","Done");b.onclick=function(){done(m.id,b)};c.appendChild(b);box.appendChild(c)});
  if(waiting.length>shown.length){var mo=el("div",null,"+ "+(waiting.length-shown.length)+" more waiting");mo.id="more";box.appendChild(mo)}
  var r=document.getElementById("recent");r.textContent="";
  d.recent.forEach(function(m){var p=el("div","past");p.appendChild(el("b",null,m.text));
    p.appendChild(document.createTextNode((m.name||("ext "+m.ext))+" · "+hhmm(m.at)+(m.expired?" · auto-cleared":" · done "+hhmm(m.done_at))));r.appendChild(p)});
  if(fresh.length)chime();
  else if(d.open.length&&Date.now()-lastChime>remind*60000)chime();
}
function load(){fetch(base+"/events"+q,{cache:"no-store"}).then(function(r){if(!r.ok)throw r;return r.json()})
  .then(function(d){document.getElementById("offline").style.display="none";render(d)})
  .catch(function(){document.getElementById("offline").style.display="block"})}
tick();setInterval(tick,5000);load();setInterval(load,3000);
document.body.addEventListener("click",function(){try{ctx=ctx||new (window.AudioContext||window.webkitAudioContext)();ctx.resume()}catch(e){}});
})();
</script></body></html>
"""
