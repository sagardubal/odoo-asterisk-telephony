# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Analog (FXS) gateways and their ports.

A Dinstar DAG2000-24S has 24 analog ports. Each port logs in to FreePBX as
one extension. Assigning a Phone User to a port (Phone User form > Analog
port, or the port's own form) makes the person's analog number an FXS
extension on FreePBX and writes that account into the gateway port through
the PBX connector (POST /pbx/gateways/port). The connector reads the port
password from FreePBX itself and keeps the gateway's admin login; Odoo
only says "port 5 of unit1 = 101 Pat Owner".
"""

import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .pbx_telephony_pbx_api import PbxPbxError

_logger = logging.getLogger(__name__)


class PbxTelephonyGateway(models.Model):
    _name = "pbx.telephony.gateway"
    _description = "Analog Gateway (FXS)"
    _inherit = ["mail.thread"]
    _order = "sequence, name, id"

    name = fields.Char(required=True, tracking=True, help="e.g. Dinstar 1 (ground floor)")
    sequence = fields.Integer(default=10)
    key = fields.Char("Connector key", required=True, tracking=True,
                      help="The [gateway:<key>] section in the PBX connector's ini "
                      "(it holds the address and admin login), e.g. unit1.")
    host = fields.Char("Address", tracking=True, help="For reference: the connector's ini decides.")
    port_count = fields.Integer("Ports", default=24, required=True)
    port_ids = fields.One2many("pbx.telephony.gateway.port", "gateway_id", "Ports")
    used_count = fields.Integer("Assigned", compute="_compute_counts")
    online_count = fields.Integer("Online", compute="_compute_counts")
    active = fields.Boolean(default=True, tracking=True)
    notes = fields.Text()
    last_sync = fields.Datetime("Last read", readonly=True)
    sync_error = fields.Char("Problem", readonly=True)

    _sql_constraints = [("key_uniq", "unique(key)", "Another gateway already uses this connector key.")]

    @api.depends("port_ids.person_id", "port_ids.online_status")
    def _compute_counts(self):
        for gw in self:
            gw.used_count = len(gw.port_ids.filtered("person_id"))
            gw.online_count = len(gw.port_ids.filtered(lambda p: p.online_status == "online"))

    @api.constrains("key")
    def _check_key(self):
        for gw in self:
            if not (gw.key or "").replace("_", "").replace("-", "").isalnum() or gw.key != gw.key.lower():
                raise ValidationError(_("Connector key: lower-case letters, digits, - and _ only."))

    @api.model_create_multi
    def create(self, vals_list):
        gateways = super().create(vals_list)
        gateways._pbx_make_ports()
        return gateways

    def write(self, vals):
        res = super().write(vals)
        if "port_count" in vals:
            self._pbx_make_ports()
        return res

    def _pbx_make_ports(self):
        Port = self.env["pbx.telephony.gateway.port"].sudo()
        for gw in self:
            have = set(gw.with_context(active_test=False).port_ids.mapped("index"))
            Port.create([{"gateway_id": gw.id, "index": i}
                         for i in range(gw.port_count) if i not in have])

    def action_pbx_read(self):
        """Read every gateway's ports from the device (what is really on it)."""
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        try:
            data = self.env["pbx.telephony.pbx.api"]._pbx_call("GET", "/pbx/gateways", timeout=90)
        except PbxPbxError as e:
            raise UserError(str(e)) from None
        by_key = {g.get("key"): g for g in data.get("gateways") or []}
        now = fields.Datetime.now()
        for gw in self or self.search([]):
            row = by_key.get(gw.key)
            if not row:
                gw.write({"sync_error": _("The connector has no [gateway:%s] section.", gw.key),
                          "last_sync": now})
                continue
            if not row.get("reachable"):
                gw.write({"sync_error": row.get("error") or _("unreachable"), "last_sync": now})
                continue
            ports = {p.index: p for p in gw.port_ids}
            for item in row.get("port_list") or []:
                port = ports.get(int(item.get("index", -1)))
                if port:
                    port.write({"device_number": item.get("number") or False,
                                "device_name": item.get("name") or False})
            gw.write({"sync_error": False, "last_sync": now})
        return True


class PbxTelephonyGatewayPort(models.Model):
    _name = "pbx.telephony.gateway.port"
    _description = "Analog Gateway Port"
    _order = "gateway_id, index"

    gateway_id = fields.Many2one("pbx.telephony.gateway", required=True, ondelete="cascade",
                                 index=True)
    index = fields.Integer("Device port", required=True,
                           help="As the gateway's web page numbers it (0-23).")
    label = fields.Char("Port", compute="_compute_label", store=True)
    name = fields.Char(compute="_compute_label", store=True)
    # the person side holds the link (Phone User > Analog port, unique)
    person_ids = fields.One2many("pbx.telephony.person", "fxs_port_id", "Phone Users")
    person_id = fields.Many2one("pbx.telephony.person", "Phone User", compute="_compute_person",
                                inverse="_inverse_person", search="_search_person")
    number = fields.Char("Number", compute="_compute_person")
    extension_id = fields.Many2one("pbx.telephony.extension", compute="_compute_person")
    online_status = fields.Selection(related="extension_id.online_status")
    device_number = fields.Char("On the gateway", readonly=True,
                                help="The SIP account on the device at the last push or read.")
    device_name = fields.Char("Name on the gateway", readonly=True)
    push_state = fields.Selection(
        [("none", "-"), ("ok", "Pushed"), ("error", "Failed")], "Gateway", default="none",
        readonly=True)
    push_error = fields.Char("Gateway problem", readonly=True)
    pushed_at = fields.Datetime("Pushed", readonly=True)
    differs = fields.Boolean("Differs from gateway", compute="_compute_person",
                             help="The number on the device is not the assigned person's number.")
    active = fields.Boolean(related="gateway_id.active", store=True)

    _sql_constraints = [("port_uniq", "unique(gateway_id, index)", "This port already exists.")]

    @api.depends("gateway_id.name", "index")
    def _compute_label(self):
        for port in self:
            port.label = _("Port %s", port.index + 1)
            port.name = f"{port.gateway_id.name} · {port.label}"

    @api.depends("person_ids", "person_ids.analog_number", "person_ids.analog_ext_id",
                 "device_number")
    def _compute_person(self):
        for port in self:
            person = port.sudo().person_ids[:1]
            port.person_id = person
            port.number = person.analog_number if person else False
            port.extension_id = person.analog_ext_id
            port.differs = (port.device_number or "") != (port.number or "")

    def _inverse_person(self):
        for port in self:
            current = self.env["pbx.telephony.person"].sudo().search([("fxs_port_id", "=", port.id)])
            if current and current != port.person_id:
                current.write({"fxs_port_id": False})
            if port.person_id and port.person_id.fxs_port_id != port:
                port.person_id.write({"fxs_port_id": port.id})

    def _search_person(self, operator, value):
        persons = self.env["pbx.telephony.person"].sudo().search(
            [("fxs_port_id", "!=", False), ("id" if isinstance(value, int) else "name", operator, value)]
            if value not in (False, None) else [("fxs_port_id", "!=", False)])
        ids = persons.mapped("fxs_port_id").ids
        if value in (False, None):
            return [("id", "not in" if operator == "=" else "in", ids)]
        return [("id", "in", ids)]

    # ------------------------------------------------------------------
    def _pbx_push(self, number, name=""):
        """Write ``number`` onto this port of the gateway ("" clears it).
        Never raises: the result goes to push_state / push_error."""
        self.ensure_one()
        vals = {"pushed_at": fields.Datetime.now()}
        try:
            self.env["pbx.telephony.pbx.api"]._pbx_call(
                "POST", "/pbx/gateways/port", timeout=90,
                payload={"gateway": self.gateway_id.key, "port": self.index,
                         "number": number or "", "name": name or ""})
            vals.update(push_state="ok", push_error=False, device_number=number or False,
                        device_name=name or False)
            _logger.info("pbx_telephony: %s -> %s", self.name, number or "(cleared)")
        except PbxPbxError as e:
            vals.update(push_state="error", push_error=str(e)[:250])
            _logger.warning("pbx_telephony: %s push failed: %s", self.name, e)
        self.sudo().write(vals)
        ok = vals["push_state"] == "ok"
        self.env["pbx.telephony.audit"]._pbx_log(
            "gateway", _("%(port)s: %(num)s", port=self.name, num=number or _("cleared")),
            extension=self.extension_id or None, pbx_result="ok" if ok else "error",
            pbx_message=None if ok else vals.get("push_error"))
        return ok

    def action_pbx_push(self):
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        failed = self.browse()
        for port in self:
            person = port.person_id
            if person and not (person.analog_ext_id and person.analog_ext_id.pbx_state == "synced"):
                port.sudo().write({"push_state": "error", "push_error": _(
                    "%s's analog extension is not on FreePBX yet: Push the Phone User first.",
                    person.name)})
                failed |= port
                continue
            if not port._pbx_push(person.analog_number if person else "", person.name if person else ""):
                failed |= port
        if failed:
            return {"type": "ir.actions.client", "tag": "display_notification", "params": {
                "type": "warning", "sticky": True, "title": _("Gateway"),
                "message": "\n".join(f"{p.name}: {p.push_error}" for p in failed)}}
        return True

    def action_pbx_release(self):
        """Take the person off the port (the port is cleared on the gateway)."""
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        for port in self.filtered("person_id"):
            port.person_id.write({"fxs_port_id": False})
        return True
