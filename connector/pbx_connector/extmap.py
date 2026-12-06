# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Map any PBX endpoint to the desk extension Odoo knows the user by.

  99<ext> / 99<ext><n>  Odoo browser phones   -> <ext>
  3xx                   Matrix analog desk     -> 3xx - analog_offset (301 -> 101)
                        (only while analog_ext_regex / analog_offset are set)
  anything else         unchanged
"""


def desk_extension(ext, cfg):
    ext = (ext or "").strip()
    if not ext:
        return ""
    m = cfg.rx("browser_ext_regex").match(ext)
    if m:
        return m.group(1)
    # analog mapping only while the Matrix exists; with FXS gateways each
    # analog port is its own FreePBX extension: set analog_ext_regex empty
    if cfg.analog_ext_regex and cfg.analog_offset and cfg.rx("analog_ext_regex").match(ext):
        try:
            return str(int(ext) - int(cfg.analog_offset))
        except ValueError:
            return ext
    return ext


def national_digits(e164, country_code=""):
    """'+<cc><number>' -> '<number>' when it starts with ``country_code``, else
    the digits unchanged."""
    digits = "".join(ch for ch in (e164 or "") if ch.isdigit())
    if country_code and digits.startswith(country_code):
        return digits[len(country_code):]
    return digits


def dial_digits(e164, country_code=""):
    """Digits to dial through the trunk: '0' + national number for a number in
    ``country_code``, else '00' + the international number."""
    digits = "".join(ch for ch in (e164 or "") if ch.isdigit())
    if country_code and digits.startswith(country_code):
        return "0" + digits[len(country_code):]
    return "00" + digits if digits else ""


def format_cid(e164, fmt, country_code=""):
    digits = "".join(ch for ch in (e164 or "") if ch.isdigit())
    if not digits:
        return ""
    if fmt == "e164":
        return "+" + digits
    if fmt == "national":
        return "0" + national_digits(e164, country_code)
    return digits  # e164_noplus: the number with country code, no "+"
