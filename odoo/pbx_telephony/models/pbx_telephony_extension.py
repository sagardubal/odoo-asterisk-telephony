# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""PBX extensions, managed in Odoo and pushed to FreePBX.

Odoo is the master (decision 2 Oct 2026): numbers are assigned by hand, a
manager creates / renames / resets / disables an extension here and the
connector applies it on FreePBX (POST /pbx/extensions). The FreePBX GUI is
for special cases only; "Sync from FreePBX" pulls what is there and shows
drift (on one side only, different name, password or contact limit).

Pushing: business changes put the record in "Changes to push". Wizards
(add user, password reset, leaver) push at once; everything else goes out
with the "Push to FreePBX" button or the cron (every 5 minutes), in ONE
connector request per run, so FreePBX reloads once.

``res.users.pbx_extension`` stays the user's primary (desk) extension:
routing and CDR attribution rely on it. Linking a desk/softphone
extension to a user sets it; linking a browser extension fills the user's
VOIP tab (login, password, PBX).

Secrets: ``secret`` is readable by Telephony managers only, never in a
list, never tracked, never in the change log. "Show password" logs who
looked.
"""

import difflib
import re
import secrets
import string

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .pbx_telephony_pbx_api import PbxPbxError

KINDS = [
    ("desk", "Desk phone (PJSIP)"),
    ("softphone", "Softphone / Linphone (PJSIP)"),
    ("browser", "Odoo browser phone (WebRTC)"),
    ("analog", "Analog port (Matrix)"),
    ("fxs", "Analog on FreePBX (FXS gateway, PJSIP)"),
    ("virtual", "Virtual (voicemail, queue...)"),
]
# extension kind -> connector "kind"; the others are not FreePBX extensions
PBX_KINDS = {"desk": "pjsip", "softphone": "pjsip", "browser": "webrtc", "fxs": "pjsip"}
# extension kind -> phone device kind (pbx.telephony.device)
DEVICE_KINDS = {"desk": "desk", "softphone": "app", "browser": "browser", "analog": "analog",
                "fxs": "fxs"}
PBX_STATES = [
    ("draft", "Not on FreePBX yet"),
    ("synced", "In sync"),
    ("pending", "Changes to push"),
    ("error", "Push failed"),
    ("unmanaged", "Not a FreePBX extension"),
]
# fields whose change must reach FreePBX
PBX_FIELDS = ("name", "max_contacts", "pbx_enabled", "secret", "cid_number")
# business fields written to the change log (secret: "changed" only)
AUDIT_FIELDS = ("number", "name", "category_id", "kind", "user_id", "person_name",
                "person_email", "person_mobile", "max_contacts", "pbx_enabled", "notes",
                "active", "cid_number")
NAME_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,&()'/_+-]{0,49}$")


def new_secret(length=20):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _norm_name(name):
    name = re.sub(r"\(odoo\)", "", name or "", flags=re.IGNORECASE)
    return " ".join(re.sub(r"[^a-z0-9& ]", " ", name.lower()).split())


class PbxTelephonyExtensionCategory(models.Model):
    _name = "pbx.telephony.extension.category"
    _description = "Extension Category"
    _inherit = ["mail.thread"]
    _order = "sequence, name"

    name = fields.Char(required=True, translate=True, tracking=True)
    sequence = fields.Integer(default=10)
    description = fields.Char(tracking=True)
    # the letter printed after these numbers in the Phone
    # Directory instead of the slot letter, e.g. "M" for ONU (MikroTik) lines
    directory_letter = fields.Char(
        "Directory letter", size=2, tracking=True,
        help="Printed after these extensions in the Phone Directory (and in its legend, with the "
        "category name), instead of A / V / L / O. Empty = the usual letter.")
    active = fields.Boolean(default=True, tracking=True)
    extension_count = fields.Integer(compute="_compute_extension_count")

    _sql_constraints = [("name_uniq", "unique(name)", "This category already exists.")]

    def _compute_extension_count(self):
        data = self.env["pbx.telephony.extension"]._read_group(
            [("category_id", "in", self.ids)], ["category_id"], ["__count"])
        counts = {cat.id: count for cat, count in data}
        for cat in self:
            cat.extension_count = counts.get(cat.id, 0)


class PbxTelephonyExtension(models.Model):
    _name = "pbx.telephony.extension"
    _description = "PBX Extension"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "category_id, number"
    _rec_names_search = ["number", "name", "person_name"]

    number = fields.Char(required=True, index=True, tracking=True, copy=False,
                         help="Assigned by hand: digits only, e.g. 139, 99139, 490.")
    name = fields.Char("Name", required=True, tracking=True,
                       help="The name FreePBX shows (caller name on internal calls).")
    category_id = fields.Many2one("pbx.telephony.extension.category", "Category",
                                  tracking=True, index=True)
    kind = fields.Selection(KINDS, "Type", required=True, default="desk", tracking=True)
    user_id = fields.Many2one(
        "res.users", "Odoo User", tracking=True, index="btree_not_null",
        domain=[("share", "=", False)],
        help="For one-person desks. Desk/softphone: becomes the user's PBX Extension. "
        "Browser: fills the user's browser phone login. Shared desks: leave empty.")
    person_name = fields.Char("Person", tracking=True,
                              help="Someone without an Odoo login who uses this extension.")
    person_email = fields.Char("Email", tracking=True)
    person_mobile = fields.Char("Mobile", tracking=True)
    assigned_to = fields.Char(compute="_compute_assigned_to")
    device_ids = fields.One2many("pbx.telephony.device", "extension_id", "Devices",
                                 context={"active_test": False})
    max_contacts = fields.Integer("Devices at once", default=3, tracking=True,
                                  help="How many phones may register on this extension "
                                  "at the same time (FreePBX max_contacts).")
    secret = fields.Char(copy=False, groups="pbx_telephony.group_manager",
                         help="SIP password. Never shown in lists; use Show password.")
    secret_dirty = fields.Boolean(copy=False, readonly=True,
                                  help="The password changed in Odoo and is not on FreePBX yet.")
    pbx_enabled = fields.Boolean("Enabled", default=True, tracking=True,
                                 help="Off = disabled on FreePBX: the number stays reserved, "
                                 "but no phone can register or call with it.")
    pbx_state = fields.Selection(PBX_STATES, "FreePBX", default="draft", readonly=True,
                                 tracking=True, copy=False, index=True)
    pbx_error = fields.Char("Last Error", readonly=True, copy=False)
    on_pbx = fields.Boolean("On FreePBX", readonly=True, copy=False)
    pbx_disabled = fields.Boolean("Disabled on FreePBX", readonly=True, copy=False)
    pbx_name = fields.Char("Name on FreePBX", readonly=True, copy=False)
    pbx_webrtc = fields.Boolean("WebRTC on FreePBX", readonly=True, copy=False)
    pbx_max_contacts = fields.Integer("Devices at once on FreePBX", readonly=True, copy=False)
    pbx_synced_at = fields.Datetime("Last Sync", readonly=True, copy=False)
    # an Odoo phone (browser) presents its person's desk number
    # internally; set by the Phone User, pushed as the connector's cid_number
    cid_number = fields.Char(
        "Shows as", readonly=True, copy=False,
        help="Internal caller ID number of this Odoo phone: its Phone User's VoIP (desk) "
        "number. Empty = its own number.")
    pbx_cid_number = fields.Char("Shows as on FreePBX", readonly=True, copy=False)
    drift = fields.Char("Differences", readonly=True, copy=False,
                        help="What differs from FreePBX at the last sync.")
    has_drift = fields.Boolean("Differs from FreePBX", readonly=True, copy=False, index=True)
    online_status = fields.Selection(
        [("online", "Online"), ("offline", "Offline"), ("unknown", "Unknown")],
        "Phone status", compute="_compute_online")
    online_contacts = fields.Integer("Registered devices", compute="_compute_online")
    online_user_agent = fields.Char("Phone app", compute="_compute_online")
    token_ids = fields.One2many("pbx.telephony.provision.token", "extension_id",
                                "Linphone setup links")
    notes = fields.Text(tracking=True)
    active = fields.Boolean(default=True, tracking=True)

    _sql_constraints = [("number_uniq", "unique(number)", "This extension number is already used.")]

    # ------------------------------------------------------------------
    @api.depends("user_id", "person_name")
    def _compute_assigned_to(self):
        for ext in self:
            ext.assigned_to = ext.user_id.name or ext.person_name or ""

    @api.depends("number")
    @api.depends_context("uid")
    def _compute_online(self):
        snap = self.env["pbx.telephony.pbx.snapshot"].sudo().search([("kind", "=", "status")], limit=1)
        data = snap._pbx_as_dict() if snap else {"ok": False, "data": {}}
        endpoints = {e.get("number"): e for e in (data.get("data") or {}).get("endpoints", [])}
        for ext in self:
            if not data.get("ok") or ext.kind not in PBX_KINDS:
                ext.online_status, ext.online_contacts, ext.online_user_agent = "unknown", 0, False
                continue
            ep = endpoints.get(ext.number) or {}
            ext.online_status = "online" if ep.get("online") else "offline"
            ext.online_contacts = ep.get("contacts") or 0
            ext.online_user_agent = ", ".join(ep.get("user_agents") or []) or False

    @api.constrains("number")
    def _check_number(self):
        for ext in self:
            if not re.match(r"^\d{2,8}$", ext.number or ""):
                raise ValidationError(_("Extension numbers are 2 to 8 digits."))

    @api.constrains("name", "kind")
    def _check_name(self):
        for ext in self:
            if ext.kind in PBX_KINDS and not NAME_RX.match(ext.name or ""):
                raise ValidationError(_(
                    "%s: FreePBX names may use letters, digits, spaces and . , & ( ) ' / _ + - "
                    "(at most 50 characters).", ext.name))

    @api.constrains("max_contacts")
    def _check_max_contacts(self):
        for ext in self:
            if not 1 <= ext.max_contacts <= 10:
                raise ValidationError(_("Devices at once must be between 1 and 10."))

    @api.onchange("kind")
    def _onchange_kind(self):
        if self.kind == "browser" and self.max_contacts == 3:
            self.max_contacts = 1

    @api.onchange("user_id")
    def _onchange_user_id(self):
        if self.user_id and not self.name:
            self.name = self.user_id.name + (" (Odoo)" if self.kind == "browser" else "")

    @api.depends("number", "name")
    def _compute_display_name(self):
        for ext in self:
            ext.display_name = f"{ext.number} {ext.name or ''}".strip()

    # ------------------------------------------------------------------
    # create / write: PBX state, user link, devices, change log
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            kind = vals.get("kind", "desk")
            if kind not in PBX_KINDS:
                vals["pbx_state"] = "unmanaged"
            if vals.get("secret") and not self.env.context.get("pbx_from_pbx"):
                vals["secret_dirty"] = True
        exts = super().create(vals_list)
        exts._pbx_link_devices()
        if not self.env.context.get("pbx_no_user_sync"):
            for ext in exts.filtered("user_id"):
                ext._pbx_sync_user(ext.user_id)
        Audit = self.env["pbx.telephony.audit"]
        if not self.env.context.get("pbx_from_pbx"):
            for ext in exts:
                Audit._pbx_log("create", _("Extension %(number)s %(name)s created",
                                            number=ext.number, name=ext.name), extension=ext,
                                user=ext.user_id)
        return exts

    def write(self, vals):
        from_pbx = self.env.context.get("pbx_from_pbx")
        if not from_pbx:
            if "number" in vals and any(e.on_pbx and e.number != vals["number"] for e in self):
                raise UserError(_(
                    "The number of an extension that exists on FreePBX cannot change. "
                    "Create a new extension and disable or delete this one."))
            if "kind" in vals:
                new = PBX_KINDS.get(vals["kind"])
                if any(e.on_pbx and PBX_KINDS.get(e.kind) != new for e in self):
                    raise UserError(_(
                        "A FreePBX extension cannot change between desk/softphone and browser "
                        "(WebRTC). Create a new extension instead."))
        tracked = [f for f in AUDIT_FIELDS if f in vals]
        old = {ext.id: {f: ext[f] for f in tracked} for ext in self} if tracked else {}
        old_users = {ext.id: ext.user_id for ext in self} if "user_id" in vals else {}
        if "secret" in vals and not from_pbx:
            vals = dict(vals, secret_dirty=bool(vals["secret"]))
        res = super().write(vals)
        if "kind" in vals:
            for ext in self:
                if ext.kind not in PBX_KINDS:
                    ext.pbx_state = "unmanaged"
                elif ext.pbx_state == "unmanaged":
                    ext.pbx_state = "pending" if ext.on_pbx else "draft"
        if not from_pbx and any(f in vals for f in PBX_FIELDS):
            for ext in self.filtered(lambda e: e.kind in PBX_KINDS and e.on_pbx):
                if ext.pbx_state != "pending":
                    ext.pbx_state = "pending"
        if "number" in vals:
            self._pbx_link_devices()
        if old_users and not self.env.context.get("pbx_no_user_sync"):
            for ext in self:
                if old_users[ext.id] != ext.user_id:
                    ext._pbx_unsync_user(old_users[ext.id])
                    if ext.user_id:
                        ext._pbx_sync_user(ext.user_id)
        if old:
            self._pbx_audit_changes(old, tracked)
        if "secret" in vals and not from_pbx:
            for ext in self:
                self.env["pbx.telephony.audit"]._pbx_log(
                    "password", _("Password of %s changed", ext.number), extension=ext)
        return res

    def _pbx_audit_changes(self, old, tracked):
        Audit = self.env["pbx.telephony.audit"]
        for ext in self:
            for fname in tracked:
                before, after = old[ext.id][fname], ext[fname]
                if before == after:
                    continue
                Audit._pbx_log(
                    "update", _("%(field)s changed", field=self._fields[fname].string),
                    extension=ext, field=fname,
                    old=Audit._pbx_value(before), new=Audit._pbx_value(after))

    def _pbx_link_devices(self):
        Device = self.env["pbx.telephony.device"].sudo().with_context(active_test=False)
        for ext in self:
            devices = Device.search([("extension", "=", ext.number),
                                     ("extension_id", "!=", ext.id)])
            if devices:
                devices.extension_id = ext

    def _pbx_sync_user(self, user):
        """Linking a user: desk/softphone -> PBX Extension; browser -> VOIP tab."""
        self.ensure_one()
        user = user.sudo()
        if self.kind in ("desk", "softphone"):
            if user.pbx_extension != self.number:
                user.pbx_extension = self.number
        elif self.kind == "browser":
            vals = {}
            if user.voip_username != self.number:
                vals["voip_username"] = self.number
            secret = self.sudo().secret
            if secret and user.voip_password != secret:
                vals["voip_password"] = secret
            if not user.voip_pbx_id:
                pbx = self.env["voip.pbx"].sudo().search([("mode", "=", "prod")], limit=1) or \
                    self.env["voip.pbx"].sudo().search([], limit=1)
                if pbx:
                    vals["voip_pbx_id"] = pbx.id
            if vals:
                user.write(vals)

    def _pbx_unsync_user(self, user):
        """The extension no longer belongs to ``user``: clear what pointed here."""
        self.ensure_one()
        if not user:
            return
        user = user.sudo()
        if self.kind in ("desk", "softphone") and user.pbx_extension == self.number:
            user.pbx_extension = False
        elif self.kind == "browser" and user.voip_username == self.number:
            user.write({"voip_username": False, "voip_password": False})

    # ------------------------------------------------------------------
    # pushing to FreePBX
    # ------------------------------------------------------------------
    def _pbx_actions(self):
        """Connector actions for these records: [(ext, action dict)]."""
        out = []
        for ext in self:
            su = ext.sudo()
            if ext.kind not in PBX_KINDS:
                continue
            if not ext.on_pbx:
                if not ext.pbx_enabled or not ext.active:
                    continue  # nothing to create
                if not su.secret:
                    su.with_context(pbx_from_pbx=True).secret = new_secret()
                action = {"action": "create", "number": ext.number, "name": ext.name,
                          "kind": PBX_KINDS[ext.kind], "secret": su.secret,
                          "max_contacts": ext.max_contacts}
                if ext.kind == "browser":
                    action["cid_number"] = ext.cid_number or ""
                out.append((ext, action))
                continue
            cid_differs = ext.kind == "browser" and (ext.cid_number or "") != (ext.pbx_cid_number or "")
            if ext.name != ext.pbx_name or ext.max_contacts != ext.pbx_max_contacts or cid_differs:
                action = {"action": "update", "number": ext.number, "name": ext.name,
                          "max_contacts": ext.max_contacts}
                if ext.kind == "browser":
                    action["cid_number"] = ext.cid_number or ""
                out.append((ext, action))
            if not ext.pbx_enabled or not ext.active:
                if not ext.pbx_disabled:
                    out.append((ext, {"action": "disable", "number": ext.number}))
            elif ext.pbx_disabled or ext.secret_dirty:
                if not su.secret:
                    su.with_context(pbx_from_pbx=True).secret = new_secret()
                out.append((ext, {"action": "enable" if ext.pbx_disabled else "set_password",
                                  "number": ext.number, "secret": su.secret}))
        return out

    def _pbx_push(self, raise_on_error=False):
        """Push pending changes in ONE connector request. Returns
        (ok count, [error strings])."""
        todo = self.filtered(lambda e: e.kind in PBX_KINDS
                             and e.pbx_state in ("draft", "pending", "error"))
        pairs = todo._pbx_actions()
        nothing = todo - self.browse([e.id for e, _a in pairs])
        nothing.filtered(lambda e: e.on_pbx).write({"pbx_state": "synced", "pbx_error": False})
        if not pairs:
            return 0, []
        Audit = self.env["pbx.telephony.audit"]
        try:
            results = self.env["pbx.telephony.pbx.api"]._pbx_apply([a for _e, a in pairs])
        except UserError as e:
            msg = str(e.args[0] if e.args else e)
            for ext in {e.id: e for e, _a in pairs}.values():
                ext.write({"pbx_state": "error", "pbx_error": msg[:250]})
                Audit._pbx_log("push", _("Push to FreePBX failed"), extension=ext,
                                pbx_result="error", pbx_message=msg)
            if raise_on_error:
                raise
            return 0, [msg]
        failed = {}
        done = {}
        for (ext, action), res in zip(pairs, results + [{}] * (len(pairs) - len(results))):
            ok = bool(res.get("ok"))
            # "note": the connector repaired something (e.g. 2 Oct 2026: quick
            # create made the device but not the user record; it was added)
            Audit._pbx_log("push", _("FreePBX: %s", action["action"]), extension=ext,
                            pbx_result="ok" if ok else "error",
                            pbx_message=res.get("error") or res.get("note")
                            or ("" if ok else _("no answer")))
            if not ok:
                failed.setdefault(ext.id, []).append(
                    f"{action['action']}: {res.get('error') or _('no answer')}")
                continue
            vals = done.setdefault(ext.id, {})
            if "cid_number" in action:
                if "cid_number" in res:
                    vals["pbx_cid_number"] = res["cid_number"] or False
                elif action["cid_number"]:
                    # an older connector ignores the caller ID
                    failed.setdefault(ext.id, []).append(_(
                        "caller ID %s not applied: the FreePBX connector is too old (update it, "
                        "then Push)", action["cid_number"]))
            if action["action"] == "create":
                vals.update(on_pbx=True, pbx_disabled=False, pbx_name=ext.name,
                            pbx_max_contacts=ext.max_contacts, secret_dirty=False,
                            pbx_webrtc=ext.kind == "browser")
            elif action["action"] == "update":
                vals.update(pbx_name=ext.name, pbx_max_contacts=ext.max_contacts)
            elif action["action"] == "disable":
                vals.update(pbx_disabled=True)
            elif action["action"] in ("enable", "set_password"):
                vals.update(pbx_disabled=False, secret_dirty=False)
        errors = []
        now = fields.Datetime.now()
        for ext in {e.id: e for e, _a in pairs}.values():
            vals = dict(done.get(ext.id, {}))
            if ext.id in failed:
                vals.update(pbx_state="error", pbx_error="; ".join(failed[ext.id])[:250])
                errors.append(f"{ext.number}: {vals['pbx_error']}")
            else:
                vals.update(pbx_state="synced", pbx_error=False, pbx_synced_at=now)
            ext.with_context(pbx_from_pbx=True).write(vals)
            if ext.id not in failed:
                ext._pbx_compute_drift_local()
                # the password may have been generated by this push: a linked
                # user's browser phone must get it too
                if ext.kind == "browser" and ext.user_id:
                    ext._pbx_sync_user(ext.user_id)
        if errors and raise_on_error:
            raise UserError(_("FreePBX refused: %s", "; ".join(errors)))
        return len(pairs) - sum(len(v) for v in failed.values()), errors

    def _pbx_compute_drift_local(self):
        """After a successful push Odoo and FreePBX agree on what we pushed."""
        for ext in self:
            if ext.has_drift and ext.pbx_name == ext.name and ext.pbx_max_contacts == ext.max_contacts:
                ext.with_context(pbx_from_pbx=True).write({"has_drift": False, "drift": False})

    def action_pbx_push(self):
        self._pbx_check_manager()
        ok, errors = self._pbx_push()
        if errors:
            return self._pbx_notify(_("FreePBX: %(ok)s change(s) applied, errors: %(errors)s",
                                       ok=ok, errors="; ".join(errors)), "danger", sticky=True)
        return self._pbx_notify(
            _("FreePBX: %s change(s) applied. FreePBX reloads in a few seconds.", ok)
            if ok else _("Nothing to push."), "success")

    @api.model
    def _cron_pbx_push_pending(self):
        pending = self.search([("pbx_state", "in", ["draft", "pending"]),
                               ("kind", "in", list(PBX_KINDS)), ("on_pbx", "=", True)])
        if pending:
            pending._pbx_push()

    def _pbx_pbx_delete(self):
        """Delete these extensions on FreePBX (leaver: number not kept)."""
        pairs = [(e, {"action": "delete", "number": e.number}) for e in self if e.on_pbx]
        if not pairs:
            return []
        results = self.env["pbx.telephony.pbx.api"]._pbx_apply([a for _e, a in pairs])
        errors = []
        for (ext, _a), res in zip(pairs, results + [{}] * (len(pairs) - len(results))):
            ok = bool(res.get("ok"))
            self.env["pbx.telephony.audit"]._pbx_log(
                "delete", _("Deleted on FreePBX"), extension=ext,
                pbx_result="ok" if ok else "error", pbx_message=res.get("error") or "")
            if ok:
                ext.with_context(pbx_from_pbx=True).write(
                    {"on_pbx": False, "pbx_disabled": False, "pbx_state": "draft",
                     "pbx_enabled": False, "pbx_error": False})
            else:
                errors.append(f"{ext.number}: {res.get('error') or _('no answer')}")
        return errors

    # ------------------------------------------------------------------
    # sync from FreePBX + drift
    # ------------------------------------------------------------------
    def action_pbx_sync_from_pbx(self):
        """Pull every PJSIP extension from FreePBX; create the missing ones,
        refresh the FreePBX columns and mark drift. Never pushes anything.
        A list-header button: Odoo passes the selected rows (or none); the
        sync always covers every extension, so they are ignored."""
        self = self.browse()
        self._pbx_check_manager()
        rows = self.env["pbx.telephony.pbx.api"]._pbx_list_extensions()
        pbx = {str(r.get("number")): r for r in rows if r.get("number")}
        Ext = self.with_context(active_test=False, pbx_from_pbx=True).sudo()
        existing = {e.number: e for e in Ext.search([])}
        now = fields.Datetime.now()
        created = drifted = 0
        for number, row in pbx.items():
            vals = {
                "on_pbx": True,
                "pbx_name": row.get("name") or "",
                "pbx_webrtc": bool(row.get("webrtc")),
                "pbx_max_contacts": int(row.get("max_contacts") or 1),
                "pbx_disabled": bool(row.get("disabled")),
                "pbx_synced_at": now,
            }
            ext = existing.get(number)
            if not ext:
                name = (row.get("name") or number)[:50]
                if not NAME_RX.match(name):
                    name = re.sub(r"[^A-Za-z0-9 .,&()'/_+-]", "", name).strip() or number
                ext = Ext.create(dict(
                    vals, number=number, name=name,
                    kind="browser" if row.get("webrtc") else "desk",
                    max_contacts=min(max(vals["pbx_max_contacts"], 1), 10),
                    secret=row.get("secret") or False, pbx_state="synced",
                    pbx_enabled=not row.get("disabled"),
                ))
                ext.with_context(pbx_from_pbx=True).write(
                    {"has_drift": True, "drift": _("Was only on FreePBX: check type, category and user")})
                self.env["pbx.telephony.audit"]._pbx_log(
                    "sync", _("Created from FreePBX"), extension=ext, pbx_result="ok")
                created += 1
                drifted += 1
                continue
            first_sync = not ext.pbx_synced_at and not ext.on_pbx
            secret = ext.secret
            if first_sync:
                # seeded from the users before the first sync: FreePBX's values
                # are the truth once, after that Odoo is the master
                if vals["pbx_webrtc"]:
                    kind = "browser"
                else:
                    kind = ext.kind if ext.kind in ("desk", "softphone") else "desk"
                vals.update(name=vals["pbx_name"] if NAME_RX.match(vals["pbx_name"] or "") else ext.name,
                            max_contacts=min(max(vals["pbx_max_contacts"], 1), 10), kind=kind)
            if row.get("secret") and (not secret or first_sync):
                vals["secret"] = row["secret"]
                secret = row["secret"]
            ext.write(vals)
            drift = ext._pbx_drift(row, secret)
            state = ext.pbx_state
            if state in ("draft", "unmanaged", "error") or (first_sync and state == "pending"):
                state = "synced" if ext.kind in PBX_KINDS else "unmanaged"
            ext.write({"drift": drift or False, "has_drift": bool(drift), "pbx_state": state,
                       "pbx_error": False if state == "synced" else ext.pbx_error})
            drifted += bool(drift)
        for number, ext in existing.items():
            if number in pbx or ext.kind not in PBX_KINDS:
                continue
            if ext.on_pbx or ext.active:
                ext.write({"on_pbx": False, "pbx_disabled": False, "pbx_synced_at": now,
                           "pbx_state": "draft",
                           "has_drift": bool(ext.active),
                           "drift": _("Not on FreePBX") if ext.active else False})
                drifted += bool(ext.active)
        self.env["pbx.telephony.audit"]._pbx_log(
            "sync", _("Sync from FreePBX: %(n)s extensions, %(new)s new, %(drift)s with differences",
                      n=len(pbx), new=created, drift=drifted), pbx_result="ok")
        action = self.env["ir.actions.act_window"]._for_xml_id("pbx_telephony.pbx_extension_action")
        action["context"] = {"search_default_drift": 1} if drifted else {}
        action["target"] = "main"
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Sync from FreePBX"),
                "message": _("%(n)s extensions on FreePBX, %(new)s new in Odoo, %(drift)s with "
                             "differences.", n=len(pbx), new=created, drift=drifted),
                "type": "warning" if drifted else "success",
                "sticky": bool(drifted),
                "next": action,
            },
        }

    def _pbx_drift(self, row, secret):
        self.ensure_one()
        diffs = []
        if (row.get("name") or "") != (self.name or ""):
            diffs.append(_("name on FreePBX: %s", row.get("name") or "-"))
        if int(row.get("max_contacts") or 1) != self.max_contacts:
            diffs.append(_("devices at once on FreePBX: %s", row.get("max_contacts")))
        if bool(row.get("webrtc")) != (self.kind == "browser"):
            diffs.append(_("WebRTC on FreePBX: %s", _("yes") if row.get("webrtc") else _("no")))
        if row.get("disabled") and self.pbx_enabled:
            diffs.append(_("disabled on FreePBX"))
        elif not row.get("disabled") and not self.pbx_enabled:
            diffs.append(_("enabled on FreePBX"))
        if row.get("secret") and secret and row["secret"] != secret and not self.secret_dirty:
            diffs.append(_("password differs"))
        return "; ".join(diffs)

    def action_pbx_take_pbx_values(self):
        """Drift: keep what FreePBX has (name, devices at once) instead of pushing."""
        self._pbx_check_manager()
        for ext in self.filtered("on_pbx"):
            vals = {"has_drift": False, "drift": False}
            if ext.pbx_name and NAME_RX.match(ext.pbx_name):
                vals["name"] = ext.pbx_name
            if ext.pbx_max_contacts:
                vals["max_contacts"] = min(max(ext.pbx_max_contacts, 1), 10)
            ext.with_context(pbx_from_pbx=True).write(vals)
            if ext.pbx_state == "pending" and not ext._pbx_actions():
                ext.with_context(pbx_from_pbx=True).pbx_state = "synced"
        return True

    @api.model
    def _pbx_safe_name(self, name, fallback):
        name = re.sub(r"[^A-Za-z0-9 .,&()'/_+-]", "", name or "").strip()[:50]
        return name if NAME_RX.match(name) else fallback

    @api.model
    def _pbx_seed_from_users(self):
        """Upgrade to one extension per user PBX Extension (desk)
        and browser login, without passwords, so the screen is not empty
        before the first Sync from FreePBX (which fills names, passwords and
        what else FreePBX has). Never changes the users."""
        Ext = self.sudo().with_context(active_test=False, pbx_no_user_sync=True,
                                       pbx_from_pbx=True, tracking_disable=True,
                                       mail_create_nolog=True)
        existing = set(Ext.search([]).mapped("number"))
        users = self.env["res.users"].sudo().with_context(active_test=False).search(
            [("share", "=", False)], order="id")
        wanted = {}
        for user in users:
            desk = (user.pbx_extension or "").strip()
            if re.match(r"^\d{2,8}$", desk):
                wanted.setdefault((desk, "desk"), []).append(user)
            login = (user.voip_username or "").strip()
            if re.match(r"^\d{2,8}$", login) and login != desk:
                wanted.setdefault((login, "browser"), []).append(user)
        created = Ext
        for (number, kind), owners in sorted(wanted.items()):
            if number in existing:
                continue
            existing.add(number)
            active = [u for u in owners if u.active]
            single = active[0] if len(active) == 1 else None
            if single:
                name = single.name + (" (Odoo)" if kind == "browser" else "")
            else:
                name = " & ".join(u.name.split()[0] for u in (active or owners) if u.name)
            created |= Ext.create({
                "number": number,
                "name": self._pbx_safe_name(name, number),
                "kind": kind,
                "user_id": single.id if single else False,
                "max_contacts": 1 if kind == "browser" else 3,
                "pbx_state": "draft",
                "notes": _("Created from the users on install. Run Sync "
                           "from FreePBX to fill in FreePBX's values."),
            })
        if created:
            self.env["pbx.telephony.audit"]._pbx_log(
                "sync", _("%s extensions created from users (upgrade)", len(created)))
        return created

    # ------------------------------------------------------------------
    # mapping to Odoo users
    # ------------------------------------------------------------------
    def _pbx_user_suggestion(self, users=None):
        """(user or empty, score 0-100, reason) for this extension."""
        self.ensure_one()
        Users = self.env["res.users"].sudo()
        users = users if users is not None else Users.search([("share", "=", False)])
        num = self.number
        explicit = users.filtered(lambda u: u.pbx_extension == num)
        if len(explicit) == 1:
            return explicit, 100, _("PBX Extension %s on the user", num)
        browser = users.filtered(lambda u: u.voip_username == num)
        if len(browser) == 1:
            return browser, 100, _("Browser phone login %s", num)
        owners = self.env["pbx.telephony.device"].sudo().search(
            [("extension", "=", num)]).mapped("user_id")
        if len(owners) == 1:
            return owners, 90, _("Phone device %s", num)
        name = _norm_name(self.pbx_name or self.name)
        if not name:
            return Users, 0, ""
        if "&" in name or " and " in f" {name} ":
            return Users, 0, _("Shared desk (several people): no single user")
        tokens = name.split()
        scored = []
        for user in users:
            utokens = _norm_name(user.name).split()
            if not utokens:
                continue
            if tokens == utokens:
                scored.append((95, user, _("Same name")))
            elif all(t in utokens for t in tokens):
                scored.append((80, user, _("'%(a)s' is part of '%(b)s'", a=self.pbx_name or self.name,
                                           b=user.name)))
            else:
                ratio = difflib.SequenceMatcher(None, name, " ".join(utokens)).ratio()
                if ratio >= 0.85:
                    scored.append((70, user, _("Similar name (%s %%)", int(ratio * 100))))
        if not scored:
            return Users, 0, ""
        best = max(s[0] for s in scored)
        top = [s for s in scored if s[0] == best]
        if len(top) > 1:
            return Users, 0, _("Ambiguous: %s", ", ".join(s[1].name for s in top[:4]))
        return top[0][1], top[0][0], top[0][2]

    def action_pbx_map_users(self):
        self._pbx_check_manager()
        exts = self or self.search([("user_id", "=", False), ("kind", "in", list(PBX_KINDS))])
        wizard = self.env["pbx.telephony.extension.map.wizard"].create({})
        wizard._pbx_fill(exts.filtered(lambda e: not e.user_id))
        return {
            "type": "ir.actions.act_window",
            "name": _("Map extensions to Odoo users"),
            "res_model": wizard._name,
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
        }

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def _pbx_check_manager(self):
        if not (self.env.su or self.env.user.has_group("pbx_telephony.group_manager")):
            raise AccessError(_("Only Telephony managers can do this."))

    def _pbx_notify(self, message, kind="info", sticky=False, next_action=None):
        params = {"title": _("Telephony"), "message": message, "type": kind, "sticky": sticky}
        if next_action:
            params["next"] = next_action
        return {"type": "ir.actions.client", "tag": "display_notification", "params": params}

    def action_pbx_show_password(self):
        """Show the SIP password in a notification (never stored elsewhere)
        and log who looked."""
        self.ensure_one()
        self._pbx_check_manager()
        secret = self.sudo().secret
        self.env["pbx.telephony.audit"]._pbx_log(
            "password_view", _("Password of %s shown", self.number), extension=self)
        if not secret:
            return self._pbx_notify(_("No password is stored for %s. Run Sync from FreePBX "
                                       "or reset the password.", self.number), "warning")
        return self._pbx_notify(
            _("SIP password of %(number)s: %(secret)s", number=self.number, secret=secret),
            "warning", sticky=True)

    def action_pbx_reset_password(self):
        """New secret -> FreePBX -> browser login of the user -> revoke QR
        links -> offer a new Linphone setup."""
        self.ensure_one()
        self._pbx_check_manager()
        if self.kind not in PBX_KINDS:
            raise UserError(_("Only FreePBX extensions have a password."))
        self.secret = new_secret()
        self.token_ids.filtered(lambda t: not t.revoked)._pbx_revoke(_("password reset"))
        if self.on_pbx:
            self._pbx_push(raise_on_error=True)
        if self.kind == "browser" and self.user_id:
            self._pbx_sync_user(self.user_id)
        self.env["pbx.telephony.audit"]._pbx_log(
            "password_reset", _("Password of %s reset", self.number), extension=self,
            user=self.user_id, pbx_result="ok" if self.on_pbx else None)
        if self.kind == "browser":
            return self._pbx_notify(_("New password set on FreePBX and in %s's Odoo phone. "
                                       "They press Ctrl+Shift+R once.", self.assigned_to or self.number),
                                     "success")
        return self.action_pbx_linphone_setup()

    def action_pbx_linphone_setup(self):
        self.ensure_one()
        self._pbx_check_manager()
        if self.kind not in ("desk", "softphone"):
            raise UserError(_("Linphone setup is for desk and softphone extensions."))
        if not self.sudo().secret:
            raise UserError(_("No password is stored for %s: run Sync from FreePBX or reset "
                              "the password first.", self.number))
        return self.env["pbx.telephony.provision.wizard"]._pbx_open(self)

    def action_pbx_add_device(self):
        self.ensure_one()
        return self.env["pbx.telephony.device.wizard"]._pbx_open(
            user=self.user_id, number=self.number, kind=DEVICE_KINDS.get(self.kind, "desk"))

    def action_pbx_leaver(self):
        self.ensure_one()
        return self.env["pbx.telephony.leaver.wizard"]._pbx_open(user=self.user_id, extensions=self)

    def action_pbx_view_tokens(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id("pbx_telephony.pbx_provision_token_action")
        action["domain"] = [("extension_id", "=", self.id)]
        return action

    # ------------------------------------------------------------------
    # phone board
    # ------------------------------------------------------------------
    @api.model
    def pbx_phone_board(self):
        """Data for the Phone Board client action (Dashboard & Phone Board
        group; managers have it too)."""
        if not (self.env.su or self.env.user.has_group("pbx_telephony.group_dashboard")):
            raise AccessError(_("The Phone Board needs the 'Telephony Dashboard & Phone Board' right."))
        snap = self.env["pbx.telephony.pbx.snapshot"]._pbx_get("status", max_age=10)
        data = snap["data"] or {}
        endpoints = {e.get("number"): e for e in data.get("endpoints", [])}
        calls = {}
        for call in data.get("calls", []):
            calls.setdefault(call.get("endpoint"), []).append(call)
        dnd = set(data.get("dnd") or [])
        peers = {c.get("peer") for cs in calls.values() for c in cs if c.get("peer")}
        names = self._pbx_names_for_numbers(peers)
        rows = []
        known = set()
        # read as superuser after the right check above: the Dashboard & Phone
        # Board group has no read access on extensions (managers only)
        for ext in self.sudo().search([("kind", "in", list(PBX_KINDS) + ["virtual"])]):
            known.add(ext.number)
            ep = endpoints.get(ext.number) or {}
            ext_calls = calls.get(ext.number) or []
            rows.append({
                "id": ext.id,
                "number": ext.number,
                "name": ext.name,
                "assigned_to": ext.assigned_to,
                "category": ext.category_id.name or _("No category"),
                "category_seq": ext.category_id.sequence if ext.category_id else 999,
                "kind": ext.kind,
                "enabled": ext.pbx_enabled,
                "online": bool(ep.get("online")) if snap["ok"] else None,
                "contacts": ep.get("contacts") or 0,
                "user_agents": ep.get("user_agents") or [],
                "rtt_ms": ep.get("rtt_ms"),
                "dnd": ext.number in dnd,
                "calls": [dict(c, peer_name=names.get(c.get("peer"), "")) for c in ext_calls],
            })
        unknown = sorted(n for n, e in endpoints.items() if n not in known and e.get("online"))
        return {
            "ok": snap["ok"],
            "error": snap["error"],
            "fetched_at": fields.Datetime.to_string(snap["fetched_at"]) if snap["fetched_at"] else False,
            "last_ok_at": fields.Datetime.to_string(snap["last_ok_at"]) if snap["last_ok_at"] else False,
            "pbx_time": data.get("time"),
            "extensions": rows,
            "unknown_online": unknown,
            "trunks": data.get("trunks") or [],
            "gsm": data.get("gsm") or {},
            # listen in (ChanSpy) from the board
            "can_listen": self.env.user.has_group("pbx_telephony.group_listen"),
            "listen_devices": self._pbx_listen_devices(),
        }

    @api.model
    def _pbx_listen_devices(self):
        """The current user's own phones a listen-in can ring: [{number, label}]."""
        person = self.env["pbx.telephony.person"].sudo().search(
            [("user_id", "=", self.env.uid)], limit=1)
        if not person:
            return []
        labels = {"odoo": _("Odoo phone"), "voip": _("Desk phone"), "analog": _("Desk phone"),
                  "linphone": _("Mobile app")}
        out = []
        for slot in ("odoo", "voip", "analog", "linphone"):
            number = person._pbx_slot_number(slot)
            if number and number not in [d["number"] for d in out]:
                out.append({"number": number, "label": f"{labels[slot]} {number}"})
        return out

    @api.model
    def pbx_phone_board_listen(self, channel, mode, device):
        """Ring ``device`` (one of my own phones) and connect it to the live
        call on ``channel``: listen (silent), whisper (only our agent hears)
        or join (everyone hears). Logged in the Change Log."""
        if not self.env.user.has_group("pbx_telephony.group_listen"):
            raise AccessError(_("Listening in needs the 'Listen in to live calls' right."))
        if mode not in ("listen", "whisper", "join"):
            raise UserError(_("Unknown listen-in mode."))
        if device not in [d["number"] for d in self._pbx_listen_devices()]:
            raise UserError(_("Choose one of your own phones to listen on."))
        ext_number = (channel or "").split("/", 1)[-1].split("-", 1)[0]
        ext = self.sudo().search([("number", "=", ext_number)], limit=1)
        who = ext.assigned_to or ext.name or ext_number
        try:
            self.env["pbx.telephony.pbx.api"]._pbx_call(
                "POST", "/pbx/spy", payload={"channel": channel, "listener": device, "mode": mode,
                                             "label": who}, timeout=15)
        except PbxPbxError as e:
            raise UserError(_("Could not start listening: %s", e)) from None
        self.env["pbx.telephony.audit"].sudo().create({
            "action": "listen",
            "summary": _("%(mode)s on %(who)s's call (%(ext)s), rang %(device)s",
                         mode={"listen": _("Listened"), "whisper": _("Whispered"),
                               "join": _("Joined")}[mode], who=who, ext=ext_number, device=device),
            "extension_id": ext.id or False,
            "number": ext_number,
        })
        return True

    @api.model
    def _pbx_names_for_numbers(self, numbers):
        """Display names for call peers: extensions first, then contacts."""
        out = {}
        numbers = {n for n in numbers if n}
        if not numbers:
            return out
        for ext in self.sudo().search([("number", "in", list(numbers))]):
            out[ext.number] = ext.assigned_to or ext.name
        Partner = self.env["res.partner"].sudo()
        for num in numbers - set(out):
            partner = Partner._pbx_find_by_phone(num) if len(num) >= 8 else Partner
            if partner:
                out[num] = partner.display_name
        return out


class PbxTelephonyAudit(models.Model):
    """Who changed what on telephony, and what FreePBX said. Never holds a
    password (values of secret fields are never passed in)."""

    _name = "pbx.telephony.audit"
    _description = "Telephony Change Log"
    _order = "date desc, id desc"
    _rec_name = "summary"

    date = fields.Datetime(default=fields.Datetime.now, required=True, readonly=True, index=True)
    user_id = fields.Many2one("res.users", "Who", default=lambda self: self.env.uid, readonly=True)
    action = fields.Selection(
        [
            ("create", "Created"),
            ("update", "Changed"),
            ("password", "Password changed"),
            ("password_reset", "Password reset"),
            ("password_view", "Password shown"),
            ("push", "Pushed to FreePBX"),
            ("delete", "Deleted on FreePBX"),
            ("sync", "Sync from FreePBX"),
            ("map", "Mapped to user"),
            ("add_user", "New user"),
            ("device", "Device"),
            ("provision", "Linphone setup"),
            ("leaver", "Leaver"),
            ("gateway", "Analog gateway port"),
            ("listen", "Listened in to a call"),
        ],
        required=True, readonly=True, index=True,
    )
    summary = fields.Char(required=True, readonly=True)
    extension_id = fields.Many2one("pbx.telephony.extension", "Extension", readonly=True,
                                   index="btree_not_null", ondelete="set null")
    number = fields.Char(readonly=True, index=True)
    target_user_id = fields.Many2one("res.users", "Concerns User", readonly=True, ondelete="set null")
    field_name = fields.Char("Field", readonly=True)
    old_value = fields.Char("Before", readonly=True)
    new_value = fields.Char("After", readonly=True)
    pbx_result = fields.Selection([("ok", "OK"), ("error", "Error")], "FreePBX", readonly=True)
    pbx_message = fields.Char("FreePBX said", readonly=True)

    # belt and braces: "secret=..." / "password: ..." never reach the log
    _SECRET_RX = re.compile(r"(?i)((?:secret|passw(?:or)?d|passwd|token)\s*[:=]\s*)(\S+)")

    @api.model
    def _pbx_scrub(self, text):
        if not text:
            return text
        return self._SECRET_RX.sub(r"\1***", str(text))[:250]

    @api.model
    def _pbx_value(self, value):
        if isinstance(value, models.BaseModel):
            return ", ".join(value.mapped("display_name")) or ""
        if value is False or value is None:
            return ""
        return str(value)

    @api.model
    def _pbx_log(self, action, summary, extension=None, user=None, field=None, old=None,
                  new=None, pbx_result=None, pbx_message=None):
        scrub = self._pbx_scrub
        return self.sudo().create({
            "action": action,
            "summary": scrub(summary),
            "extension_id": extension.id if extension else False,
            "number": extension.number if extension else False,
            "target_user_id": (user or (extension.user_id if extension else self.env["res.users"])).id
            or False,
            "field_name": field or False,
            "old_value": scrub(old) or False,
            "new_value": scrub(new) or False,
            "pbx_result": pbx_result or False,
            "pbx_message": scrub(pbx_message) or False,
        })
