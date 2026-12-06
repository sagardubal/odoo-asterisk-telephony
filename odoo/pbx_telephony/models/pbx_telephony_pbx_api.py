# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Odoo -> FreePBX connector calls (/pbx/* on the recording server).

Same URL, secret header and allowed IPs as click-to-call: Settings >
Telephony > PBX connector. The connector runs the FreePBX side (see
pbx_connector/pbx_connector/pbxadmin.py).

Status and health answers are cached in ``pbx.telephony.pbx.snapshot``
(one row per kind) so the phone board can refresh every 10 s for several
managers without asking FreePBX more than once per 10 s.
"""

import json
import logging
from datetime import timedelta

import psycopg2
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class PbxPbxError(UserError):
    """The connector could not be reached or refused the request."""


class PbxTelephonyPbxApi(models.AbstractModel):
    _name = "pbx.telephony.pbx.api"
    _description = "FreePBX connector API"

    @api.model
    def _pbx_connector(self):
        icp = self.env["ir.config_parameter"].sudo()
        base = (icp.get_param("pbx_telephony.connector_url") or "").rstrip("/")
        secret = icp.get_param("pbx_telephony.connector_token") or ""
        if not base or not secret:
            raise PbxPbxError(_(
                "The PBX connector is not configured (Settings > Telephony > PBX "
                "connector: URL and connector token)."))
        return base, secret

    @api.model
    def _pbx_call(self, method, path, payload=None, params=None, timeout=15):
        """JSON request to the connector. Raises PbxPbxError with a message a
        manager can act on; never includes the payload (it may hold secrets)."""
        base, secret = self._pbx_connector()
        try:
            resp = requests.request(
                method, f"{base}{path}", json=payload, params=params or None,
                timeout=timeout, headers={"X-PBX-Connector-Token": secret})
        except requests.RequestException as e:
            raise PbxPbxError(_("The PBX connector is unreachable (%s).", type(e).__name__)) from None
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code == 403:
            raise PbxPbxError(_(
                "The PBX connector refused Odoo (403): check the connector token and "
                "that Odoo's IP is in its allowed_ips."))
        if resp.status_code == 503:
            raise PbxPbxError(_("The PBX connector says: %s", data.get("error") or _("not available")))
        if resp.status_code >= 400:
            raise PbxPbxError(_("The PBX connector answered HTTP %(code)s: %(error)s",
                                 code=resp.status_code, error=data.get("error") or "-"))
        return data

    # ------------------------------------------------------------------
    @api.model
    def _pbx_list_extensions(self, number=None):
        data = self._pbx_call("GET", "/pbx/extensions",
                               params={"number": number} if number else None)
        return data.get("extensions") or []

    @api.model
    def _pbx_apply(self, actions):
        """POST actions; returns the connector's per-action results (same order)."""
        if not actions:
            return []
        data = self._pbx_call("POST", "/pbx/extensions", payload={"actions": actions}, timeout=60)
        return data.get("results") or []

    @api.model
    def _pbx_ldap_reader_password(self):
        data = self._pbx_call("GET", "/pbx/ldap-reader")
        if not data.get("password"):
            raise PbxPbxError(_("The connector returned no LDAP reader password."))
        return data["password"]


class PbxTelephonyPbxSnapshot(models.Model):
    """Last /pbx/status and /pbx/health answer (one row per kind)."""

    _name = "pbx.telephony.pbx.snapshot"
    _description = "FreePBX status cache"

    kind = fields.Selection([("status", "Status"), ("health", "Health")], required=True)
    payload = fields.Text()
    ok = fields.Boolean()
    error = fields.Char()
    fetched_at = fields.Datetime()
    last_ok_at = fields.Datetime()

    _sql_constraints = [("kind_uniq", "unique(kind)", "One snapshot per kind.")]

    @api.model
    def _pbx_get(self, kind, max_age=10):
        """Cached connector answer: {"ok", "data", "error", "fetched_at",
        "last_ok_at"}. Fetches when older than ``max_age`` seconds; if another
        request is fetching right now, returns what is cached."""
        Snap = self.sudo()
        snap = Snap.search([("kind", "=", kind)], limit=1)
        if not snap:
            try:
                with self.env.cr.savepoint():
                    snap = Snap.create({"kind": kind})
            except psycopg2.IntegrityError:
                snap = Snap.search([("kind", "=", kind)], limit=1)
        now = fields.Datetime.now()
        if not snap.fetched_at or snap.fetched_at < now - timedelta(seconds=max_age):
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "SELECT id FROM pbx_telephony_pbx_snapshot WHERE id = %s FOR UPDATE NOWAIT",
                        [snap.id])
                    snap._pbx_refresh()
            except psycopg2.errors.LockNotAvailable:
                pass  # someone else is refreshing; serve the cached answer
        return snap._pbx_as_dict()

    def _pbx_refresh(self):
        self.ensure_one()
        now = fields.Datetime.now()
        try:
            data = self.env["pbx.telephony.pbx.api"]._pbx_call("GET", f"/pbx/{self.kind}", timeout=8)
            self.write({"payload": json.dumps(data), "ok": True, "error": False,
                        "fetched_at": now, "last_ok_at": now})
        except UserError as e:
            self.write({"ok": False, "error": str(e.args[0] if e.args else e)[:250], "fetched_at": now})

    def _pbx_as_dict(self):
        self.ensure_one()
        try:
            data = json.loads(self.payload or "{}")
        except ValueError:
            data = {}
        return {"ok": self.ok, "data": data if self.ok else {}, "error": self.error or "",
                "fetched_at": self.fetched_at, "last_ok_at": self.last_ok_at}
