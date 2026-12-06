# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""SIP MESSAGE <-> Discuss bridge: message log + outbox for SIP delivery.

Inbound (phone -> Odoo): the PBX connector posts every SIP MESSAGE it
handled, with what it already delivered on the SIP side and what it could
not (recipient offline). We post it into Discuss and queue the undelivered
ones here.

Outbound (Odoo -> phone): a Discuss message in a bridged conversation is
queued here per recipient extension; the connector polls the queue,
delivers through Asterisk (AMI MessageSend) when the endpoint has a
registered contact, and acks. Retries back off (max 2 min while offline)
until the message expires (default 72 h).

Loop prevention: messages created from SIP are posted with the context key
pbx_from_sip, so the Discuss hook never queues them again; SIP-side
recipients already served by the PBX are only queued if they were offline.
"""

import re
import uuid
from datetime import timedelta

from markupsafe import Markup, escape

from odoo import _, api, fields, models

MAX_TEXT = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(text):
    text = _CONTROL.sub("", str(text or "")).strip()
    return text[:MAX_TEXT]


class PbxTelephonySipMessage(models.Model):
    _name = "pbx.telephony.sip_message"
    _description = "SIP Text Message"
    _order = "id desc"

    direction = fields.Selection(
        [("in", "Phone -> Odoo"), ("out", "Odoo -> Phone")], required=True, index=True
    )
    msg_uid = fields.Char("Message UID", index=True, copy=False)
    from_ext = fields.Char("From Ext")
    from_name = fields.Char()
    to_ext = fields.Char("To Ext", index=True)
    group_id = fields.Many2one("pbx.telephony.chat_group", index="btree_not_null")
    channel_id = fields.Many2one("discuss.channel", ondelete="set null")
    mail_message_id = fields.Many2one("mail.message", ondelete="set null")
    text = fields.Text(required=True)
    state = fields.Selection(
        [
            ("received", "Received"),
            ("rejected", "Rejected"),
            ("queued", "Queued"),
            ("sent", "Sent"),
            ("expired", "Expired"),
            ("failed", "Failed"),
        ],
        required=True,
        index=True,
    )
    attempts = fields.Integer()
    next_try = fields.Datetime(index=True)
    expires_at = fields.Datetime()
    last_error = fields.Char()
    sent_at = fields.Datetime()

    # ------------------------------------------------------------------
    # conversation mapping
    # ------------------------------------------------------------------
    @api.model
    def _identity(self, ext):
        """('user', user) | ('desk', users) | (None, empty)."""
        users = self.env["res.users"]._pbx_users_for_desk(ext)
        if len(users) == 1:
            return "user", users
        if users:
            return "desk", users
        return None, users

    @api.model
    def _conversation(self, users_a, users_b):
        """The Discuss DM between two single-user desks."""
        Channel = self.env["discuss.channel"].sudo()
        channel = Channel.with_user(users_a).channel_get([users_b.partner_id.id], pin=True)
        channel = Channel.browse(channel.id if hasattr(channel, "id") else channel["id"])
        return channel, users_a.partner_id

    # ------------------------------------------------------------------
    # inbound from the PBX connector
    # ------------------------------------------------------------------
    @api.model
    def process_inbound(self, payload):
        """payload: uid, from, to, text, kind (direct|group), delivered[],
        undelivered[], rejected (bool), reason."""
        # (not named "uid": odoo's _() reads a local "uid" from the caller frame)
        msg_uid = str(payload.get("uid") or "")[:64] or False
        if msg_uid and self.sudo().search_count(
            [("msg_uid", "=", msg_uid), ("direction", "=", "in")]
        ):
            return {"ok": True, "duplicate": True}
        from_ext = str(payload.get("from") or "").strip()
        to_ext = str(payload.get("to") or "").strip()
        text = clean_text(payload.get("text"))
        if not from_ext.isdigit() or not to_ext.isdigit() or not text:
            return {"ok": False, "error": "bad_payload"}
        kind_a, users_a = self._identity(from_ext)
        if not kind_a:
            return {"ok": False, "error": "unknown_sender"}
        group = self.env["pbx.telephony.chat_group"].sudo().search([("number", "=", to_ext)], limit=1)
        # Shared desks (one extension, several users) are store-less: a
        # message to or from such a desk must not become visible to every
        # user of the desk, so it is neither posted in Discuss nor stored
        # here. The PBX connector does not send them; refuse them anyway.
        if not group and (kind_a == "desk" or self._identity(to_ext)[0] == "desk"):
            return {"ok": False, "error": "shared_desk"}
        log_vals = {
            "direction": "in",
            "msg_uid": msg_uid,
            "from_ext": from_ext,
            "to_ext": to_ext,
            "text": text,
            "from_name": users_a.name if kind_a == "user" else _("Desk %s", from_ext),
        }
        if payload.get("rejected"):
            self.sudo().create(dict(log_vals, state="rejected", last_error=str(payload.get("reason") or "")[:200]))
            return {"ok": True, "rejected": True}
        body_prefix = ""
        if group:
            if not group._is_member_ext(from_ext):
                self.sudo().create(dict(log_vals, state="rejected", group_id=group.id, last_error="not a member"))
                return {"ok": False, "error": "not_member"}
            channel = group.channel_id
            if kind_a == "user":
                author = users_a.partner_id
            else:  # a shared desk posting to its group: no single author
                author = self.env.ref("base.partner_root")
                body_prefix = _("Desk %s: ", from_ext)
        else:
            kind_b, users_b = self._identity(to_ext)
            if not kind_b:
                return {"ok": False, "error": "unknown_recipient"}
            channel, author = self._conversation(users_a, users_b)
        body = Markup("<p>%s</p>") % Markup("<br/>").join(
            escape(line) for line in (body_prefix + text).split("\n")
        )
        message = channel.with_context(pbx_from_sip=True).message_post(
            body=body,
            author_id=author.id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
        log = self.sudo().create(
            dict(log_vals, state="received", group_id=group.id or False,
                 channel_id=channel.id, mail_message_id=message.id)
        )
        # Recipients the PBX could not reach (offline): queue them.
        prefix_name = log_vals["from_name"]
        out_text = f"[{group.name}] {prefix_name}: {text}" if group else text
        queued = self._queue(
            [str(e) for e in payload.get("undelivered") or [] if str(e) != from_ext],
            out_text,
            from_ext=group.number if group else from_ext,
            from_name=group.name if group else prefix_name,
            channel=channel,
            message=message,
            group=group,
        )
        return {"ok": True, "message_id": message.id, "log_id": log.id, "queued": len(queued)}

    # ------------------------------------------------------------------
    # outbox
    # ------------------------------------------------------------------
    @api.model
    def _expiry_hours(self):
        icp = self.env["ir.config_parameter"].sudo()
        try:
            return int(icp.get_param("pbx_telephony.sip_message_expiry_hours") or 72)
        except ValueError:
            return 72

    @api.model
    def _queue(self, exts, text, from_ext, from_name, channel=None, message=None, group=None):
        now = fields.Datetime.now()
        vals = []
        for ext in dict.fromkeys(exts):
            if not ext:
                continue
            vals.append(
                {
                    "direction": "out",
                    "msg_uid": uuid.uuid4().hex,
                    "to_ext": ext,
                    "from_ext": from_ext or "",
                    "from_name": from_name or "",
                    "text": clean_text(text),
                    "state": "queued",
                    "next_try": now,
                    "expires_at": now + timedelta(hours=self._expiry_hours()),
                    "channel_id": channel.id if channel else False,
                    "mail_message_id": message.id if message else False,
                    "group_id": group.id if group else False,
                }
            )
        return self.sudo().create(vals)

    @api.model
    def outbox_pending(self, limit=100):
        now = fields.Datetime.now()
        Out = self.sudo()
        Out.search(
            [("direction", "=", "out"), ("state", "=", "queued"), ("expires_at", "<", now)]
        ).write({"state": "expired"})
        rows = Out.search(
            [("direction", "=", "out"), ("state", "=", "queued"), ("next_try", "<=", now)],
            order="id",
            limit=limit,
        )
        return [
            {"id": r.id, "uid": r.msg_uid, "to": r.to_ext, "from": r.from_ext,
             "from_name": r.from_name, "text": r.text}
            for r in rows
        ]

    @api.model
    def outbox_ack(self, results):
        """results: [{id, result: sent|offline|error, error}]"""
        now = fields.Datetime.now()
        done = 0
        for res in results or []:
            row = self.sudo().browse(int(res.get("id") or 0)).exists()
            if not row or row.direction != "out" or row.state != "queued":
                continue
            result = res.get("result")
            if result == "sent":
                row.write({"state": "sent", "sent_at": now, "attempts": row.attempts + 1})
            else:
                attempts = row.attempts + 1
                # offline: retry soon after the phone comes back (<= 2 min);
                # errors: exponential backoff up to 30 min
                delay = 60 if result == "offline" else min(30 * 60, 30 * 2 ** min(attempts, 6))
                vals = {
                    "attempts": attempts,
                    "next_try": now + timedelta(seconds=min(delay, 120) if result == "offline" else delay),
                    "last_error": str(res.get("error") or result or "")[:200],
                }
                if row.expires_at and vals["next_try"] > row.expires_at:
                    vals["state"] = "expired"
                row.write(vals)
            done += 1
        return {"ok": True, "acked": done}

    @api.model
    def _cron_expire(self):
        self.outbox_pending(limit=0)
