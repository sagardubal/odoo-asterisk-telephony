# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Phone number normalisation to E.164.

One helper, used everywhere a number is stored or compared (DIDs, affinity
keys, partner lookup keys, routing requests from FreePBX), so that national
and international spellings of one number map to the same key. The country
calling code that national numbers belong to is configurable: system
parameter ``pbx_telephony.default_country_code`` (digits, e.g. ``91``); when
empty, the phone code of the current company's country is used.

Deliberately dependency free (no ``phonenumbers``): the routing endpoint
calls it on every inbound call.
"""

import re

_NON_DIGITS = re.compile(r"\D")
# Anything shorter is an internal extension / short code, never a customer.
MIN_EXTERNAL_DIGITS = 8
_ANONYMOUS = {"anonymous", "unknown", "private", "restricted", "unavailable"}


E164 = re.compile(r"^\+[1-9]\d{7,14}$")


def is_e164(number):
    return bool(E164.match(number or ""))


def default_country_code(env):
    """Country calling code (digits) for national numbers: the system parameter
    ``pbx_telephony.default_country_code``, else the company country's phone
    code, else ``""``."""
    code = re.sub(r"\D", "", env["ir.config_parameter"].sudo().get_param(
        "pbx_telephony.default_country_code") or "")
    if not code:
        code = str(env.company.sudo().country_id.phone_code or "")
    return code


def normalize_phone(number, env=None, default_country_code=None):
    """Return ``number`` as E.164 (``+<cc><nsn>``) or ``""``.

    ``""`` is returned for empty/anonymous input and for internal numbers
    (fewer than 8 digits) so they can never match a customer record.

    The country code for national numbers is ``default_country_code`` if
    given, else the configured one (needs ``env``), else none.

      * ``+...`` / ``00...``           -> already international, keep digits
      * national number                -> + country code + number without trunk 0
      * number that already starts with the country code -> + digits

    Country code 91 (India) also knows: 10 digits -> +91 + digits; 11 digits
    with trunk ``0`` -> +91 + digits[1:]; 11 digits starting ``1`` (1800 toll
    free) -> +91 + digits; 13 digits starting ``091`` -> + digits[1:].
    """
    if not number:
        return ""
    raw = str(number).strip()
    if raw.lower() in _ANONYMOUS:
        return ""
    # Strip SIP URI decoration: sip:+9198...@host
    if raw.lower().startswith(("sip:", "tel:")):
        raw = raw.split(":", 1)[1]
    raw = raw.split("@", 1)[0]
    international = raw.startswith("+")
    digits = _NON_DIGITS.sub("", raw)
    if not digits:
        return ""
    if not international and digits.startswith("00"):
        international = True
        digits = digits[2:]
    if len(digits) < MIN_EXTERNAL_DIGITS:
        return ""
    if international:
        return "+" + digits
    if default_country_code is None:
        cc = globals()["default_country_code"](env) if env is not None else ""
    else:
        cc = default_country_code
    cc = cc or ""
    if cc == "91":
        if len(digits) == 10:
            return "+91" + digits
        if len(digits) == 11 and digits.startswith("0"):
            return "+91" + digits[1:]
        if len(digits) == 11 and digits.startswith("1"):
            return "+91" + digits
        if len(digits) == 12 and digits.startswith("91"):
            return "+" + digits
        if len(digits) == 13 and digits.startswith("091"):
            return "+" + digits[1:]
        return "+" + digits
    # Other countries: the national trunk 0 is dropped.
    if cc and digits.startswith(cc):
        return "+" + digits
    return "+" + cc + digits.lstrip("0")


def forward_number(number, env):
    """``+<cc><number>`` if ``number`` may be dialled for call forwarding, else
    ``""``. Free-text junk from HR records ("N/A", "redmi 15c5g") never passes.

    Rule: system parameter ``pbx_telephony.forward_number_regex`` applied to
    the E.164 form; empty = any valid E.164 number. India mobiles only:
    ``^\\+91[6-9]\\d{9}$``. A broken regex allows nothing.
    """
    norm = normalize_phone(number, env)
    if not is_e164(norm):
        return ""
    rule = env["ir.config_parameter"].sudo().get_param("pbx_telephony.forward_number_regex") or ""
    if not rule.strip():
        return norm
    try:
        return norm if re.match(rule.strip(), norm) else ""
    except re.error:
        return ""


def dial_number(phone, env):
    """Digits the PBX dials through the outbound route for E.164 ``phone``:
    ``<c2c_dial_prefix><national number>`` inside the default country,
    ``<c2c_dial_prefix><c2c_international_prefix><number>`` elsewhere
    (system parameters, defaults ``0`` and ``00``)."""
    icp = env["ir.config_parameter"].sudo()
    prefix = icp.get_param("pbx_telephony.c2c_dial_prefix", "0")
    digits = phone.lstrip("+")
    cc = default_country_code(env)
    if cc and digits.startswith(cc):
        return prefix + digits[len(cc):]
    return prefix + (icp.get_param("pbx_telephony.c2c_international_prefix", "00") or "") + digits
