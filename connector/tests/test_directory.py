import unittest
from types import SimpleNamespace

from pbx_connector.directory import (LdapDirectory, desired_entries, diff_ldif,
                                          parse_ldif)

from .helpers import make_cfg

BASE = "dc=example,dc=com"
DATA = {
    "people": [
        {"uid": "u6", "name": "Wes Sample", "given_name": "Wes", "sn": "Sample", "ext": "101",
         "department": "Sales West", "title": "", "mail": "ralph@x.test", "mobile": ""},
        {"uid": "u7", "name": "Tina Shāh", "given_name": "Tina", "sn": "Shāh", "ext": "102",
         "department": "Tele Sales", "title": "Telecaller", "mail": "", "mobile": "+919000077777"},
    ],
    "groups": [{"number": "701", "name": "Sales", "members": ["101"]}],
    "conferences": [{"number": "800", "name": "Conference Room"}],
}


class TestDirectory(unittest.TestCase):
    def test_entries_and_privacy(self):
        e = desired_entries(DATA, BASE)
        ralph = e[f"uid=u6,ou=people,{BASE}".lower()][1]
        self.assertEqual(ralph["telephoneNumber"], ["101"])
        self.assertNotIn("mobile", ralph)  # empty -> not published
        self.assertNotIn("title", ralph)
        tina = e[f"uid=u7,ou=people,{BASE}".lower()][1]
        self.assertEqual(tina["mobile"], ["+919000077777"])
        self.assertIn(f"uid=g701,ou=groups,{BASE}".lower(), e)
        self.assertEqual(e[f"uid=r800,ou=rooms,{BASE}".lower()][1]["telephoneNumber"], ["800"])

    def test_people_without_login_shared_desks_and_several_numbers(self):
        # Odoo payload: "phones" + "kind" + "description"
        data = {"people": [
            {"uid": "u6", "kind": "user", "name": "Alice M", "ext": "139", "phones": ["139", "277"]},
            {"uid": "p4", "kind": "person", "name": "Pam", "ext": "192", "phones": ["192"]},
            {"uid": "d117", "kind": "desk", "name": "Grace & Erin & Fiona", "sn": "Shared desk",
             "ext": "117", "phones": ["117"], "description": "Shared desk: Grace Sample, Erin Sample"},
        ]}
        e = desired_entries(data, BASE)
        self.assertEqual(e[f"uid=u6,ou=people,{BASE}".lower()][1]["telephoneNumber"], ["139", "277"])
        self.assertEqual(e[f"uid=p4,ou=people,{BASE}".lower()][1]["telephoneNumber"], ["192"])
        desk = e[f"uid=d117,ou=people,{BASE}".lower()][1]
        self.assertEqual((desk["cn"], desk["telephoneNumber"]), (["Grace & Erin & Fiona"], ["117"]))
        self.assertEqual(desk["description"], ["Shared desk: Grace Sample, Erin Sample"])
        self.assertNotIn("mobile", e[f"uid=p4,ou=people,{BASE}".lower()][1])

    def test_diff_add_modify_delete(self):
        desired = desired_entries(DATA, BASE)
        ldif, stats = diff_ldif({}, desired, BASE)
        self.assertEqual(stats, {"add": 4, "modify": 0, "delete": 0})
        self.assertIn("cn:: VGluYSBTaMSBaA==", ldif)  # non-ASCII base64
        current = {k: (dn, {**attrs}) for k, (dn, attrs) in desired.items()}
        # same -> nothing to do
        self.assertEqual(diff_ldif(current, desired, BASE)[0], "")
        # changed ext, removed mobile, gone user, stray entry outside managed OUs
        key7 = f"uid=u7,ou=people,{BASE}".lower()
        changed = dict(DATA, people=[DATA["people"][1] | {"ext": "105", "mobile": ""}])
        current["uid=admin,dc=example,dc=com"] = ("uid=admin," + BASE, {"cn": ["x"]})
        ldif, stats = diff_ldif(current, desired_entries(changed, BASE), BASE)
        self.assertEqual(stats, {"add": 0, "modify": 1, "delete": 1})
        self.assertIn("replace: telephoneNumber\ntelephoneNumber: 105", ldif)
        self.assertIn("delete: mobile", ldif)
        self.assertIn(f"dn: uid=u6,ou=people,{BASE}\nchangetype: delete", ldif)
        self.assertNotIn("uid=admin", ldif)
        self.assertIn(key7, {k for k in current})

    def test_parse_ldif(self):
        text = (f"dn: uid=u7,ou=people,{BASE}\nobjectClass: inetOrgPerson\n"
                "cn:: VGluYSBTaMSBaA==\ntelephoneNumber: 102\n\n")
        e = parse_ldif(text)
        self.assertEqual(e[f"uid=u7,ou=people,{BASE}".lower()][1]["cn"], ["Tina Shāh"])

    def test_shrink_guard(self):
        cfg = make_cfg(ldap_base_dn=BASE, ldap_max_shrink_pct=50)
        current = desired_entries(DATA, BASE)
        many = {f"uid=u{i},ou=people,{BASE}".lower(): (f"uid=u{i},ou=people,{BASE}", {"cn": ["x"]})
                for i in range(100, 110)}
        calls = []

        def runner(argv, **kw):
            calls.append((argv[0], kw.get("input", "")))
            if argv[0] == "ldapsearch":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        lds = LdapDirectory(cfg, runner=runner)
        lds.read_current = lambda: {**current, **many}
        stats = lds.sync(DATA)
        self.assertTrue(stats["deletes_blocked"])
        self.assertNotIn("changetype: delete", calls[-1][1] if calls else "")
        stats = lds.sync(DATA, force=True)
        self.assertFalse(stats["deletes_blocked"])
        self.assertEqual(calls[-1][1].count("changetype: delete"), 10)


class TestBoardCodes(unittest.TestCase):
    """Pantry dial codes in the LDAP phone book."""

    def test_codes_from_dialcodes_and_extra(self):
        from pbx_connector.dialcode import parse_codes
        from pbx_connector.directory import board_codes
        dcs = parse_codes([("511", "- | Tea | | pantry"),
                           ("517", "- | Visitor expected - send them in | | pantry"),
                           ("501", "gate-alerts | Visitor at gate - {name} (ext {ext}) | 105 | reception"),
                           ("530", "sales | Call back {name} | |")])  # webhook only: not listed
        codes = board_codes(dcs, {"521": "Pantry: Bell in the pantry"})
        self.assertEqual(codes, [("501", "Reception", "Visitor at gate"),
                                 ("511", "Pantry", "Tea"),
                                 ("517", "Pantry", "Visitor expected - send them in"),
                                 ("521", "Pantry", "Bell in the pantry")])
        e = desired_entries({"people": []}, BASE, codes)
        tea = e[f"uid=c511,ou=codes,{BASE}".lower()][1]
        self.assertEqual(tea["displayName"], ["Pantry: Tea"])
        self.assertEqual(tea["cn"], ["Pantry: Tea", "Tea"])  # search "Tea" or "Pantry"
        self.assertEqual(tea["telephoneNumber"], ["511"])
        self.assertIn("inetOrgPerson", tea["objectClass"])
        # a code removed from the ini leaves the phone book on the next sync
        cur = {f"uid=c999,ou=codes,{BASE}".lower(): (f"uid=c999,ou=codes,{BASE}", {"cn": ["Old"]})}
        ldif, stats = diff_ldif(cur, e, BASE)
        self.assertEqual(stats["delete"], 1)
        self.assertIn("uid=c999,ou=codes", ldif)

    def test_extra_codes_from_ini(self):
        import os
        import tempfile
        from pbx_connector.config import load
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            fh.write("[odoo]\nurl = https://x.test\n[ldap]\nenabled = true\n"
                     "extra_codes =\n    521 = Pantry: Bell in the pantry\n    bad line\n")
        try:
            cfg = load(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual(cfg.ldap_extra_codes, {"521": "Pantry: Bell in the pantry"})
