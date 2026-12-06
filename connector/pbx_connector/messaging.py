# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""SIP MESSAGE bridge, PBX side.

1) AGI pbx-message.agi (runs in [messages] for every MESSAGE sent by
   an internal endpoint). It never talks to Odoo, so chat keeps working
   when Odoo is down:
     - sender must be a known desk (directory cache, else desk pattern)
     - to a desk: MessageSend now if the endpoint has a contact, else it is
       recorded as undelivered (Odoo queues and retries)
     - to a group 7xx: members only; fan-out "[Group] Name: text" to the
       online members except the sender; non-members get an auto-reply
     - anything else: auto-reply "not reachable by text"
   Every handled message is written to the message spool (asterisk-owned
   dir) for the connector service to post to Odoo.
   If the AGI dies, the dialplan falls back to a plain 1:1 MessageSend.

2) Service side (Messenger): posts the spool to Odoo /sip_message, pulls
   /sip_outbox, delivers through AMI to endpoints that are online, acks.
"""

import base64
import json
import logging
import os
import re
import time
import uuid

from .agi import ascii_name
from .ami import AMI, AMIError
from .odoo import OdooError

_logger = logging.getLogger("pbx.messaging")
MAX_TEXT = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FROM_EXT = re.compile(r"sips?:([^@;>]+)@", re.IGNORECASE)


def clean(text):
    return _CONTROL.sub("", text or "").strip()[:MAX_TEXT]


def b64(value):
    try:
        return base64.b64decode(value or "").decode("utf-8", "replace")
    except (ValueError, TypeError):
        return ""


def load_directory(cfg):
    try:
        with open(cfg.directory_cache) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_directory_cache(cfg, data):
    os.makedirs(os.path.dirname(cfg.directory_cache), exist_ok=True)
    tmp = cfg.directory_cache + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.chmod(tmp, 0o644)  # the AGI (asterisk user) reads it
    os.replace(tmp, cfg.directory_cache)


def spool_event(cfg, event):
    os.makedirs(cfg.msg_spool_dir, exist_ok=True)
    name = f"{time.time_ns():020d}-{event['uid']}.json"
    tmp = os.path.join(cfg.msg_spool_dir, "." + name)
    with open(tmp, "w") as fh:
        json.dump(event, fh)
    os.replace(tmp, os.path.join(cfg.msg_spool_dir, name))


def _quote(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sip_from(name, ext, cfg):
    # ASCII display name: non-ASCII gets mangled in the SIP From header
    name = ascii_name(name)
    return f'"{name}" <sip:{ext}@{cfg.sip_domain}>' if name else f"<sip:{ext}@{cfg.sip_domain}>"


class _AgiSender:
    """Sends via dialplan apps on the message channel (AGI EXEC)."""

    def __init__(self, agi, cfg):
        self.agi, self.cfg = agi, cfg

    def online(self, ext):
        res = self.agi.command(f"GET FULL VARIABLE ${{PJSIP_DIAL_CONTACTS({ext})}}")
        m = re.search(r"result=1 \((.*)\)\s*$", res)
        return bool(m and m.group(1).strip())

    def send(self, ext, from_uri, text=None):
        if text is not None:
            # AGI EXEC does not expand ${...}; SET VARIABLE sets the literal
            # text (newlines become " / ", see AGI.set_var).
            self.agi.set_var("MESSAGE(body)", text)
        self.agi.command(f"EXEC MessageSend {_quote(f'pjsip:{ext},{from_uri}')}")
        res = self.agi.command("GET VARIABLE MESSAGE_SEND_STATUS")
        return "SUCCESS" in res


def _shared(desks, ext):
    return bool((desks.get(ext) or {}).get("shared"))


def handle_agi(agi, cfg, sender=None):
    to = (agi.arg(1) or "").strip()
    from_raw = b64(agi.arg(2))
    text = clean(b64(agi.arg(3)))
    m = _FROM_EXT.search(from_raw)
    from_ext = m.group(1) if m else ""
    sender = sender or _AgiSender(agi, cfg)
    directory = load_directory(cfg)
    desk_rx = cfg.rx("desk_ext_regex")
    if directory is None:
        # never synced: behave like the old store-less context
        agi.set_var("DP_MSG_ACTION", "")
        return "fallback"
    desks = directory.get("desks", {})
    groups = {g["number"]: g for g in directory.get("groups", [])}
    event = {
        "uid": uuid.uuid4().hex, "from": from_ext, "to": to, "text": text,
        "kind": "group" if to in groups else "direct",
        "delivered": [], "undelivered": [], "rejected": False, "reason": "",
    }

    def reply(msg):
        # auto-reply from the number that was dialled
        sender.send(from_ext, _sip_from("PBX", to, cfg), msg)

    if not from_ext or (from_ext not in desks and not desk_rx.match(from_ext)):
        agi.set_var("DP_MSG_ACTION", "dropped")
        return "dropped"
    if not text:
        agi.set_var("DP_MSG_ACTION", "dropped")
        return "dropped"
    if to in groups:
        group = groups[to]
        members = [e for e in group.get("members", [])]
        if from_ext not in members:
            reply(f"You are not a member of chat group {to} ({group['name']}).")
            event.update(rejected=True, reason="not a member")
        else:
            sender_name = next(
                (p["name"] for p in directory.get("people", []) if p["ext"] == from_ext),
                f"Desk {from_ext}",
            )
            body = f"[{group['name']}] {sender_name}: {text}"
            from_uri = _sip_from(group["name"], to, cfg)
            for ext in members:
                if ext == from_ext:
                    continue
                if sender.online(ext) and sender.send(ext, from_uri, body):
                    event["delivered"].append(ext)
                else:
                    event["undelivered"].append(ext)
    elif _shared(desks, to) or _shared(desks, from_ext):
        # Shared desk (several users on one extension): store-less 1:1, like
        # the original context. Nothing goes to Odoo, nothing is queued; if
        # the desk has no registered device the sender is told.
        if sender.online(to) and sender.send(to, from_raw):
            agi.set_var("DP_MSG_ACTION", "handled")
            return "shared_desk_delivered"
        reply(f"{to} is not online. Message not delivered.")
        agi.set_var("DP_MSG_ACTION", "handled")
        return "shared_desk_offline"
    elif to in desks or desk_rx.match(to):
        if sender.online(to) and sender.send(to, from_raw):
            event["delivered"].append(to)
        else:
            event["undelivered"].append(to)
    else:
        reply(f"{to} cannot receive text messages.")
        event.update(rejected=True, reason="unknown number")
    spool_event(cfg, event)
    agi.set_var("DP_MSG_ACTION", "rejected" if event["rejected"] else "handled")
    return event


class Messenger:
    """Service side: spool -> Odoo, Odoo outbox -> AMI."""

    def __init__(self, cfg, client, ami_factory=None, now=time.time):
        self.cfg, self.client, self.now = cfg, client, now
        self.ami_factory = ami_factory or (
            lambda: AMI(cfg.ami_host, cfg.ami_port, cfg.ami_user, cfg.ami_secret)
        )
        self.dead = os.path.join(cfg.state_dir, "dead-messages")
        self.next_post = 0.0
        self.failures = 0

    def post_spool(self):
        if self.now() < self.next_post or not os.path.isdir(self.cfg.msg_spool_dir):
            return 0
        sent = 0
        for name in sorted(os.listdir(self.cfg.msg_spool_dir)):
            if not name.endswith(".json") or name.startswith("."):
                continue
            path = os.path.join(self.cfg.msg_spool_dir, name)
            with open(path) as fh:
                event = json.load(fh)
            try:
                self.client.post_json("/pbx_telephony/sip_message", event, self.cfg.event_timeout)
            except OdooError as e:
                if e.status == 400:
                    os.makedirs(self.dead, exist_ok=True)
                    os.replace(path, os.path.join(self.dead, name))
                    continue
                self.failures += 1
                self.next_post = self.now() + min(300, 2 ** min(self.failures, 8))
                _logger.warning("Odoo not accepting messages (%s)", e)
                break
            os.unlink(path)
            sent += 1
            self.failures = 0
        return sent

    def deliver_outbox(self):
        try:
            data = self.client.get("/pbx_telephony/sip_outbox", {"limit": 100},
                                   self.cfg.event_timeout)
        except OdooError as e:
            _logger.warning("outbox unavailable: %s", e)
            return 0, 0
        rows = data.get("messages") or []
        if not rows:
            return 0, 0
        results, sent, offline = [], 0, 0
        try:
            with self.ami_factory() as ami:
                online = ami.online_endpoints()
                for row in rows:
                    if row["to"] not in online:
                        results.append({"id": row["id"], "result": "offline",
                                        "error": "no registered contact"})
                        offline += 1
                        continue
                    try:
                        ami.message_send(
                            row["to"], _sip_from(row.get("from_name"), row.get("from") or "0", self.cfg),
                            row["text"],
                        )
                        results.append({"id": row["id"], "result": "sent"})
                        sent += 1
                    except AMIError as e:
                        results.append({"id": row["id"], "result": "error", "error": str(e)})
        except AMIError as e:
            _logger.warning("AMI unavailable: %s", e)
        if results:
            try:
                self.client.post_json("/pbx_telephony/sip_outbox/ack", {"results": results},
                                      self.cfg.event_timeout)
            except OdooError as e:
                _logger.warning("ack failed (%s); messages may be sent twice", e)
        return sent, offline
