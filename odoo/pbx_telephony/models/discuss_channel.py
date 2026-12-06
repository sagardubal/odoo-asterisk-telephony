# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models
from odoo.tools import html2plaintext


class DiscussChannel(models.Model):
    _inherit = "discuss.channel"

    pbx_chat_group_id = fields.Many2one(
        "pbx.telephony.chat_group", "SIP Chat Group", readonly=True, index="btree_not_null"
    )

    def message_post(self, **kwargs):
        message = super().message_post(**kwargs)
        if (
            not self.env.context.get("pbx_from_sip")
            and message
            and message.message_type == "comment"
            and len(self) == 1
        ):
            self._pbx_queue_to_sip(message)
        return message

    def _pbx_queue_to_sip(self, message):
        """Queue a Discuss message for the desk phones of the other side.

        Only authors with a desk extension are bridged; people without one
        use the Odoo app only (no anonymous SIP message). DMs are bridged
        only between PERSONAL desks: a user sitting at a shared desk
        (117, 132/133, 151-154...) would expose the DM to everyone at that
        desk, so neither side of such a DM goes to SIP.
        """
        self.ensure_one()
        channel = self.sudo()
        Users = self.env["res.users"]
        author = message.author_id
        author_users = author.user_ids.filtered(lambda u: not u.share)
        author_exts = {u._pbx_desk_extension() for u in author_users} - {""}
        if not author_exts:
            return
        text = html2plaintext(message.body or "").strip()
        if message.attachment_ids:
            text += f" (+{len(message.attachment_ids)} attachment(s) in Odoo)"
        text = text.strip()
        if not text:
            return
        name = author.name or "Odoo"
        SipMessage = self.env["pbx.telephony.sip_message"]
        group = channel.pbx_chat_group_id
        if group:
            exts = [
                u._pbx_desk_extension()
                for u in group.user_ids
                if u.pbx_sip_chat and u.partner_id != author
            ]
            SipMessage._queue(
                [e for e in dict.fromkeys(exts) if e and e not in author_exts],
                f"[{group.name}] {name}: {text}",
                from_ext=group.number,
                from_name=group.name,
                channel=channel,
                message=message,
                group=group,
            )
        elif channel.channel_type == "chat":

            def personal(ext):
                return len(Users._pbx_users_for_desk(ext)) == 1

            from_ext = next((e for e in sorted(author_exts) if personal(e)), "")
            if not from_ext:
                return
            others = channel.channel_member_ids.partner_id - author
            exts = [
                u._pbx_desk_extension()
                for u in others.user_ids
                if not u.share and u.pbx_sip_chat
            ]
            SipMessage._queue(
                [e for e in exts if e and personal(e)], f"{name}: {text}",
                from_ext=from_ext, from_name=name, channel=channel, message=message,
            )
