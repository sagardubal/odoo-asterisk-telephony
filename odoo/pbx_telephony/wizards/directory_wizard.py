# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Number directory PDF: one A4 page with everyone's number,
by department, plus the company lines. Departments are picked in the dialog
(empty = all).

always one page (own paper format, small
margins), company logo on top, a colour per department, and two boxes at
the bottom: "How to dial" and the Pantry & Reception request codes. Both
lists are edited in the dialog ("label | value" per line) and remembered
for the next print (ir.config_parameter).

Same release, second round: a letter after each number
says what kind of phone it is (A analog desk, V VoIP / IP phone, L mobile
app, O Odoo phone); departments in a set order (CxO, Administration,
ACCOUNT, then A-Z); shared desks printed only here ("Mia Sample |
Noah Sample" = Mia is reached on Noah's desk); company lines can
be left out (DID "Show in Phone Directory", e.g. the GSM SIM)."""

from odoo import _, api, fields, models

# the number printed for a person, when no primary phone is set
SLOT_ORDER = ("voip", "analog", "linphone", "odoo")

# letter printed after each number: what kind of phone it rings
SLOT_LETTER = {"analog": "A", "voip": "V", "linphone": "L", "odoo": "O"}
SLOT_LEGEND = (("A", "Analog desk phone"), ("V", "VoIP / IP phone"),
               ("L", "Mobile app (Linphone)"), ("O", "Odoo browser phone"))

# department heading colours, in turn
PALETTE = ("#C62828", "#1565C0", "#2E7D32", "#EF6C00", "#6A1B9A", "#00838F",
           "#AD1457", "#4E342E", "#283593", "#558B2F", "#D84315", "#37474F")

RULES_PARAM = "pbx_telephony.directory_rules"
REQUESTS_PARAM = "pbx_telephony.directory_requests"
ORDER_PARAM = "pbx_telephony.directory_order"
SHARED_PARAM = "pbx_telephony.directory_shared"
DEFAULT_ORDER = """CxO
Administration
ACCOUNT"""
DEFAULT_SHARED = """Mia Sample | Noah Sample
Olga Sample | Paul Sample
Quinn Sample | Rosa Sample
Sam Sample | Tara Sample"""
DEFAULT_RULES = """Colleague | Dial the number in this list
Mobile | Dial the 10-digit number
Landline | 0 + STD code + number
Through the GSM SIM | 8 + number
Conference room | 800
Numbers 98xxx / 99xxx | Linphone app / Odoo browser phone"""
DEFAULT_REQUESTS = """511 | Tea
512 | Coffee
513 | Black coffee
514 | Water
515 | Clean-up needed
517 | Visitor expected - send them in
518 | Courier / parcel to collect"""


def _pairs(text):
    """'a | b' lines -> [(a, b)]; a line without '|' is (line, '')."""
    out = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        left, _sep, right = line.partition("|")
        out.append((left.strip(), right.strip()))
    return out


class PbxDirectoryWizard(models.TransientModel):
    _name = "pbx.telephony.directory.wizard"
    _description = "Number Directory"

    title = fields.Char(default=lambda self: _("%s - Phone Directory", self.env.company.name),
                        required=True)
    subtitle = fields.Char(default=lambda self: _(
        "Dial the number from any office phone (desk, Odoo, Linphone, analog)."))
    department_ids = fields.Many2many(
        "hr.department", string="Departments",
        help="Empty = every department. People without a department are listed under 'Other' "
        "when 'Include people without a department' is on.")
    # off by default: no "Other" block on the printout
    include_no_department = fields.Boolean("Include people without a department", default=False)
    include_lines = fields.Boolean("Company lines and rooms", default=True,
                                   help="Active DIDs, conference rooms and chat groups.")
    columns = fields.Selection([("2", "2"), ("3", "3")], default="3", required=True)
    footer = fields.Char(default=lambda self: _(
        "Questions or a wrong number: IT. Internal use only - please do not share outside the company."))
    show_logo = fields.Boolean("Company logo", default=True)
    rules = fields.Text(
        "How to dial", default=lambda self: self._pbx_param(RULES_PARAM, DEFAULT_RULES),
        help="One rule per line: label | how. Empty = no box. Remembered for the next print.")
    rules_title = fields.Char(default=lambda self: _("How to dial"))
    requests = fields.Text(
        "Request codes", default=lambda self: self._pbx_param(REQUESTS_PARAM, DEFAULT_REQUESTS),
        help="One code per line: code | message (the staff board dial codes). Empty = no box. "
        "Remembered for the next print.")
    requests_title = fields.Char(default=lambda self: _("Pantry & Reception - dial the code"))
    department_order = fields.Text(
        "Department order", default=lambda self: self._pbx_param(ORDER_PARAM, DEFAULT_ORDER),
        help="One department name per line, printed first in this order; the rest follow A-Z. "
        "Remembered for the next print.")
    shared_desks = fields.Text(
        "Shared desks", default=lambda self: self._pbx_param(SHARED_PARAM, DEFAULT_SHARED),
        help="Only on this printout: 'person | colleague' = the person is listed with the "
        "colleague's desk number. Remembered for the next print.")
    show_phone_type = fields.Boolean("Phone type letter", default=True,
                                     help="A / V / L / O after each number, with a legend.")

    @api.model
    def _pbx_param(self, key, default):
        # get_param answers False for a key that was never set
        value = self.env["ir.config_parameter"].sudo().get_param(key)
        return default if value in (None, False) else value

    def _pbx_rules(self):
        self.ensure_one()
        return _pairs(self.rules)

    def _pbx_requests(self, per_col=None):
        """Request codes in columns of ``per_col`` rows (default: two even
        columns)."""
        self.ensure_one()
        rows = _pairs(self.requests)
        per_col = per_col or max(1, -(-len(rows) // 2))
        return [rows[i:i + per_col] for i in range(0, len(rows), per_col)]

    @api.model
    def _pbx_number(self, person):
        """The number people should dial for ``person``: the primary phone's,
        else desk, analog, Linphone, Odoo phone."""
        return self._pbx_number_slot(person)[0]

    @api.model
    def _pbx_number_slot(self, person):
        """(number, slot) of :meth:`_pbx_number`; ("", "") when none."""
        slots = ([person.primary_slot] if person.primary_slot else []) + list(SLOT_ORDER)
        for slot in slots:
            number = person._pbx_slot_number(slot)
            if number:
                return number, slot
        return "", ""

    def _pbx_letter(self, slot, number=""):
        """A / V / L / O for the slot, or the extension category's own
        directory letter (e.g. M for ONU lines)."""
        self.ensure_one()
        if not self.show_phone_type:
            return ""
        own = self._pbx_category_letters().get((number or "").strip())
        return own or SLOT_LETTER.get(slot, "")

    def _pbx_category_letters(self):
        """{number: letter} from extension categories with a directory letter."""
        cache = self.env.context.get("pbx_dir_letters")
        if cache is not None:
            return cache
        exts = self.env["pbx.telephony.extension"].sudo().search(
            [("category_id.directory_letter", "!=", False)])
        return {e.number: e.category_id.directory_letter.strip() for e in exts}

    def _pbx_legend(self):
        self.ensure_one()
        if not self.show_phone_type:
            return []
        cats = self.env["pbx.telephony.extension.category"].sudo().search(
            [("directory_letter", "!=", False)], order="sequence, name")
        extra = [(c.directory_letter.strip(), c.name) for c in cats
                 if c.directory_letter.strip() not in dict(SLOT_LEGEND)]
        return list(SLOT_LEGEND) + extra

    def _pbx_dept_rank(self, name):
        """Departments named in department_order first (in that order, case
        does not matter), the rest A-Z after them."""
        self.ensure_one()
        order = [line.strip().lower() for line in (self.department_order or "").splitlines()
                 if line.strip()]
        key = (name or "").strip().lower()
        return (order.index(key), "") if key in order else (len(order), key)

    def _pbx_sections(self):
        """[(department name, [(number, name, type letter)])] in department order."""
        self.ensure_one()
        domain = [("active", "=", True)]
        if self.department_ids and self.include_no_department:
            domain += ["|", ("department_id", "in", self.department_ids.ids),
                       ("department_id", "=", False)]
        elif self.department_ids:
            domain += [("department_id", "in", self.department_ids.ids)]
        elif not self.include_no_department:
            domain += [("department_id", "!=", False)]
        people = self.env["pbx.telephony.person"].sudo().search(domain)
        all_people = self.env["pbx.telephony.person"].sudo().search([("active", "=", True)])
        by_name = {p.name.strip().lower(): p for p in all_people if p.name}
        shared = {}
        for who, host in _pairs(self.shared_desks):
            host_rec = by_name.get(host.lower())
            if who and host_rec:
                shared[who.lower()] = host_rec
        by_dept = {}
        for person in people:
            host = shared.get((person.name or "").strip().lower())
            number, slot = self._pbx_number_slot(host or person)
            if not number:
                continue
            key = person.department_id
            by_dept.setdefault(key, []).append((number, person.name, self._pbx_letter(slot, number)))
        sections = []
        for dept in sorted((d for d in by_dept if d), key=lambda d: self._pbx_dept_rank(d.name)):
            sections.append((dept.name, sorted(by_dept[dept], key=lambda r: (len(r[0]), r[0], r[1]))))
        if self.env["hr.department"] in by_dept:
            sections.append((_("Other"), sorted(by_dept[self.env["hr.department"]],
                                                key=lambda r: (len(r[0]), r[0], r[1]))))
        return sections

    def _pbx_columns(self):
        """Sections filled column by column to an even height, in department
        order. A section that does not fit the rest of a column continues at
        the top of the next one ("Other (cont.)"), so one long department no
        longer makes one column twice as long as the others (12 Oct 2026)."""
        self.ensure_one()
        n = int(self.columns)
        sections = [(name, rows, PALETTE[k % len(PALETTE)])
                    for k, (name, rows) in enumerate(self._pbx_sections())]
        total = sum(len(rows) + 2 for _n, rows, _c in sections)
        base = -(-total // n)
        # try a few column heights, keep the layout whose longest column is shortest
        best = None
        for height in range(base, base + 12):
            cols = self._pbx_fill(sections, n, height)
            tallest = max(sum(len(r) + 2 for _l, r, _c in col) for col in cols)
            splits = sum(1 for col in cols for label, _r, _c in col if label not in
                         {name for name, _rows, _colour in sections})
            if best is None or (tallest, splits) < best[0]:
                best = ((tallest, splits), cols)
        return best[1]

    @api.model
    def _pbx_fill(self, sections, n, height):
        cols = [[] for _i in range(n)]
        col = used = 0
        for name, rows, colour in sections:
            label = name
            while rows:
                room = height - used - 2
                last = col == n - 1
                if len(rows) <= room or last:
                    take = len(rows)
                elif used and (len(rows) + 2 <= height or room < 4):
                    col, used = col + 1, 0  # move it whole (or start it) on the next column
                    continue
                else:
                    take = room
                chunk, rows = rows[:take], rows[take:]
                cols[col].append((label, chunk, colour))
                used += len(chunk) + 2
                label = _("%s (cont.)", name)
                if rows:
                    col, used = col + 1, 0
        return cols

    def _pbx_lines(self):
        self.ensure_one()
        if not self.include_lines:
            return []
        rows = [(d.name, d.number) for d in self.env["pbx.telephony.did"].sudo().search(
            [("state", "=", "active"), ("in_directory", "=", True)])]
        rows += [(c.name, c.number) for c in self.env["pbx.telephony.conference"].sudo().search([])]
        rows += [(g.name, g.number) for g in self.env["pbx.telephony.chat_group"].sudo().search([])]
        return rows

    def _pbx_line_rows(self, per_row=4):
        lines = self._pbx_lines()
        return [lines[i:i + per_row] for i in range(0, len(lines), per_row)]

    def action_print(self):
        self.ensure_one()
        params = self.env["ir.config_parameter"].sudo()
        # a blank is kept as " ": set_param("") would delete the key and
        # bring the default list back on the next print
        params.set_param(RULES_PARAM, self.rules or " ")
        params.set_param(REQUESTS_PARAM, self.requests or " ")
        params.set_param(ORDER_PARAM, self.department_order or " ")
        params.set_param(SHARED_PARAM, self.shared_desks or " ")
        # config=False: the page has its own header, no company layout needed
        return self.env.ref("pbx_telephony.action_report_pbx_directory").report_action(
            self, config=False)
