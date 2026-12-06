# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Click-to-call: Odoo asks, the PBX rings the agent, then the customer.

POST /c2c (recording server port, LAN only, allowed IPs, header
X-PBX-Connector-Token = [recordings] admin_token)
  {"id": <voip.call id>, "user_id", "name", "desk_ext": "139",
   "number": "09990012345",
   "device": "Local/339@from-internal/n",            # one agent leg (old form)
   "targets": [{"dial": "...", "label": "...",       # ordered agent legs
                "kind": "device|mobile", "timeout": 20}],
   "announce": "web lead lead for ...",             # agent hears it
   "did": "+15550100027"}                           # buyer-leg caller ID
-> 200 {"accepted": true} at once; a thread then, for each target in order:
  1. AMI Originate Channel=<dial> -> [c2c] <number> (Async). An
     unregistered device fails at once, so the next target rings at once.
  2. [c2c] plays the announcement (mobile legs: "press 1" first) and
     sends UserEvent PbxC2C Status: CONNECTING (or NOCONFIRM -> next target)
  3. POST Odoo /c2c_status stage=desk answered + target, then the customer
     result from the UserEvent after the Dial (answer | noanswer | busy ...)
  If no target answers: stage=desk with the last result (no_answer | busy |
  failed) and "tried".
"""

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request

from .ami import AMI, AMIError
from .extmap import format_cid
from .odoo import OdooClient, OdooError

_logger = logging.getLogger("pbx.c2c")
SAFE_DIAL = re.compile(r"^[A-Za-z0-9/@_.\-]+$")
REASONS = {"4": "answered", "5": "busy", "3": "no_answer", "1": "no_answer",
           "8": "failed", "0": "failed"}
MAX_TARGETS = 4
PROMPT_TEXT = "Press 1 to take this call."


def clean_text(text, limit=200):
    """Plain English for TTS: letters, digits and simple punctuation only."""
    text = re.sub(r"[^A-Za-z0-9 .,'?&-]", " ", str(text or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _target(raw):
    if not isinstance(raw, dict):
        return None
    dial = str(raw.get("dial") or "")
    if not SAFE_DIAL.match(dial) or len(dial) > 80:
        return None
    kind = raw.get("kind") if raw.get("kind") in ("device", "mobile") else "device"
    try:
        timeout = int(raw.get("timeout") or (30 if kind == "mobile" else 20))
    except (TypeError, ValueError):
        return None
    return {"dial": dial, "kind": kind, "timeout": max(5, min(timeout, 60)),
            "label": clean_text(raw.get("label"), 40) or dial}


def validate(payload, cid_format="e164_noplus", country_code=""):
    try:
        call_id = int(payload.get("id"))
    except (TypeError, ValueError):
        return None, "bad id"
    number = str(payload.get("number") or "")
    desk = str(payload.get("desk_ext") or "")
    raw_targets = payload.get("targets")
    if raw_targets:
        if not isinstance(raw_targets, list) or len(raw_targets) > MAX_TARGETS:
            return None, "bad targets"
        targets = [_target(t) for t in raw_targets]
        if not all(targets):
            return None, "bad target"
    else:
        device = str(payload.get("device") or "")
        if not SAFE_DIAL.match(device) or len(device) > 80:
            return None, "bad device"
        targets = [{"dial": device, "kind": "device", "timeout": 0, "label": ""}]
    if not number.isdigit() or not 2 <= len(number) <= 15:  # 2-6 digits = internal ext
        return None, "bad number"
    if not desk.isdigit():
        return None, "bad desk extension"
    did = str(payload.get("did") or "").strip()
    if did:
        if not re.fullmatch(r"\+?\d{10,15}", did):
            return None, "bad did"
        did = format_cid(did, cid_format, country_code)
    return {"id": call_id, "device": targets[0]["dial"], "targets": targets,
            "number": number, "desk": desk, "did": did,
            "announce": clean_text(payload.get("announce")),
            "name": re.sub(r"[^A-Za-z0-9 .-]", "", str(payload.get("name") or ""))[:30]}, ""


class Tts:
    """flite (offline) -> 8 kHz WAV under the
    Asterisk sounds dir, cached by engine + voice + text."""

    def __init__(self, cfg):
        self.cfg = cfg

    def _voice(self):
        return self.cfg.c2c_tts_voice

    def sound(self, text):
        """Asterisk sound name (no extension) for ``text``, or "" if it cannot be made."""
        text = clean_text(text)
        if not text:
            return ""
        cfg = self.cfg
        key = hashlib.sha1(f"{self._voice()}|{text}".encode()).hexdigest()[:16]
        path = os.path.join(cfg.c2c_tts_dir, key + ".wav")
        name = f"{os.path.basename(cfg.c2c_tts_dir.rstrip('/'))}/{key}"
        if os.path.exists(path):
            return name
        try:
            os.makedirs(cfg.c2c_tts_dir, exist_ok=True)
            with tempfile.TemporaryDirectory() as tmp:
                raw = os.path.join(tmp, "raw.wav")
                subprocess.run([cfg.c2c_flite, "-voice", cfg.c2c_tts_voice, "-t", text, "-o", raw],
                               check=True, timeout=20, capture_output=True)
                out = os.path.join(tmp, "out.wav")
                subprocess.run([cfg.c2c_sox, raw, "-r", "8000", "-c", "1", "-b", "16", out],
                               check=True, timeout=20, capture_output=True)
                shutil.move(out, path)
            try:
                shutil.chown(path, "asterisk", "asterisk")
            except (LookupError, OSError):
                pass
            return name
        except (OSError, subprocess.SubprocessError) as e:
            _logger.warning("c2c TTS failed (%s: %s): calling without the announcement",
                            type(e).__name__, getattr(e, "strerror", "") or "")
            return ""


class ClickToCall:
    def __init__(self, cfg, client=None, ami_factory=None, tts=None):
        self.cfg = cfg
        self.client = client or OdooClient(cfg)
        self.ami_factory = ami_factory or (
            lambda: AMI(cfg.ami_host, cfg.ami_port, cfg.ami_user, cfg.ami_secret, timeout=10)
        )
        self.tts = tts or Tts(cfg)

    def start(self, job):
        t = threading.Thread(target=self.run, args=(job,), daemon=True)
        t.start()
        return t

    def _status(self, job, stage, status, **extra):
        try:
            self.client.post_json("/pbx_telephony/c2c_status",
                                  {"id": job["id"], "stage": stage, "status": status, **extra},
                                  self.cfg.event_timeout)
        except OdooError as e:
            _logger.warning("c2c %s: status not delivered (%s)", job["id"], e)

    def _event(self, ami, job, timeout):
        return ami.wait_for(
            lambda m: m.get("Event") == "UserEvent"
            and m.get("UserEvent") == "PbxC2C"
            and str(m.get("ID")) == str(job["id"]),
            timeout,
        )

    def run(self, job):
        cfg = self.cfg
        targets = job.get("targets") or [{"dial": job["device"], "kind": "device",
                                          "timeout": 0, "label": ""}]
        announce = self.tts.sound(job.get("announce")) if job.get("announce") else ""
        prompt = ""
        if cfg.c2c_mobile_confirm and any(t["kind"] == "mobile" for t in targets):
            prompt = self.tts.sound(PROMPT_TEXT)
        reason, tried = "failed", 0
        try:
            with self.ami_factory() as ami:
                for target in targets:
                    tried += 1
                    timeout = target["timeout"] or cfg.c2c_desk_timeout
                    mobile = target["kind"] == "mobile"
                    confirm = "1" if mobile and cfg.c2c_mobile_confirm and prompt else ""
                    variables = {"DP_C2C_ID": job["id"], "DP_C2C_EXT": job["desk"],
                                 "DP_C2C_ANN": announce, "DP_C2C_CONFIRM": confirm,
                                 "DP_C2C_PROMPT": prompt,
                                 # [c2c] gives it to the buyer leg only
                                 "DP_C2C_DID": job.get("did") or ""}
                    if mobile:
                        # the leg to the agent's mobile goes out as the agent's desk
                        # (outside-call allow list, the agent's caller ID)
                        variables["__AMPUSER"] = job["desk"]
                        callerid = f'"{job["desk"]}" <{job["desk"]}>'
                    else:
                        callerid = f'"Call {job["number"]}" <{job["number"]}>'
                    action_id = ami.originate_async(
                        channel=target["dial"], context=cfg.c2c_context, exten=job["number"],
                        callerid=callerid, timeout_ms=timeout * 1000, variables=variables,
                    )
                    resp = ami.wait_for(
                        lambda m: m.get("Event") == "OriginateResponse"
                        and m.get("ActionID") == action_id,
                        timeout + 15,
                    )
                    reason = REASONS.get((resp or {}).get("Reason", ""), "failed") if resp else "no_answer"
                    if resp and resp.get("Response") == "Success":
                        reason = "answered"
                    if reason != "answered":
                        _logger.info("c2c %s: %s %s", job["id"], target["label"] or target["dial"], reason)
                        continue
                    # announcement + "press 1" take up to ~40 s before CONNECTING
                    ev = self._event(ami, job, 60)
                    status = (ev or {}).get("Status", "unknown").lower()
                    if status == "noconfirm":
                        reason = "no_answer"
                        _logger.info("c2c %s: %s answered, 1 not pressed", job["id"], target["label"])
                        continue
                    self._status(job, "desk", "answered", target=target["label"])
                    if status == "connecting":
                        # the result comes when the Dial ends: after the ring, or
                        # after the whole talk if the buyer answered (05-11 bug)
                        ev = self._event(ami, job, cfg.c2c_customer_timeout + cfg.c2c_max_call)
                        status = (ev or {}).get("Status", "unknown").lower()
                    self._status(job, "customer", status)
                    return status
        except AMIError as e:
            _logger.warning("c2c %s failed: %s", job["id"], e)
            reason = "failed"
        self._status(job, "desk", reason, tried=tried)
        return reason
