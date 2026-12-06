# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Calls on leads, and call analysis.

Every external call is logged on the matching CRM lead
(by phone) as a done "Call" activity in the chatter: direction,
result, talk / ring time, agent, line / DID, a Play link (unless the
recording is private) and a link to the call. Leads get a
Calls button.

"Send for analysis" posts the call to an external analysis API (Settings >
Telephony > Call analysis: endpoint URL + API key). The API downloads the
recording from a one-off link and either answers with the result at once or
POSTs it to the callback link later (contract: docs/odoo/CALL-ANALYSIS-API.md).
The result is kept on the call and posted on the lead.
"""

import hashlib
import json
import logging
import secrets
from datetime import timedelta

import requests
from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..tools.phone import normalize_phone

_logger = logging.getLogger(__name__)
ANALYSIS_LINK_HOURS = 48
ANALYSIS_STATES = [("none", "-"), ("sent", "Sent"), ("done", "Analysed"), ("error", "Failed")]


def token_hash(token):
    return hashlib.sha256((token or "").encode()).hexdigest()


class VoipCall(models.Model):
    _inherit = "voip.call"

    pbx_logged = fields.Boolean("Logged on records", copy=False, readonly=True)
    pbx_analysis_state = fields.Selection(ANALYSIS_STATES, "Analysis", default="none",
                                           copy=False, readonly=True, index=True)
    pbx_analysis_sent_at = fields.Datetime("Sent for analysis", copy=False, readonly=True)
    pbx_analysis_done_at = fields.Datetime("Analysed at", copy=False, readonly=True)
    pbx_analysis_error = fields.Char("Analysis problem", copy=False, readonly=True)
    pbx_analysis_summary = fields.Html("Analysis", copy=False, readonly=True, sanitize=True)
    pbx_analysis_score = fields.Float("Score", copy=False, readonly=True, aggregator="avg")
    pbx_analysis_sentiment = fields.Char("Sentiment", copy=False, readonly=True)
    pbx_analysis_transcript = fields.Text("Transcript", copy=False, readonly=True)
    pbx_analysis_token_hash = fields.Char(copy=False, readonly=True, groups="base.group_system")
    pbx_analysis_expires = fields.Datetime(copy=False, readonly=True, groups="base.group_system")

    # ------------------------------------------------------------------
    # lead matching
    # ------------------------------------------------------------------
    @api.model
    def _pbx_setup_call_activity_type(self):
        """Done Call activities are kept (Activities > Done, reports)."""
        call_type = self.env.ref("mail.mail_activity_data_call", raise_if_not_found=False)
        if call_type and not call_type.keep_done:
            call_type.sudo().keep_done = True
        return True

    # extension points (other add-ons can extend these)
    @api.model
    def _pbx_extra_links(self, phone, partner):
        """Extra voip.call values linking an external call to business records,
        e.g. {"pbx_custom_id": 7}. ``phone`` is E.164."""
        return {}

    def _pbx_card_records(self):
        """Records whose chatter gets the Call entry (not the contact)."""
        self.ensure_one()
        return [r for r in (self.pbx_lead_id,) if r]

    def _pbx_payload_records(self):
        """The 'records' of the analysis payload."""
        self.ensure_one()
        call = self.sudo()
        records = []
        if call.pbx_lead_id:
            lead = call.pbx_lead_id
            records.append({"model": "crm.lead", "id": lead.id, "name": lead.name,
                            "stage": lead.stage_id.name or "", "salesperson": lead.user_id.name or ""})
        return records

    # ------------------------------------------------------------------
    # the chatter card
    # ------------------------------------------------------------------
    def _pbx_card_head(self):
        """'Outgoing call · Answered · 1m 35s' (the activity summary)."""
        self.ensure_one()
        call = self.sudo()
        talk = call.pbx_duration or 0
        direction = {"inbound": _("Incoming call"), "outbound": _("Outgoing call")}.get(
            call.pbx_direction) or (_("Incoming call") if call.type_call == "incoming"
                                     else _("Outgoing call"))
        result = (dict(call._fields["pbx_disposition"].selection).get(call.pbx_disposition)
                  or dict(call._fields["state"].selection).get(call.state, ""))
        head = [direction, result]
        if talk:
            head.append(_("%(m)sm %(s)02ds", m=talk // 60, s=talk % 60))
        return " · ".join(h for h in head if h)

    def _pbx_card_html(self):
        self.ensure_one()
        call = self.sudo()
        sel = lambda f: dict(call._fields[f].selection).get(call[f], "")  # noqa: E731
        head = [call._pbx_card_head()]
        rows = [(_("Number"), call.phone_number)]
        if call.user_id:
            agent = call.user_id.name
            if call.pbx_source == "click_to_call":
                agent += " " + _("(click-to-call)")
            rows.append((_("Agent"), agent))
        line = sel("pbx_line") if "pbx_line" in call._fields else ""
        if call.pbx_did_id:
            line = f"{line} · {call.pbx_did_id.display_name}" if line else call.pbx_did_id.display_name
        if line:
            rows.append((_("Line"), line))
        if call.pbx_ring_seconds:
            rows.append((_("Ring time"), _("%s s", call.pbx_ring_seconds)))
        if call.pbx_after_hours:
            rows.append((_("After hours"), _("yes")))
        body = Markup("<p><b>%s</b></p>") % head[0]
        body += Markup("<ul class='mb-1'>%s</ul>") % Markup("").join(
            Markup("<li>%s: %s</li>") % (k, v) for k, v in rows)
        links = [Markup('<a href="/web#model=voip.call&amp;id=%s&amp;view_type=form">%s</a>') % (
            call.id, _("Call details"))]
        if call.pbx_has_recording and not call.pbx_recording_private:
            links.insert(0, Markup('<a href="/pbx_telephony/recording/%s" target="_blank">▶ %s</a>') % (
                call.id, _("Play voicemail") if call.pbx_has_voicemail else _("Play recording")))
        elif call.pbx_has_recording:
            links.insert(0, escape(_("Recording is private")))
        body += Markup("<p>%s</p>") % Markup(" · ").join(links)
        return body

    def _pbx_post_card(self, record, body, activity_type=None):
        """The call as a DONE 'Call' activity of the agent on ``record``
        (kept: Activities > Done, activity reports) plus its chatter entry,
        both dated at the call. Written directly: no follower notification,
        no assignment e-mail."""
        self.ensure_one()
        call = self.sudo()
        activity_type = activity_type or self.env.ref("mail.mail_activity_data_call",
                                                      raise_if_not_found=False)
        when = call.start_date or call.create_date or fields.Datetime.now()
        model = self.env["ir.model"]._get(record._name)
        if activity_type and model and "activity_ids" in record._fields:
            activity = self.env["mail.activity"].sudo().with_context(
                mail_activity_quick_update=True, mail_create_nosubscribe=True).create({
                    "res_model_id": model.id, "res_id": record.id,
                    "activity_type_id": activity_type.id,
                    "user_id": call.user_id.id or self.env.ref("base.user_root").id,
                    "summary": call._pbx_card_head()[:250],
                    "note": body,
                    "date_deadline": fields.Date.to_date(when),
                })
            activity.write({"active": False})
            activity.flush_recordset()
            self.env.cr.execute("UPDATE mail_activity SET date_done = %s WHERE id = %s",
                                (fields.Date.to_date(when), activity.id))
            activity.invalidate_recordset(["date_done"])
        self.env["mail.message"].sudo().create({
            "model": record._name, "res_id": record.id,
            "body": body, "message_type": "notification",
            "subtype_id": self.env.ref("mail.mt_activities").id,
            "mail_activity_type_id": activity_type.id if activity_type else False,
            "author_id": (call.user_id.partner_id or self.env.ref("base.partner_root")).id,
            "date": when,
            "record_name": record.display_name,
        })

    def _pbx_log_on_records(self):
        """Once per call, a done Call activity + chatter entry on the lead,
        the lead and the contact (the
        contact too, as a Call, no longer a plain note)."""
        for call in self.sudo():
            if call.pbx_direction == "internal" or call.pbx_logged:
                continue
            body = call._pbx_card_html()
            for record in call._pbx_card_records():
                call._pbx_post_card(record, body)
            if call.partner_id and not self.env.context.get("pbx_skip_partner"):
                call._pbx_post_card(call.partner_id, body)
            call.pbx_logged = True

    # ------------------------------------------------------------------
    # analysis API
    # ------------------------------------------------------------------
    @api.model
    def _pbx_analysis_config(self):
        icp = self.env["ir.config_parameter"].sudo()
        url = (icp.get_param("pbx_telephony.analysis_url") or "").strip()
        key = (icp.get_param("pbx_telephony.analysis_api_key") or "").strip()
        return url, key

    def _pbx_base_url(self):
        icp = self.env["ir.config_parameter"].sudo()
        return (icp.get_param("pbx_telephony.provision_base_url")
                or icp.get_param("web.base.url") or "").rstrip("/")

    def _pbx_analysis_payload(self, token, expires):
        self.ensure_one()
        call = self.sudo()
        base = self._pbx_base_url()
        records = call._pbx_payload_records()
        return {
            "call_id": call.id,
            "direction": call.pbx_direction or ("inbound" if call.type_call == "incoming" else "outbound"),
            "disposition": call.pbx_disposition or "",
            "number": call.phone_number or "",
            "agent": {"name": call.user_id.name or "", "email": call.user_id.email or "",
                      "user_id": call.user_id.id or 0},
            "started_at": fields.Datetime.to_string(call.start_date or call.create_date),
            "talk_seconds": call.pbx_duration or 0,
            "ring_seconds": call.pbx_ring_seconds or 0,
            "line": call.pbx_line or "",
            "did": call.pbx_did_id.number if call.pbx_did_id else "",
            "records": records,
            "recording_url": f"{base}/pbx_telephony/analysis/{token}/recording",
            "callback_url": f"{base}/pbx_telephony/analysis/{token}/result",
            "links_expire_at": fields.Datetime.to_string(expires),
        }

    def action_pbx_send_analysis(self):
        url, key = self._pbx_analysis_config()
        if not url or not key:
            raise UserError(_("Call analysis is not set up: Settings > Telephony > Call analysis "
                              "(endpoint URL and API key)."))
        sent, failed = 0, []
        for call in self:
            if not call.pbx_has_recording:
                failed.append(_("%s: no recording", call.display_name))
                continue
            if not call.pbx_can_play_recording:
                failed.append(_("%s: the recording is private", call.display_name))
                continue
            ok, err = call._pbx_send_analysis(url, key)
            if ok:
                sent += 1
            else:
                failed.append(f"{call.display_name}: {err}")
        if failed and not sent:
            raise UserError("\n".join(failed))
        return {"type": "ir.actions.client", "tag": "display_notification", "params": {
            "type": "warning" if failed else "success",
            "title": _("Call analysis"),
            "message": _("%s call(s) sent.", sent) + ("\n" + "\n".join(failed) if failed else "")}}

    def _pbx_send_analysis(self, url, key):
        self.ensure_one()
        call = self.sudo()
        token = secrets.token_urlsafe(32)
        expires = fields.Datetime.now() + timedelta(hours=ANALYSIS_LINK_HOURS)
        call.write({"pbx_analysis_token_hash": token_hash(token), "pbx_analysis_expires": expires,
                    "pbx_analysis_state": "sent", "pbx_analysis_sent_at": fields.Datetime.now(),
                    "pbx_analysis_error": False})
        try:
            resp = requests.post(url, json=call._pbx_analysis_payload(token, expires), timeout=20,
                                 headers={"Authorization": f"Bearer {key}",
                                          "X-PBX-Call-Id": str(call.id)})
        except requests.RequestException as e:
            call.write({"pbx_analysis_state": "error",
                        "pbx_analysis_error": _("API unreachable (%s)", type(e).__name__)})
            return False, call.pbx_analysis_error
        if resp.status_code >= 400:
            call.write({"pbx_analysis_state": "error",
                        "pbx_analysis_error": _("API answered HTTP %s", resp.status_code)})
            return False, call.pbx_analysis_error
        try:
            data = resp.json()
        except ValueError:
            data = {}
        _logger.info("pbx_telephony: call %s sent for analysis (HTTP %s)", call.id, resp.status_code)
        if isinstance(data, dict) and any(k in data for k in ("summary", "result", "score")):
            call._pbx_store_analysis(data)
        return True, ""

    def _pbx_store_analysis(self, data):
        """Keep the API's result and post it on the lead."""
        self.ensure_one()
        call = self.sudo()
        if isinstance(data.get("result"), dict):
            data = dict(data["result"], **{k: v for k, v in data.items() if k != "result"})
        summary = str(data.get("summary") or "")[:20000]
        steps = data.get("next_steps") or []
        if isinstance(steps, str):
            steps = [steps]
        try:
            score = float(data.get("score")) if data.get("score") not in (None, "") else 0.0
        except (TypeError, ValueError):
            score = 0.0
        sentiment = str(data.get("sentiment") or "")[:64]
        html = Markup("<p><b>%s</b></p>") % _("Call analysis")
        if summary:
            html += Markup("<p>%s</p>") % summary
        facts = []
        if data.get("score") not in (None, ""):
            facts.append(_("Score: %s", data.get("score")))
        if sentiment:
            facts.append(_("Sentiment: %s", sentiment))
        if facts:
            html += Markup("<p>%s</p>") % " · ".join(facts)
        if steps:
            html += Markup("<p>%s</p><ul>%s</ul>") % (_("Next steps:"), Markup("").join(
                Markup("<li>%s</li>") % str(s)[:500] for s in steps[:20]))
        extra = {k: v for k, v in data.items() if k not in (
            "summary", "score", "sentiment", "next_steps", "transcript", "call_id")}
        if extra:
            html += Markup("<details><summary>%s</summary><pre>%s</pre></details>") % (
                _("More"), json.dumps(extra, ensure_ascii=False, indent=1)[:5000])
        call.write({
            "pbx_analysis_state": "done", "pbx_analysis_done_at": fields.Datetime.now(),
            "pbx_analysis_summary": html, "pbx_analysis_score": score,
            "pbx_analysis_sentiment": sentiment or False,
            "pbx_analysis_transcript": str(data.get("transcript") or "")[:200000] or False,
            "pbx_analysis_error": False,
        })
        card = html + Markup('<p><a href="/web#model=voip.call&amp;id=%s&amp;view_type=form">%s</a></p>') % (
            call.id, _("Call details"))
        for record in call._pbx_card_records():
            record.sudo()._message_log(body=card, author_id=call.user_id.partner_id.id or None)
        return True

    @api.model
    def _pbx_analysis_call(self, token):
        """The call a one-off analysis link belongs to (sudo), or empty."""
        if not token or len(token) > 100:
            return self.browse()
        call = self.sudo().search([("pbx_analysis_token_hash", "=", token_hash(token))], limit=1)
        if not call or not call.pbx_analysis_expires or call.pbx_analysis_expires < fields.Datetime.now():
            return self.browse()
        return call


class CrmLead(models.Model):
    _inherit = "crm.lead"

    pbx_call_count = fields.Integer("Calls", compute="_compute_pbx_call_count")

    def _compute_pbx_call_count(self):
        data = dict(self.env["voip.call"].sudo()._read_group(
            [("pbx_lead_id", "in", self.ids)], ["pbx_lead_id"], ["__count"]))
        for lead in self:
            lead.pbx_call_count = data.get(lead, 0)

    def action_pbx_calls(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("pbx_telephony.voip_call_pbx_action_records")
        action["domain"] = [("pbx_lead_id", "=", self.id)]
        action["name"] = _("Calls: %s", self.name)
        return action

