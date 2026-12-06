import io
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pbx_connector.config import Config


def make_cfg(**kw):
    cfg = Config()
    cfg.base_url = kw.pop("base_url", "http://127.0.0.1:9")
    cfg.token = "tok"
    cfg.timezone = kw.pop("timezone", "Asia/Kolkata")  # a non-UTC zone to test the conversion
    cfg.default_queue = "400"
    cfg.state_dir = kw.pop("state_dir", tempfile.mkdtemp(prefix="pbx-state-"))
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class FakeOdoo:
    """Real HTTP server standing in for Odoo's token endpoints."""

    def __init__(self):
        self.requests = []
        self.responses = []  # list of (status, dict, delay)
        self.default = (200, {"ok": True}, 0)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self):
                import time

                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {"path": self.path, "method": self.command,
                     "token": self.headers.get("X-PBX-Token"),
                     "json": json.loads(body) if body else None}
                )
                status, data, delay = outer.responses.pop(0) if outer.responses else outer.default
                if delay:
                    time.sleep(delay)
                raw = json.dumps(data).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = _reply
            do_POST = _reply

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeAGIChannel:
    """stdin/stdout pair that answers every AGI command with 200 result=1."""

    def __init__(self, env):
        head = "".join(f"{k}: {v}\n" for k, v in env.items()) + "\n"
        self.stdin = io.StringIO(head + "200 result=1\n" * 50)
        self.stdout = io.StringIO()

    def variables(self):
        out = {}
        for line in self.stdout.getvalue().splitlines():
            if line.startswith("SET VARIABLE "):
                _, _, rest = line.partition("SET VARIABLE ")
                name, _, value = rest.partition(" ")
                out[name] = value.strip('"')
        return out


def write_file(path, data=b""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
