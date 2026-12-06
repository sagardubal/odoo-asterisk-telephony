# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Durable outbox for call events: one JSON file per call.

A file is deleted only after Odoo acknowledged it (HTTP 200, ok or
duplicate). Odoo down / 5xx / 403 -> keep and retry with exponential
backoff (max 5 min). HTTP 400 (payload rejected) -> moved to dead/ for a
human to look at, so one bad call cannot block the queue.
"""

import json
import logging
import os
import re
import time

from .odoo import OdooError

_logger = logging.getLogger("pbx.spool")


class Spool:
    def __init__(self, cfg, client, now=time.time):
        self.cfg = cfg
        self.client = client
        self.now = now
        self.dir = os.path.join(cfg.state_dir, "outbox")
        self.dead = os.path.join(cfg.state_dir, "dead")
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(self.dead, exist_ok=True)
        self.failures = 0
        self.next_try = 0.0

    def put(self, payload):
        safe = re.sub(r"[^\w.-]", "_", str(payload.get("uniqueid") or "call"))
        name = f"{int(self.now() * 1000):015d}-{safe}.json"
        tmp = os.path.join(self.dir, "." + name)
        with open(tmp, "w") as fh:
            json.dump(payload, fh)
        os.replace(tmp, os.path.join(self.dir, name))
        return name

    def pending(self):
        return sorted(f for f in os.listdir(self.dir) if f.endswith(".json") and not f.startswith("."))

    def flush(self):
        """Send what we can. Returns (sent, dead, left)."""
        sent = dead = 0
        if self.now() < self.next_try:
            return sent, dead, len(self.pending())
        for name in self.pending():
            path = os.path.join(self.dir, name)
            with open(path) as fh:
                payload = json.load(fh)
            try:
                self.client.call_event(payload)
            except OdooError as e:
                if e.status == 400:
                    os.replace(path, os.path.join(self.dead, name))
                    dead += 1
                    _logger.warning("call %s rejected by Odoo, moved to dead/", payload.get("uniqueid"))
                    continue
                self.failures += 1
                delay = min(300, 2 ** min(self.failures, 9))
                self.next_try = self.now() + delay
                _logger.warning("Odoo not accepting events (%s); retry in %ss", e, delay)
                break
            os.unlink(path)
            sent += 1
            self.failures = 0
        return sent, dead, len(self.pending())
