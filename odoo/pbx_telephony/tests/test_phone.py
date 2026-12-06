# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo.tests import BaseCase, TransactionCase, tagged

from ..tools.net import ip_in
from ..tools.phone import dial_number, forward_number, is_e164, normalize_phone
from ..tools.phone import normalize_phone


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPhoneNormalize(BaseCase):
    def test_indian_formats(self):
        expected = "+919990012345"
        for raw in (
            "9990012345",
            "09990012345",
            "+91 99900 12345",
            "+91-99900-12345",
            "919990012345",
            "00919990012345",
            "0919990012345",
            "(+91) 99900.12345",
            "sip:+919990012345@192.0.2.10",
            " 99900 12345 ",
        ):
            self.assertEqual(normalize_phone(raw, default_country_code="91"), expected, raw)

    def test_landline_and_special(self):
        # Landline with trunk 0 and STD 79
        self.assertEqual(normalize_phone("079 5550 0123", default_country_code="91"), "+917955500123")
        self.assertEqual(normalize_phone("7955500123", default_country_code="91"), "+917955500123")
        # 140-series promotional and 1800 toll free
        self.assertEqual(normalize_phone("1401234567", default_country_code="91"), "+911401234567")
        self.assertEqual(normalize_phone("1800 123 4567", default_country_code="91"), "+9118001234567")

    def test_international(self):
        self.assertEqual(normalize_phone("+1 (415) 555-0100"), "+14155550100")
        self.assertEqual(normalize_phone("0044 20 7946 0000"), "+442079460000")

    def test_not_external(self):
        for raw in (None, False, "", "   ", "anonymous", "Unknown", "201", "4001", "+91", "abc"):
            self.assertEqual(normalize_phone(raw, default_country_code="91"), "", raw)

    def test_other_countries(self):
        self.assertEqual(normalize_phone("020 7946 0000", default_country_code="44"), "+442079460000")
        self.assertEqual(normalize_phone("442079460000", default_country_code="44"), "+442079460000")
        self.assertEqual(normalize_phone("(415) 555-0100", default_country_code="1"), "+14155550100")
        # no country code known: only international numbers are certain
        self.assertEqual(normalize_phone("+442079460000"), "+442079460000")

    def test_e164(self):
        self.assertTrue(is_e164("+442079460000"))
        for bad in ("442079460000", "+0442079460", "+4412", "", None, "+91 98250"):
            self.assertFalse(is_e164(bad), bad)

    def test_ip_in(self):
        entries = ["10.0.0.0/16", "192.0.2.20"]
        self.assertTrue(ip_in("10.0.5.9", entries))
        self.assertTrue(ip_in("192.0.2.20", entries))
        self.assertFalse(ip_in("192.0.2.21", entries))
        self.assertFalse(ip_in("10.1.0.1", entries))
        self.assertFalse(ip_in("junk", entries))
        self.assertFalse(ip_in("10.0.0.1", []))


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPhoneConfig(TransactionCase):
    def _set(self, **params):
        icp = self.env["ir.config_parameter"].sudo()
        for key, value in params.items():
            icp.set_param("pbx_telephony." + key, value)

    def test_country_code_from_parameter_then_company(self):
        self.env.company.country_id = self.env.ref("base.uk")
        self._set(default_country_code="")
        self.assertEqual(normalize_phone("020 7946 0000", self.env), "+442079460000")
        self._set(default_country_code="+91")
        self.assertEqual(normalize_phone("9990012345", self.env), "+919990012345")

    def test_no_country_at_all(self):
        self.env.company.country_id = False
        self._set(default_country_code="")
        self.assertEqual(normalize_phone("+442079460000", self.env), "+442079460000")

    def test_forward_rule_default_is_any_e164(self):
        self._set(default_country_code="44", forward_number_regex="")
        self.assertEqual(forward_number("07911 123456", self.env), "+447911123456")
        self.assertEqual(forward_number("+91 99900 12345", self.env), "+919990012345")
        for junk in ("N/A", "redmi 15c5g", "", "201"):
            self.assertEqual(forward_number(junk, self.env), "", junk)

    def test_forward_rule_india_mobiles(self):
        self._set(default_country_code="91", forward_number_regex=r"^\+91[6-9]\d{9}$")
        self.assertEqual(forward_number("99900 12345", self.env), "+919990012345")
        self.assertEqual(forward_number("022 2555 0123", self.env), "")  # landline
        self.assertEqual(forward_number("+442079460000", self.env), "")
        self._set(forward_number_regex="([")  # broken rule allows nothing
        self.assertEqual(forward_number("99900 12345", self.env), "")

    def test_dial_number(self):
        self._set(default_country_code="91", c2c_dial_prefix="0", c2c_international_prefix="00")
        self.assertEqual(dial_number("+919990012345", self.env), "09990012345")
        self.assertEqual(dial_number("+442079460000", self.env), "000442079460000")  # route prefix 0 + international 00
