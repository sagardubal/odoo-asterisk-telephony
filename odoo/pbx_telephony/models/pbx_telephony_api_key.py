# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""API keys for the Call API v1 (/pbx_telephony/api/v1, controllers/api.py).

One key per calling system (e.g. "Telecalling App"). Only a SHA-256 hash of
the key is stored; the key itself and the webhook secret are shown once, in
the reveal wizard, and never again. The webhook secret has to be stored as
is, because Odoo signs every webhook with it.

The business logic of the API (placing a call, round robin, JSON) lives in
``_pbx_api_*`` methods here and on voip.call / crm.team / res.users, so the
controller only does HTTP.
"""

import hashlib
import ipaddress
import json
import secrets
from datetime import datetime, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from ..tools.net import ip_in, valid_entry
from ..tools.phone import is_e164, normalize_phone

KEY_PREFIX = "pbx_live_"
# shown in the list: "pbx_live_" + the first 8 random characters
SHOWN_PREFIX_LEN = len(KEY_PREFIX) + 8
MAX_METADATA_BYTES = 2048
MAX_REFERENCE_LEN = 64
PRIVATE_HTTP_NETS = [ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("192.168.0.0/16")]


def hash_key(key):
    return hashlib.sha256(str(key or "").encode()).hexdigest()


def webhook_url_ok(url):
    """https anywhere, or plain http only to a LAN address (10.x / 192.168.x)."""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False
    if not parsed.hostname or parsed.username or parsed.password:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme != "http":
        return False
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return False
    return any(ip in net for net in PRIVATE_HTTP_NETS)


class PbxApiError(Exception):
    """An API request that cannot be served: HTTP status + short error code."""

    def __init__(self, status, code, message="", **extra):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def to_json(self):
        return dict({"error": self.code, "message": self.message or self.code}, **self.extra)


class PbxTelephonyApiKey(models.Model):
    _name = "pbx.telephony.api_key"
    _description = "Telephony Call API Key"
    _order = "name, id"

    name = fields.Char(
        "System", required=True, help="Who uses this key, e.g. 'Telecalling App'."
    )
    key_prefix = fields.Char(
        "Key", readonly=True, copy=False, index=True,
        help="Start of the key, to recognise it. The full key is shown only once.",
    )
    key_hash = fields.Char(readonly=True, copy=False, groups="base.group_system")
    webhook_secret = fields.Char(readonly=True, copy=False, groups="base.group_system")
    has_key = fields.Boolean(compute="_compute_has_key")
    active = fields.Boolean(default=True)
    team_ids = fields.Many2many(
        "crm.team",
        "pbx_telephony_api_key_team_rel",
        "key_id",
        "team_id",
        string="Teams",
        help="Teams this key may place calls for and list agents of. Empty = all teams.",
    )
    allowed_ips = fields.Char(
        "Allowed IPs",
        help="Optional comma-separated list of addresses or CIDR ranges the app calls from. "
        "Empty = any address.",
    )
    callback_url = fields.Char(
        "Default Webhook URL",
        help="call.completed webhooks go here unless a call gives its own "
        "callback_url. https, or http to a 10.x / 192.168.x address only.",
    )
    last_used_at = fields.Datetime("Last Used", readonly=True, copy=False)
    call_count = fields.Integer("Calls", compute="_compute_call_count")
    notes = fields.Text()

    @api.depends("key_prefix")
    def _compute_has_key(self):
        for key in self:
            key.has_key = bool(key.sudo().key_hash)

    def _compute_call_count(self):
        data = self.env["voip.call"].sudo()._read_group(
            [("pbx_api_key_id", "in", self.ids)], ["pbx_api_key_id"], ["__count"]
        )
        counts = {key.id: count for key, count in data}
        for key in self:
            key.call_count = counts.get(key.id, 0)

    @api.constrains("callback_url")
    def _check_callback_url(self):
        for key in self:
            if key.callback_url and not webhook_url_ok(key.callback_url):
                raise ValidationError(_(
                    "The webhook URL must be https, or http to a 10.x / 192.168.x "
                    "address."))

    @api.constrains("allowed_ips")
    def _check_allowed_ips(self):
        for key in self:
            for ip in key._pbx_allowed_ips():
                if not valid_entry(ip):
                    raise ValidationError(_("%s is not an IP address or CIDR range.", ip))

    def _pbx_allowed_ips(self):
        self.ensure_one()
        return [ip.strip() for ip in (self.allowed_ips or "").split(",") if ip.strip()]

    # ------------------------------------------------------------------
    # key generation (shown once)
    # ------------------------------------------------------------------
    def action_generate_key(self):
        """New key + webhook secret. The old key stops working at once."""
        self.ensure_one()
        key = KEY_PREFIX + secrets.token_urlsafe(30)  # 40 url-safe characters
        webhook_secret = "whsec_" + secrets.token_urlsafe(32)
        self.sudo().write({
            "key_prefix": key[:SHOWN_PREFIX_LEN],
            "key_hash": hash_key(key),
            "webhook_secret": webhook_secret,
        })
        # The plaintext only travels to the browser, in the wizard's context
        # defaults; the wizard never saves it (see PbxTelephonyApiKeyReveal).
        return {
            "type": "ir.actions.act_window",
            "name": _("API key for %s", self.name),
            "res_model": "pbx.telephony.api_key.reveal",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_api_key_id": self.id,
                "default_api_key": key,
                "default_webhook_secret": webhook_secret,
            },
        }

    # ------------------------------------------------------------------
    # authentication (controller, superuser)
    # ------------------------------------------------------------------
    @api.model
    def _pbx_authenticate(self, token):
        token = str(token or "").strip()
        if not token.startswith(KEY_PREFIX) or len(token) < SHOWN_PREFIX_LEN + 8:
            return self.browse()
        digest = hash_key(token)
        for key in self.sudo().search([("key_prefix", "=", token[:SHOWN_PREFIX_LEN])]):
            if key.key_hash and secrets.compare_digest(key.key_hash, digest):
                return key
        return self.browse()

    def _pbx_ip_allowed(self, remote_addr):
        self.ensure_one()
        allowed = self._pbx_allowed_ips()
        return not allowed or ip_in(remote_addr, allowed)

    def _pbx_touch(self):
        """last_used_at, written at most once a minute (no hot row)."""
        self.ensure_one()
        now = fields.Datetime.now()
        if not self.last_used_at or now - self.last_used_at > timedelta(minutes=1):
            self.sudo().last_used_at = now

    # ------------------------------------------------------------------
    # scope
    # ------------------------------------------------------------------
    def _pbx_teams(self):
        """Teams this key covers (all teams when none are set)."""
        self.ensure_one()
        return self.sudo().team_ids or self.env["crm.team"].sudo().search([])

    def _pbx_find_team(self, value):
        """Team by id or (case-insensitive) name, within the key's teams."""
        self.ensure_one()
        Team = self.env["crm.team"].sudo()
        if value in (None, "", False):
            return Team
        if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
            team = Team.browse(int(value)).exists()
        elif isinstance(value, str):
            team = Team.search([("name", "=ilike", value.strip())], limit=1)
        else:
            raise PbxApiError(400, "invalid_team", "team must be an id or a name")
        if not team:
            raise PbxApiError(404, "team_not_found", "No such team")
        if self.sudo().team_ids and team not in self.sudo().team_ids:
            raise PbxApiError(403, "team_not_allowed", "This key may not use that team")
        return team

    def _pbx_find_agent(self, value):
        """Agent by PBX extension, else by Odoo login."""
        self.ensure_one()
        Users = self.env["res.users"].sudo()
        value = str(value or "").strip()
        user = Users.search([("share", "=", False), ("pbx_extension", "=", value)], limit=1)
        if not user:
            user = Users.search([("share", "=", False), ("login", "=", value)], limit=1)
        if not user:
            raise PbxApiError(404, "agent_not_found", "No agent with that extension or login")
        teams = self.sudo().team_ids
        if teams and not (user.crm_team_member_ids.crm_team_id & teams):
            raise PbxApiError(403, "agent_not_allowed", "The agent is not in this key's teams")
        return user

    def _pbx_find_line(self, value):
        Did = self.env["pbx.telephony.did"].sudo()
        if value in (None, "", False):
            return Did
        did = Did.browse()
        text = str(value).strip() if isinstance(value, (int, str)) else ""
        if text.isdigit() and len(text) < 8:  # an id; numbers have 10+ digits
            did = Did.browse(int(text)).exists()
        elif text:
            did = Did._pbx_find(text)
        if not did:
            raise PbxApiError(404, "line_not_found", "No such line (DID)")
        if not did.outbound_allowed:
            raise PbxApiError(422, "line_not_usable", "That line is flagged or retired")
        return did

    # ------------------------------------------------------------------
    # POST /calls
    # ------------------------------------------------------------------
    def _pbx_api_place_call(self, body):
        """Validate, pick the agent, apply the line and start click-to-call.

        Raises PbxApiError; the controller runs this in a savepoint, so a
        refused call leaves nothing behind (no call row, no pointer move, no
        caller-ID switch).
        """
        self.ensure_one()
        if not isinstance(body, dict):
            raise PbxApiError(400, "invalid_json", "The body must be a JSON object")
        # --- plain validation first (nothing is written before this passes)
        raw_to = body.get("to")
        raw_to = str(raw_to).strip() if isinstance(raw_to, (str, int)) else ""
        digits = "".join(c for c in raw_to if c.isdigit())
        phone = normalize_phone(raw_to, self.env)
        if raw_to.isdigit() and len(digits) <= 6:
            raise PbxApiError(422, "invalid_number", "Internal extensions cannot be called via the API")
        if not is_e164(phone):
            raise PbxApiError(422, "invalid_number", "'to' must be a valid phone number")
        reference = body.get("reference")
        if reference is not None and not isinstance(reference, (str, int)):
            raise PbxApiError(422, "invalid_reference", "reference must be a string")
        reference = str(reference).strip() if reference is not None else ""
        if len(reference) > MAX_REFERENCE_LEN:
            raise PbxApiError(422, "invalid_reference", "reference is longer than 64 characters")
        metadata = body.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise PbxApiError(422, "invalid_metadata", "metadata must be a JSON object")
        metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else ""
        if len(metadata_json.encode()) > MAX_METADATA_BYTES:
            raise PbxApiError(422, "invalid_metadata", "metadata is larger than 2 KB")
        callback_url = body.get("callback_url") or ""
        if callback_url and (not isinstance(callback_url, str) or not webhook_url_ok(callback_url)):
            raise PbxApiError(422, "invalid_callback_url",
                               "callback_url must be https (or http to a 10.x / 192.168.x address)")
        did = self._pbx_find_line(body.get("line"))
        team = self._pbx_find_team(body.get("team"))

        # --- agent: named, or round robin within the team
        if body.get("agent") not in (None, ""):
            agent = self._pbx_find_agent(body.get("agent"))
            if team and team not in agent.crm_team_member_ids.crm_team_id:
                raise PbxApiError(422, "agent_not_in_team", "The agent is not a member of that team")
            if not agent.pbx_api_available:
                raise PbxApiError(409, "agent_unavailable", "The agent does not take API calls now")
            if not agent._pbx_c2c_device():
                raise PbxApiError(422, "agent_no_device", "The agent has no click-to-call device")
            if did and not agent._pbx_api_can_use_did(did):
                raise PbxApiError(422, "line_not_allowed", "The agent may not use that line")
        else:
            if not team:
                raise PbxApiError(422, "team_required", "Give an agent, or a team for round robin")
            agent = team._pbx_rr_pick(did=did)
            if not agent:
                raise PbxApiError(409, "no_agent_available", "No agent of the team is available")

        # --- line: the agent's next-call caller ID (same rule as the phone menu)
        if did:
            agent._pbx_api_set_next_did(did, phone=phone)
        line = agent.sudo()._pbx_effective_outbound_did()
        res = agent.sudo()._pbx_c2c_start(
            phone,
            allow_internal=False,
            call_vals={
                "pbx_api_key_id": self.id,
                "pbx_api_reference": reference or False,
                "pbx_api_metadata": metadata_json or False,
                "pbx_api_callback_url": callback_url or False,
                "pbx_did_id": line.id or False,
                "pbx_team_id": (team or agent.pbx_team_id).id or False,
            },
        )
        if not res.get("ok"):
            status = 502 if res.get("error") in ("pbx_unavailable", "pbx_not_configured") else 422
            raise PbxApiError(status, res.get("error") or "call_failed", res.get("message", ""))
        call = self.env["voip.call"].sudo().browse(res["call_id"])
        return {
            "call_id": call.id,
            "status": "ringing_agent",
            "reference": reference or None,
            "agent": {"extension": agent._pbx_api_extension(), "name": agent.name},
            "line": call._pbx_api_did_json(line),
        }

    # ------------------------------------------------------------------
    # GET endpoints
    # ------------------------------------------------------------------
    def _pbx_api_call(self, call_id):
        """A call placed with THIS key, else 404 (never another key's)."""
        self.ensure_one()
        call = self.env["voip.call"].sudo().search(
            [("id", "=", int(call_id)), ("pbx_api_key_id", "=", self.id)], limit=1
        )
        if not call:
            raise PbxApiError(404, "not_found", "No such call for this key")
        return call

    def _pbx_api_list_calls(self, params):
        self.ensure_one()
        domain = [("pbx_api_key_id", "=", self.id)]
        if params.get("reference"):
            domain.append(("pbx_api_reference", "=", str(params["reference"])))
        if params.get("since"):
            since = self._pbx_parse_since(params["since"])
            domain.append(("create_date", ">=", since))
        try:
            limit = int(params.get("limit") or 50)
        except (TypeError, ValueError):
            raise PbxApiError(400, "invalid_limit", "limit must be a number") from None
        limit = max(1, min(limit, 100))
        calls = self.env["voip.call"].sudo().search(domain, order="create_date desc, id desc",
                                                    limit=limit)
        return {"calls": [call._pbx_api_json() for call in calls], "count": len(calls)}

    @api.model
    def _pbx_parse_since(self, value):
        """ISO 8601 date or date-time; without an offset it is India time."""
        text = str(value).strip()
        if "T" in text:
            # an unencoded "+05:30" arrives as " 05:30" in a query string
            text = text.replace(" ", "+").replace("Z", "+00:00")
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            raise PbxApiError(400, "invalid_since", "since must be an ISO 8601 date or date-time") from None
        if when.tzinfo is None:
            when = when.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
        return when.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    def _pbx_api_lines(self):
        """DIDs that can be presented on outbound calls (active, not flagged
        or retired), limited to the key's teams when it has any."""
        self.ensure_one()
        Did = self.env["pbx.telephony.did"].sudo()
        dids = Did.search([("state", "=", "active")])
        teams = self.sudo().team_ids
        if teams:
            members = teams.crm_team_member_ids.user_id
            dids = dids.filtered(lambda d: d.team_id in teams or d.pool_user_ids & members)
        return {"lines": [
            dict(
                self.env["voip.call"]._pbx_api_did_json(did),
                team={"id": did.team_id.id, "name": did.team_id.name} if did.team_id else None,
                agents=[e for e in (u._pbx_api_extension() for u in did.pool_user_ids
                                    if u.active) if e],
            )
            for did in dids
        ]}

    def _pbx_api_agents(self, team_value=None):
        self.ensure_one()
        teams = self._pbx_find_team(team_value) if team_value not in (None, "") else self._pbx_teams()
        rows = []
        for team in teams:
            for user in team._pbx_rr_members():
                rows.append({
                    "extension": user._pbx_api_extension() or None,
                    "name": user.name,
                    "login": user.login,
                    "team": {"id": team.id, "name": team.name},
                    "available": bool(user.pbx_api_available and not user._pbx_api_busy()),
                    "has_c2c_device": bool(user._pbx_c2c_device()),
                })
        return {"agents": rows}


class PbxTelephonyApiKeyReveal(models.TransientModel):
    """Shows a freshly generated key and webhook secret ONCE.

    The values come in as context defaults and are never written to the
    database: the dialog has no Save button, and create() drops them.
    """

    _name = "pbx.telephony.api_key.reveal"
    _description = "Telephony API key (shown once)"

    api_key_id = fields.Many2one("pbx.telephony.api_key", readonly=True)
    api_key = fields.Char("API Key", readonly=True)
    webhook_secret = fields.Char("Webhook Secret", readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            vals.pop("api_key", None)
            vals.pop("webhook_secret", None)
        # ... and not from the context defaults either
        ctx = {k: v for k, v in self.env.context.items()
               if k not in ("default_api_key", "default_webhook_secret")}
        return super(PbxTelephonyApiKeyReveal, self.with_context(ctx)).create(vals_list)
