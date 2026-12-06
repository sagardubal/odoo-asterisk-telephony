import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime

from pbx_connector import pbxadmin
from pbx_connector.pbxadmin import (
    ExtensionAdmin, HealthReader, PbxServices, Reloader, StatusReader,
    calls_by_endpoint, count_failed_auth, parse_astdb, parse_channels_concise,
    parse_contacts, parse_fail2ban_jail, parse_fail2ban_jails, parse_registrations,
    read_ldap_password, validate_action,
)
from pbx_connector.recordings import make_server

from .helpers import make_cfg

# Captured from Asterisk 22 (names and addresses changed)
CONTACTS = """
  Contact:  <Aor/ContactUri..............................> <Hash....> <Status> <RTT(ms)..>
==========================================================================================

  Contact:  101/sip:101@10.0.8.21:5060;transport=UDP;rinstance=6e1a 0b3c1e6e52 Avail        15.123
  Contact:  101/sip:101@10.0.8.21:41000;transport=TLS 1a2b3c4d5e Avail         8.004
  Contact:  119/sip:hk1d7b3n@10.0.8.30:52344;transport=ws 7cc4d1f93d NonQual       nan
  Contact:  139/sip:139@10.0.8.22:5060;transport=UDP  9f8e7d6c5b Unavail        0.000
  Contact:  Matrix/sip:192.0.2.116:5060                 d0b7a7c3a3 Avail         3.208
  Contact:  Plivo/sip:sip.carrier.example     4ab3e2b8e2 Avail        40.512

Objects found: 6
"""

REGISTRATIONS = """
 <Registration/ServerURI..............................>  <Auth....................>  <Status.......>
==========================================================================================

 gsm-gateway-reg/sip:192.0.2.115:5060                     gsm-gateway-auth             Registered        (exp. 3245s)

Objects found: 1
"""

CHANNELS = "\n".join([
    # inbound customer on Plivo bridged to desk 139
    "PJSIP/Plivo-0000001a!from-pstn!919876520001!3!Up!Dial!Local/139@ring-device/n,20!9990012345!!!3!65!b-1!1727000000.10",
    "PJSIP/139-0000001b!from-internal!139!1!Up!AppDial!(Outgoing Line)!9990012345!!!3!64!b-1!1727000000.11",
    # 101 calling colleague 119 (both extensions)
    "PJSIP/101-0000001c!from-internal!119!1!Up!Dial!PJSIP/119,,tr!101!!!3!20!b-2!1727000000.12",
    "PJSIP/119-0000001d!from-internal!s!1!Up!AppDial!(Outgoing Line)!101!!!3!20!b-2!1727000000.13",
    # 141 dialling out, still ringing (no bridge)
    "PJSIP/141-0000001e!from-internal!09876520025!5!Ring!Dial!PJSIP/09876520025@Plivo,300!141!!!3!4!!1727000000.14",
    "Local/139@ring-device-00000001;1!ring-device!139!1!Up!Dial!PJSIP/139!9990012345!!!3!65!!1727000000.15",
])

DND = """/DND/139                                          : YES
/DND/141                                          : NO
2 results found.
"""

F2B = "Status\n|- Number of jail:\t3\n`- Jail list:\tasterisk, recidive, sshd\n"
F2B_JAIL = ("Status for the jail: asterisk\n|- Filter\n|  |- Currently failed:\t4\n"
            "|  |- Total failed:\t120\n`- Actions\n   |- Currently banned:\t2\n"
            "   |- Total banned:\t9\n")

SECURITY = """[2026-10-02 10:00:01] SECURITY[2211] res_security_log.c: SecurityEvent="InvalidAccountID",EventTV="2026-10-02T10:00:01",Severity="Error",Service="PJSIP",AccountID="1000",RemoteAddress="IPV4/UDP/45.1.1.1/5060"
[2026-10-02 10:01:01] SECURITY[2211] res_security_log.c: SecurityEvent="ChallengeResponseFailed",EventTV="2026-10-02T10:01:01",Severity="Error",Service="PJSIP",AccountID="101"
[2026-10-02 10:02:01] SECURITY[2211] res_security_log.c: SecurityEvent="SuccessfulAuth",EventTV="2026-10-02T10:02:01",Severity="Informational",Service="PJSIP",AccountID="101"
[2026-10-02 09:30:00] SECURITY[2211] res_security_log.c: SecurityEvent="InvalidPassword",EventTV="2026-10-02T09:30:00",Severity="Error",Service="PJSIP",AccountID="102"
garbage line
"""


class FakeRunner:
    """Records argv; answers asterisk -rx / php / fail2ban from a table."""

    def __init__(self, answers=None, php=None):
        self.calls = []
        self.answers = answers or {}
        self.php = php or (lambda req: {"ok": True, "results": [
            {"number": a["number"], "action": a["action"], "ok": True, "error": ""}
            for a in req.get("actions", [])]})

    def __call__(self, argv, stdin=None, timeout=None):
        self.calls.append((list(argv), stdin))
        if argv[-1].endswith(".php") or "php" in os.path.basename(argv[0]):
            return 0, json.dumps(self.php(json.loads(stdin))) + "\n", ""
        key = argv[-1] if argv[-2:-1] == ["-rx"] else " ".join(argv[-2:])
        for k, v in self.answers.items():
            if key == k or key.endswith(k):
                return 0, v, ""
        return 0, "", ""


def cfg(**kw):
    kw.setdefault("admin_wrapper", "")
    kw.setdefault("pbxadmin_enabled", True)
    return make_cfg(**kw)


class TestParsing(unittest.TestCase):
    def test_contacts(self):
        rows = parse_contacts(CONTACTS)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[0], {"aor": "101", "uri": "sip:101@10.0.8.21:5060;transport=UDP;rinstance=6e1a",
                                   "status": "Avail", "rtt_ms": 15.1, "user_agent": ""})
        self.assertIsNone(rows[2]["rtt_ms"])  # nan
        self.assertEqual(rows[3]["status"], "Unavail")
        self.assertEqual(parse_contacts("No objects found.\n"), [])

    def test_registrations(self):
        self.assertEqual(parse_registrations(REGISTRATIONS), [
            {"name": "gsm-gateway-reg", "server": "sip:192.0.2.115:5060",
             "status": "Registered", "expires": 3245}])
        self.assertEqual(parse_registrations("No objects found.\n"), [])
        rejected = " gsm-gateway-reg/sip:192.0.2.115:5060  gsm-gateway-auth  Rejected\n"
        self.assertEqual(parse_registrations(rejected)[0]["status"], "Rejected")

    def test_channels_and_calls(self):
        chans = parse_channels_concise(CHANNELS)
        self.assertEqual(len(chans), 6)
        self.assertEqual(chans[1]["endpoint"], "139")
        self.assertEqual(chans[0]["endpoint"], "Plivo")
        self.assertEqual(chans[5]["endpoint"], "")  # Local channel
        calls = {c["endpoint"]: c for c in calls_by_endpoint(chans, ["Plivo", "Matrix"])}
        self.assertEqual(set(calls), {"139", "101", "119", "141"})
        self.assertEqual((calls["139"]["peer"], calls["139"]["duration"], calls["139"]["talking"]),
                         ("9990012345", 64, True))
        self.assertEqual(calls["101"]["peer"], "119")
        self.assertEqual(calls["119"]["peer"], "101")
        self.assertEqual((calls["141"]["peer"], calls["141"]["talking"]), ("09876520025", False))

    def test_channel_data_with_bang(self):
        line = "PJSIP/101-00000001!from-internal!800!1!Up!ConfBridge!800,a!b!x!101!!!3!9!!17.1"
        self.assertEqual(parse_channels_concise(line)[0]["data"], "800,a!b!x")

    def test_astdb_dnd(self):
        self.assertEqual(parse_astdb(DND, "DND"), {"139": "YES", "141": "NO"})

    def test_fail2ban(self):
        self.assertEqual(parse_fail2ban_jails(F2B), ["asterisk", "recidive", "sshd"])
        self.assertEqual(parse_fail2ban_jail(F2B_JAIL), {"banned": 2, "total_banned": 9, "failed": 4, "ips": []})

    def test_failed_auth(self):
        now = datetime(2026, 10, 2, 10, 5, 0)
        self.assertEqual(count_failed_auth(SECURITY, now=now), 2)
        self.assertEqual(count_failed_auth(SECURITY, now=now, minutes=60), 3)

    def test_ldap_reader_formats(self):
        d = tempfile.mkdtemp()
        cases = {
            "bare": ("s3cretReader\n", "s3cretReader"),
            "colon": ("# reader\nbind_dn: cn=x\npassword: Abc123xyz\n", "Abc123xyz"),
            "equals": ("password = 'Q9w8e7'\n", "Q9w8e7"),
            "ambiguous": ("one\ntwo\n", ""),
        }
        for name, (content, expected) in cases.items():
            path = os.path.join(d, name)
            with open(path, "w") as fh:
                fh.write(content)
            self.assertEqual(read_ldap_password(path), expected, name)
        self.assertEqual(read_ldap_password(os.path.join(d, "missing")), "")


class TestValidation(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg()

    def test_actions(self):
        good = {"action": "create", "number": "151", "name": "Grace & Erin (Odoo)", "kind": "pjsip",
                "secret": "A" * 20}
        act, err = validate_action(good, self.cfg)
        self.assertEqual(err, "")
        self.assertEqual(act["max_contacts"], 3)  # desk default
        act, _ = validate_action({**good, "kind": "webrtc"}, self.cfg)
        self.assertEqual(act["max_contacts"], 1)
        bad = [
            {**good, "number": "15a"}, {**good, "number": "1"}, {**good, "number": "1;reload"},
            {**good, "name": 'Bob" <sip:1@x>'}, {**good, "name": "a\nb"}, {**good, "name": ""},
            {**good, "name": "x" * 60}, {**good, "secret": "short"}, {**good, "secret": "a b c d e f g h i j k"},
            {**good, "kind": "sip"}, {**good, "action": "rm -rf"}, {**good, "max_contacts": 50},
            "not a dict",
        ]
        for b in bad:
            self.assertIsNone(validate_action(b, self.cfg)[0], b)
        # internal caller ID number: optional, digits only
        act, _ = validate_action({**good, "cid_number": "117"}, self.cfg)
        self.assertEqual(act["cid_number"], "117")
        self.assertEqual(validate_action({**good, "cid_number": ""}, self.cfg)[0]["cid_number"], "")
        self.assertNotIn("cid_number", validate_action(good, self.cfg)[0])
        for bad_cid in ("11a", "1", "117;x", "+91117", "123456789"):
            self.assertIsNone(validate_action({**good, "cid_number": bad_cid}, self.cfg)[0], bad_cid)
        self.assertTrue(validate_action({"action": "disable", "number": "139"}, self.cfg)[0])
        self.assertTrue(validate_action({"action": "delete", "number": "139"}, self.cfg)[0])
        self.assertIsNone(validate_action({"action": "enable", "number": "139"}, self.cfg)[0])

    def test_browser_default_has_no_qualify(self):
        # new Odoo (browser) phones get qualifyfreq=0
        from pbx_connector.config import Config
        self.assertEqual(pbxadmin.browser_settings(cfg(browser_settings=Config.browser_settings)),
                         {"webrtc": "yes", "direct_media": "no", "qualifyfreq": "0"})

    def test_browser_settings(self):
        c = cfg(browser_settings="webrtc=yes, media_encryption=dtls, bad key=1, x=$(id)")
        # direct_media=no is always added (2 Oct 2026: set by hand on the live box)
        self.assertEqual(pbxadmin.browser_settings(c),
                         {"webrtc": "yes", "media_encryption": "dtls", "direct_media": "no"})
        # an old ini with only "webrtc=yes" still gets direct_media=no
        self.assertEqual(pbxadmin.browser_settings(cfg(browser_settings="webrtc=yes")),
                         {"webrtc": "yes", "direct_media": "no"})
        # ... unless the ini names it on purpose
        self.assertEqual(pbxadmin.browser_settings(cfg(browser_settings="webrtc=yes, direct_media=yes")),
                         {"webrtc": "yes", "direct_media": "yes"})

    def test_desk_settings(self):
        self.assertEqual(pbxadmin.desk_settings(cfg()), {"direct_media": "no"})
        self.assertEqual(pbxadmin.desk_settings(cfg(desk_settings="")), {"direct_media": "no"})
        self.assertEqual(pbxadmin.desk_settings(cfg(desk_settings="rtp_symmetric=yes, x=$(id)")),
                         {"direct_media": "no", "rtp_symmetric": "yes"})


class TestExtensionAdmin(unittest.TestCase):
    def test_apply_builds_one_helper_call_and_one_reload(self):
        runner = FakeRunner()
        c = cfg(php_bin="/usr/bin/php", ext_helper="/x/pbx-ext.php", reload_debounce=0.05,
                admin_wrapper="systemd-run --quiet --wait --pipe --collect")
        admin = ExtensionAdmin(c, runner)
        secret = "Zx9" * 7
        results, reload = admin.apply([
            {"action": "create", "number": "177", "name": "New Person", "kind": "pjsip", "secret": secret},
            {"action": "create", "number": "99177", "name": "New Person (Odoo)", "kind": "webrtc",
             "secret": secret},
            {"action": "update", "number": "139", "name": "Alice Example", "max_contacts": 3},
            {"action": "disable", "number": "150"},
            {"action": "enable", "number": "151", "secret": secret},
            {"action": "create", "number": "bad", "name": "x", "secret": secret},
        ])
        self.assertEqual(reload, "scheduled")
        self.assertEqual([r["ok"] for r in results], [False, True, True, True, True, True])
        self.assertEqual(results[0]["error"], "bad number")
        php_calls = [c for c in runner.calls if c[0][-1].endswith(".php")]
        self.assertEqual(len(php_calls), 1)
        argv, stdin = php_calls[0]
        # outside the sandbox, argv list, no shell
        self.assertEqual(argv, ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                                "/usr/bin/php", "/x/pbx-ext.php"])
        req = json.loads(stdin)
        acts = {a["number"]: a for a in req["actions"]}
        self.assertEqual(acts["177"]["message_context"], "messages")
        self.assertEqual(acts["177"]["recording"], "force")
        self.assertEqual(acts["99177"]["sip"], {"webrtc": "yes", "direct_media": "no", "qualifyfreq": "0"})
        self.assertEqual(acts["177"]["sip"], {"direct_media": "no"})
        self.assertEqual(acts["99177"]["message_context"], "")
        # disable = an unknown random secret; enable = Odoo's secret back
        self.assertEqual(acts["150"]["action"], "set_password")
        self.assertNotEqual(acts["150"]["secret"], secret)
        self.assertEqual(acts["151"]["secret"], secret)
        cli = [" ".join(c[0][1:]) for c in runner.calls if c[0][0] == "/usr/sbin/asterisk"]
        self.assertIn("-rx database put AMPUSER 177/recording/in/external force", cli)
        self.assertIn("-rx database put PBX/disabled 150 1", cli)
        self.assertIn("-rx database del PBX/disabled 151", cli)
        admin.reloader.wait(5)
        time.sleep(0.1)
        reloads = [c for c in runner.calls if c[0][-1] == "reload"]
        self.assertEqual(len(reloads), 1)
        self.assertEqual(reloads[0][0][-2:], ["/usr/sbin/fwconsole", "reload"])

    def test_list_hides_secret_of_disabled(self):
        runner = FakeRunner(
            answers={"database show PBX/disabled": "/PBX/disabled/150 : 1\n1 results found.\n"},
            php=lambda req: {"ok": True, "extensions": [
                {"number": "139", "name": "Kim", "tech": "pjsip", "secret": "abcabcabcabc",
                 "webrtc": "no", "max_contacts": "3", "message_context": "messages"},
                {"number": "150", "name": "Old", "tech": "pjsip", "secret": "zzzzzzzzzzzz",
                 "webrtc": "yes", "max_contacts": "1"}]})
        admin = ExtensionAdmin(cfg(), runner)
        rows = admin.list()
        self.assertEqual(rows[0]["secret"], "abcabcabcabc")
        self.assertEqual((rows[1]["disabled"], rows[1]["secret"], rows[1]["webrtc"]), (True, "", True))
        self.assertEqual([r["number"] for r in admin.list("150")], ["150"])

    def test_helper_failure(self):
        runner = FakeRunner(php=lambda req: {"ok": False, "error": "FreePBX bootstrap failed"})
        admin = ExtensionAdmin(cfg(), runner)
        with self.assertLogs("pbx.pbxadmin", level="INFO") as logs, \
                self.assertRaises(pbxadmin.AdminError):
            admin.apply([{"action": "delete", "number": "139"}])
        self.assertIn("extension 139 delete: error: helper failed: FreePBX bootstrap failed",
                      "\n".join(logs.output))

    def test_every_action_logged_at_info_without_secret(self):
        secret = "LogSecret123456"

        def php(req):
            out = []
            for a in req["actions"]:
                if a["number"] == "176":
                    out.append({"number": "176", "action": a["action"], "ok": False,
                                "error": "extension already exists on FreePBX"})
                elif a["number"] == "991361":
                    out.append({"number": "991361", "action": a["action"], "ok": True, "error": "",
                                "note": "user record was missing after quick create; added"})
                else:
                    out.append({"number": a["number"], "action": a["action"], "ok": True, "error": ""})
            return {"ok": True, "results": out}

        admin = ExtensionAdmin(cfg(reload_debounce=0.01), FakeRunner(php=php))
        with self.assertLogs("pbx.pbxadmin", level="INFO") as logs:
            results, _ = admin.apply([
                {"action": "create", "number": "177", "name": "Kyle", "kind": "pjsip", "secret": secret},
                {"action": "create", "number": "176", "name": "Dup", "kind": "pjsip", "secret": secret},
                {"action": "create", "number": "991361", "name": "Heidi (Odoo)", "kind": "webrtc",
                 "secret": secret},
                {"action": "set_password", "number": "139", "secret": "short"},
                {"action": "update", "number": "139", "name": "Alice Example"},
            ])
            admin.reloader.wait(5)
        text = "\n".join(logs.output)
        info = [line for line in logs.output if line.startswith("INFO:pbx.pbxadmin:extension")]
        self.assertEqual(len(info), 5, text)
        self.assertIn("extension 177 create: ok", text)
        self.assertIn("extension 176 create: error: extension already exists on FreePBX", text)
        self.assertIn("extension 991361 create: ok (user record was missing after quick create; added)", text)
        self.assertIn("extension 139 set_password: error: bad secret", text)
        self.assertIn("extension 139 update: ok", text)
        self.assertNotIn(secret, text)
        by_number = {(r["number"], r["action"]): r for r in results}
        self.assertEqual(by_number[("991361", "create")]["note"],
                         "user record was missing after quick create; added")

    def test_reloader_debounces(self):
        runner = FakeRunner()
        r = Reloader(cfg(), runner, delay=0.1)
        for _ in range(5):
            r.request()
            time.sleep(0.02)
        r.wait(5)
        self.assertEqual(r.reloads, 1)
        r.request()
        r.wait(5)
        self.assertEqual(r.reloads, 2)


class TestStatusHealth(unittest.TestCase):
    def test_status(self):
        runner = FakeRunner(answers={
            "pjsip show contacts": CONTACTS, "pjsip show registrations": REGISTRATIONS,
            "core show channels concise": CHANNELS, "database show DND": DND})
        st = StatusReader(cfg(), runner).status()
        eps = {e["number"]: e for e in st["endpoints"]}
        self.assertEqual((eps["101"]["contacts"], eps["101"]["online"]), (2, True))
        self.assertTrue(eps["119"]["online"])  # NonQual = registered, not qualified
        self.assertFalse(eps["139"]["online"])
        self.assertNotIn("Plivo", eps)
        self.assertEqual({t["name"]: t["status"] for t in st["trunks"]}, {"Plivo": "up", "Matrix": "up"})
        self.assertEqual(st["gsm"], {"name": "gsm-gateway-reg", "status": "Registered", "registered": True})
        self.assertEqual(st["dnd"], ["139"])
        self.assertEqual(len(st["calls"]), 4)

    def test_status_trunk_down_and_gsm_missing(self):
        runner = FakeRunner(answers={"pjsip show contacts": CONTACTS.replace(
            "Plivo/sip:sip.carrier.example     4ab3e2b8e2 Avail        40.512",
            "Plivo/sip:sip.carrier.example     4ab3e2b8e2 Unavail       0.000")})
        st = StatusReader(cfg(), runner).status()
        self.assertEqual({t["name"]: t["status"] for t in st["trunks"]}["Plivo"], "down")
        self.assertEqual(st["gsm"]["status"], "missing")

    def test_status_uses_ami_user_agents(self):
        class FakeAMI:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def action(self, name):
                return {"Response": "Success"}, [
                    {"Event": "ContactList", "Aor": "119", "Uri": "sip:x@1.2.3.4", "Status": "Reachable",
                     "RoundtripUsec": "4123", "UserAgent": "OCA SIP.js/0.21.2"},
                    {"Event": "ContactList", "Aor": "101", "Uri": "sip:101@1.2.3.5", "Status": "Unreachable",
                     "RoundtripUsec": "0", "UserAgent": "Linphone-Desktop/5.2.6"}]

        st = StatusReader(cfg(ami_user="u"), FakeRunner(), ami_factory=FakeAMI).status()
        eps = {e["number"]: e for e in st["endpoints"]}
        self.assertEqual((eps["119"]["online"], eps["119"]["user_agents"], eps["119"]["rtt_ms"]),
                         (True, ["OCA SIP.js/0.21.2"], 4.1))
        self.assertFalse(eps["101"]["online"])

    def test_health(self):
        d = tempfile.mkdtemp()
        mon = os.path.join(d, "monitor", "2026", "10", "02")
        os.makedirs(mon)
        with open(os.path.join(mon, "a.wav"), "wb") as fh:
            fh.write(b"x" * 1000)
        sec = os.path.join(d, "security")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(sec, "w") as fh:
            fh.write(f'[{now}] SECURITY[1] res_security_log.c: SecurityEvent="InvalidPassword",x\n' * 3)
        state = os.path.join(d, "state")
        os.makedirs(os.path.join(state, "outbox"))
        os.makedirs(os.path.join(state, "dead"))
        open(os.path.join(state, "outbox", "1-a.json"), "w").close()
        f2b = os.path.join(d, "fail2ban-client")
        with open(f2b, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(f2b, stat.S_IRWXU)
        runner = FakeRunner(answers={"/fail2ban-client status": F2B, "status asterisk": F2B_JAIL})
        c = cfg(monitor_dir=os.path.join(d, "monitor"), security_log=sec, state_dir=state,
                spool_path=d, fail2ban_bin=f2b)
        h = HealthReader(c, runner, stats={"started": time.time() - 100,
                                           "cdr_last_poll": time.time() - 5}).health()
        self.assertEqual(h["recordings_bytes"], 1000)
        self.assertEqual(h["failed_auth_15m"], 3)
        self.assertEqual(h["connector"]["outbox"], 1)
        self.assertEqual(h["connector"]["dead"], 0)
        self.assertLess(h["connector"]["cdr_last_poll_age"], 10)
        self.assertGreater(h["disk"]["free_bytes"], 0)
        self.assertTrue(0 < h["disk"]["free_pct"] <= 100)
        self.assertEqual(h["fail2ban"]["jails"]["asterisk"]["banned"], 2)


class TestHttpEndpoints(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.ldap_file = os.path.join(d, "reader.txt")
        with open(self.ldap_file, "w") as fh:
            fh.write("password: ReaderPw123\n")
        self.runner = FakeRunner(answers={"pjsip show contacts": CONTACTS},
                                 php=lambda req: {"ok": True, "extensions": []} if req["op"] == "list"
                                 else {"ok": True, "results": [
                                     {"number": a["number"], "ok": True} for a in req["actions"]]})
        self.cfg = cfg(rec_secret="sign-secret", rec_admin_token="conn-secret", rec_bind="127.0.0.1", rec_port=0,
                       rec_allowed_ips=["127.0.0.1"], monitor_dir=d, ldap_reader_file=self.ldap_file,
                       reload_debounce=0.01)
        self.services = PbxServices(self.cfg, runner=self.runner)
        self.server = make_server(self.cfg, None, self.services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _req(self, path, body=None, token="conn-secret", method=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method or ("POST" if data else "GET"),
                                     headers={"X-PBX-Connector-Token": token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}")

    def test_auth(self):
        for path in ("/pbx/extensions", "/pbx/status", "/pbx/health", "/pbx/ldap-reader"):
            self.assertEqual(self._req(path, token="wrong")[0], 403, path)
            self.assertEqual(self._req(path, token="")[0], 403, path)
        self.cfg.rec_allowed_ips = ["10.0.8.107"]
        self.assertEqual(self._req("/pbx/status")[0], 403)

    def test_endpoints(self):
        self.assertEqual(self._req("/pbx/ldap-reader"), (200, {"ok": True, "password": "ReaderPw123"}))
        status, data = self._req("/pbx/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(self._req("/pbx/extensions"), (200, {"ok": True, "extensions": []}))
        self.assertEqual(self._req("/pbx/extensions?number=1;x")[0], 400)
        status, data = self._req("/pbx/extensions", {"actions": [
            {"action": "update", "number": "139", "name": "Alice", "max_contacts": 3}]})
        self.assertEqual((status, data["ok"], data["reload"]), (200, True, "scheduled"))
        self.assertEqual(self._req("/pbx/nope")[0], 404)
        self.assertEqual(self._req("/pbx/status", {"x": 1})[0], 405)

    def test_admin_disabled(self):
        self.cfg.pbxadmin_enabled = False
        self.server.shutdown()
        self.server.server_close()
        self.services = PbxServices(self.cfg, runner=self.runner)
        self.server = make_server(self.cfg, None, self.services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.assertEqual(self._req("/pbx/extensions")[0], 503)
        self.assertEqual(self._req("/pbx/status")[0], 200)  # always available

    def test_no_secret_in_logs(self):
        with self.assertLogs("pbx", level="INFO") as logs:
            self._req("/pbx/extensions", {"actions": [
                {"action": "create", "number": "178", "name": "X Y", "kind": "pjsip",
                 "secret": "TopSecret123456"}]})
            self._req("/pbx/ldap-reader")
        text = "\n".join(logs.output)
        self.assertNotIn("TopSecret123456", text)
        self.assertNotIn("ReaderPw123", text)


@unittest.skipUnless(shutil.which("php"), "php not installed (run in php:8.2-cli, see README)")
class TestPhpHelperAgainstStub(unittest.TestCase):
    """bin/pbx-ext.php end to end against a stub FreePBX (SQLite)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "asterisk.sqlite")
        con = sqlite3.connect(self.db)
        con.executescript("""
            CREATE TABLE devices (id TEXT, tech TEXT, description TEXT);
            CREATE TABLE users (extension TEXT, name TEXT);
            CREATE TABLE sip (id TEXT, keyword TEXT, data TEXT, flags INT);
            INSERT INTO devices VALUES ('139', 'pjsip', 'Kim');
            INSERT INTO users VALUES ('139', 'Kim');
            INSERT INTO sip VALUES ('139', 'secret', 'oldsecret12345', 0);
            INSERT INTO sip VALUES ('139', 'max_contacts', '3', 0);
        """)
        con.commit()
        con.close()
        self.log = os.path.join(self.dir, "stub.log")
        here = os.path.dirname(os.path.abspath(__file__))
        os.environ.update(PBX_FREEPBX_CONF=os.path.join(here, "php", "freepbx_stub.php"),
                          PBX_STUB_DB=self.db, PBX_STUB_LOG=self.log)
        fake = os.path.join(self.dir, "fake-bin")
        with open(fake, "w") as fh:
            fh.write(f"#!/bin/sh\necho \"$@\" >> {self.log}\n")
        os.chmod(fake, stat.S_IRWXU)
        self.cfg = cfg(php_bin=shutil.which("php"), asterisk_bin=fake, fwconsole_bin=fake,
                       reload_debounce=0.01)
        self.admin = ExtensionAdmin(self.cfg)

    def rows(self, sql):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def test_lifecycle(self):
        secret = "N3wSecret" * 2
        results, reload = self.admin.apply([
            {"action": "create", "number": "177", "name": "Carol Example", "kind": "pjsip", "secret": secret},
            {"action": "create", "number": "99177", "name": "Carol Example (Odoo)", "kind": "webrtc",
             "secret": secret},
            {"action": "update", "number": "139", "name": "Alice Example", "max_contacts": 2},
            {"action": "create", "number": "139", "name": "Dup", "kind": "pjsip", "secret": secret},
            {"action": "set_password", "number": "999", "secret": secret},
        ])
        self.assertEqual([r["ok"] for r in results], [True, True, True, False, False], results)
        self.assertIn("already exists", results[3]["error"])
        self.assertIn("not found", results[4]["error"])
        self.assertEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='177'"))["max_contacts"], "3")
        self.assertEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='177'"))["message_context"],
                         "messages")
        web = dict(self.rows("SELECT keyword, data FROM sip WHERE id='99177'"))
        self.assertEqual((web["webrtc"], web["max_contacts"], web["secret"]), ("yes", "1", secret))
        self.assertEqual(self.rows("SELECT name FROM users WHERE extension='139'"), [("Alice Example",)])
        s139 = dict(self.rows("SELECT keyword, data FROM sip WHERE id='139'"))
        self.assertEqual((s139["callerid"], s139["max_contacts"]), ("Alice Example <139>", "2"))
        listed = {e["number"]: e for e in self.admin.list()}
        self.assertEqual(set(listed), {"139", "177", "99177"})
        self.assertEqual(listed["99177"]["secret"], secret)
        results, _ = self.admin.apply([{"action": "disable", "number": "177"}])
        self.assertTrue(results[0]["ok"])
        self.assertNotEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='177'"))["secret"], secret)
        results, _ = self.admin.apply([{"action": "delete", "number": "99177"}])
        self.assertTrue(results[0]["ok"])
        self.assertEqual(self.rows("SELECT * FROM devices WHERE id='99177'"), [])
        self.admin.reloader.wait(5)
        time.sleep(0.2)
        with open(self.log) as fh:
            log = fh.read()
        self.assertIn("astdb AMPUSER/139/cidname=Alice Example", log)
        self.assertIn("recording=force", log)
        self.assertIn("-rx database put AMPUSER 177/recording/out/internal force", log)
        self.assertIn("reload", log)
        self.assertNotIn(secret, log)
        # direct_media=no on every new extension (desk and browser)
        self.assertEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='177'"))["direct_media"], "no")
        self.assertEqual(web["direct_media"], "no")

    def test_leftover_user_record_is_removed(self):
        """12 Oct 2026: delete left the users row of a WebRTC extension (99169)
        and four 99xxx numbers could not be created again ("already exists")."""
        secret = "LeftOver9" * 2
        os.environ["PBX_STUB_DELUSER"] = "ignore"
        self.addCleanup(os.environ.pop, "PBX_STUB_DELUSER", None)
        results, _ = self.admin.apply([
            {"action": "create", "number": "99169", "name": "Grace Dana (Odoo)", "kind": "webrtc",
             "secret": secret}])
        self.assertTrue(results[0]["ok"], results)
        results, _ = self.admin.apply([{"action": "delete", "number": "99169"}])
        self.assertTrue(results[0]["ok"], results)
        self.assertIn("user record was left", results[0]["note"])
        self.assertEqual(self.rows("SELECT * FROM users WHERE extension='99169'"), [])
        self.assertEqual(self.rows("SELECT * FROM devices WHERE id='99169'"), [])
        # a user row with no device (the 99141 case) no longer blocks create
        os.environ.pop("PBX_STUB_DELUSER")
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO users VALUES ('99141', 'Yan Sample (Odoo)')")
        con.commit()
        con.close()
        results, _ = self.admin.apply([
            {"action": "create", "number": "99141", "name": "Yan Sample (Odoo)", "kind": "webrtc",
             "secret": secret}])
        self.assertTrue(results[0]["ok"], results)
        self.assertIn("leftover user record", results[0]["note"])
        self.assertEqual(len(self.rows("SELECT * FROM users WHERE extension='99141'")), 1)
        self.assertEqual(len(self.rows("SELECT * FROM devices WHERE id='99141'")), 1)
        # delete of a number that only has a leftover user row: removed, ok
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO users VALUES ('99118', 'Old (Odoo)')")
        con.commit()
        con.close()
        results, _ = self.admin.apply([{"action": "delete", "number": "99118"}])
        self.assertTrue(results[0]["ok"], results)
        self.assertEqual(self.rows("SELECT * FROM users WHERE extension='99118'"), [])
        results, _ = self.admin.apply([{"action": "delete", "number": "99999"}])
        self.assertIn("not found", results[0]["error"])

    def test_browser_presents_desk_number(self):
        """cid_number sets sip callerid + AMPUSER cidnum/cidname;
        "" puts the extension's own number back; absent leaves it alone."""
        secret = "CidSecret" * 2
        results, _ = self.admin.apply([
            {"action": "create", "number": "99117", "name": "Bob Example (Odoo)",
             "kind": "webrtc", "secret": secret, "cid_number": "117"},
            {"action": "update", "number": "139", "name": "Alice Example", "cid_number": "117"},
        ])
        self.assertEqual([(r["ok"], r.get("cid_number")) for r in results],
                         [(True, "117"), (True, "117")], results)
        self.assertEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='99117'"))["callerid"],
                         "Bob Example (Odoo) <117>")
        self.assertEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='139'"))["callerid"],
                         "Alice Example <117>")
        results, _ = self.admin.apply([
            {"action": "update", "number": "139", "name": "Alice Example", "cid_number": ""}])
        self.assertEqual(results[0].get("cid_number"), "")
        self.assertEqual(dict(self.rows("SELECT keyword, data FROM sip WHERE id='139'"))["callerid"],
                         "Alice Example <139>")
        results, _ = self.admin.apply([{"action": "update", "number": "139", "name": "Alice M"}])
        self.assertNotIn("cid_number", results[0])
        with open(self.log) as fh:
            log = fh.read()
        self.assertIn("astdb AMPUSER/99117/cidnum=117", log)
        self.assertIn("astdb AMPUSER/99117/cidname=Bob Example (Odoo)", log)
        self.assertIn("astdb AMPUSER/139/cidnum=139", log)
        self.assertEqual(log.count("AMPUSER/139/cidnum"), 2)  # not touched without cid_number

    def test_create_repairs_missing_user_record(self):
        # 2 Oct 2026: quick create made the device of 991361 but not its users row
        os.environ["PBX_STUB_SKIP_USERS"] = "991361"
        self.addCleanup(os.environ.pop, "PBX_STUB_SKIP_USERS", None)
        secret = "R3pairSecret" * 2
        with self.assertLogs("pbx.pbxadmin", level="INFO") as logs:
            results, _ = self.admin.apply([
                {"action": "create", "number": "991361", "name": "Heidi (Odoo)", "kind": "webrtc",
                 "secret": secret},
                {"action": "create", "number": "136", "name": "Heidi", "kind": "pjsip", "secret": secret},
            ])
        self.assertEqual([r["ok"] for r in results], [True, True], results)
        self.assertEqual(results[0]["note"], "user record was missing after quick create; added")
        self.assertNotIn("note", results[1])
        self.assertEqual(self.rows("SELECT name FROM users WHERE extension='991361'"), [("Heidi (Odoo)",)])
        self.assertEqual(len(self.rows("SELECT * FROM devices WHERE id='991361'")), 1)
        with open(self.log) as fh:
            log = fh.read()
        self.assertIn("addUser 991361 recording=force", log)
        self.assertNotIn("addUser 136", log)
        self.assertIn("extension 991361 create: ok (user record was missing", "\n".join(logs.output))
        self.assertNotIn(secret, "\n".join(logs.output))
        listed = {e["number"] for e in self.admin.list()}
        self.assertIn("991361", listed)  # list joins users and devices: visible again

    def test_create_reports_error_when_user_cannot_be_added(self):
        os.environ["PBX_STUB_SKIP_USERS"] = "991361"
        os.environ["PBX_STUB_ADDUSER"] = "ignore"
        self.addCleanup(os.environ.pop, "PBX_STUB_SKIP_USERS", None)
        self.addCleanup(os.environ.pop, "PBX_STUB_ADDUSER", None)
        results, _ = self.admin.apply([
            {"action": "create", "number": "991361", "name": "Heidi (Odoo)", "kind": "webrtc",
             "secret": "R3pairSecret" * 2}])
        self.assertFalse(results[0]["ok"])
        self.assertIn("did not create the user record", results[0]["error"])


if __name__ == "__main__":
    unittest.main()


class TestRingModes(unittest.TestCase):
    """where a person's calls ring (office / away / mobile / dnd)."""

    DEV = "Local/99100@ring-device/n&Local/98100@ring-device/n"

    def test_commands_per_mode(self):
        from pbx_connector.pbxadmin import ringmode_commands
        _n, _m, cmds = ringmode_commands({"number": "100", "mode": "away", "devices": self.DEV,
                                          "mobile": "919876520012"})
        self.assertIn(f"database put PBX/away 100 {self.DEV}|919876520012", cmds)
        self.assertIn("database put CF 100 88100", cmds)
        self.assertIn("database put PBX/ringmode 100 away", cmds)
        self.assertIn("database del DND 100", cmds)
        _n, _m, cmds = ringmode_commands({"number": "100", "mode": "dnd"})
        self.assertIn("database put DND 100 YES", cmds)
        self.assertIn("devstate change Custom:DND100 BUSY", cmds)
        self.assertIn("database del CF 100", cmds)
        _n, _m, cmds = ringmode_commands({"number": "100", "mode": "office"})
        self.assertEqual(set(cmds), {"database del CF 100", "database del PBX/away 100",
                                     "database del DND 100", "devstate change Custom:DND100 NOT_INUSE",
                                     "database del PBX/ringmode 100"})
        _n, _m, cmds = ringmode_commands({"number": "100", "mode": "mobile", "mobile": "919876520012"})
        self.assertIn("database put PBX/away 100 |919876520012", cmds)

    def test_validation(self):
        from pbx_connector.pbxadmin import ringmode_commands
        bad = [
            {"number": "1", "mode": "office"},
            {"number": "100; rm", "mode": "office"},
            {"number": "100", "mode": "holiday"},
            {"number": "100", "mode": "away", "devices": "PJSIP/100"},
            {"number": "100", "mode": "away", "devices": self.DEV + " x"},
            {"number": "100", "mode": "mobile", "mobile": "12345"},
            {"number": "100", "mode": "mobile"},
            {"number": "100", "mode": "away"},
        ]
        for item in bad:
            with self.assertRaises(ValueError, msg=item):
                ringmode_commands(item)

    def test_mobile_rule_is_configurable(self):
        import re
        from pbx_connector.pbxadmin import ringmode_commands
        item = {"number": "100", "mode": "mobile", "mobile": "442079460000"}
        ringmode_commands(item)  # default: any E.164 number
        india = re.compile(r"^91[6-9]\d{9}$")
        with self.assertRaises(ValueError):
            ringmode_commands(item, india)
        ringmode_commands({**item, "mobile": "919876520012"}, india)
        for bad in ("0123456789", "+442079460000", "1234567"):
            with self.assertRaises(ValueError, msg=bad):
                ringmode_commands({**item, "mobile": bad})

    def test_apply_and_http(self):
        from pbx_connector.pbxadmin import PbxServices
        runner = FakeRunner(answers={"database show PBX/ringmode": "/PBX/ringmode/100 : away\n"})
        services = PbxServices(cfg(), runner=runner)
        code, res = services.handle("POST", "/pbx/ringmode", {}, {"items": [
            {"number": "100", "mode": "away", "devices": self.DEV, "mobile": "919876520012"},
            {"number": "x", "mode": "office"}]})
        self.assertEqual(code, 200)
        self.assertEqual([r["ok"] for r in res["results"]], [True, False])
        self.assertFalse(res["ok"])
        sent = [c[0][-1] for c in runner.calls]
        self.assertIn("database put CF 100 88100", sent)
        self.assertFalse(any(" x" in s for s in sent))  # the bad item ran nothing
        code, res = services.handle("GET", "/pbx/ringmode", {}, None)
        self.assertEqual(res["modes"], {"100": "away"})
        code, res = services.handle("POST", "/pbx/ringmode", {}, {"items": []})
        self.assertEqual(code, 400)


class TestSpy(unittest.TestCase):
    """listen in to a live call (ChanSpy)."""

    CHANNELS = "PJSIP/211-0000a1b2!from-internal!919800000001!1!Up!Dial!PJSIP/919800000001@Plivo!211!!!3!42!bridge1!1.1\n"

    def test_validation(self):
        from pbx_connector.pbxadmin import spy_request
        ok = spy_request({"channel": "PJSIP/211-0000a1b2", "listener": "99100", "mode": "whisper",
                          "label": "Alice <x>"})
        self.assertEqual(ok, ("PJSIP/211-0000a1b2", "99100", "whisper", "Alice x"))
        for bad in ({"channel": "PJSIP/211-0000a1b2;x", "listener": "100"},
                    {"channel": "Local/211@x", "listener": "100"},
                    {"channel": "PJSIP/211-0000a1b2", "listener": "1 00"},
                    {"channel": "PJSIP/211-0000a1b2", "listener": "100", "mode": "record"},
                    {"channel": "PJSIP/100-0000a1b2", "listener": "100"}):
            with self.assertRaises(ValueError, msg=bad):
                spy_request(bad)

    def test_start(self):
        from pbx_connector.pbxadmin import PbxServices
        sent = []

        class FakeAmi:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def originate_async(self, channel, context, exten, callerid, timeout_ms, variables):
                sent.append((channel, context, exten, callerid, variables))
                return "id1"

        runner = FakeRunner(answers={"core show channels concise": self.CHANNELS})
        services = PbxServices(cfg(ami_user="pbx"), runner=runner, ami_factory=FakeAmi)
        code, res = services.handle("POST", "/pbx/spy", {}, {"channel": "PJSIP/211-0000a1b2",
                                                              "listener": "99100", "mode": "listen"})
        self.assertEqual(code, 200, res)
        self.assertEqual(sent[0][0], "Local/99100@ring-device/n")
        self.assertEqual(sent[0][1:3], ("call-spy", "s"))
        self.assertEqual(sent[0][4], {"DP_SPY_CHAN": "PJSIP/211-0000a1b2", "DP_SPY_OPTS": "qE"})
        code, res = services.handle("POST", "/pbx/spy", {}, {"channel": "PJSIP/212-0000ffff",
                                                              "listener": "99100"})
        self.assertEqual((code, res["error"]), (409, "that call has ended"))
        code, _res = services.handle("GET", "/pbx/spy", {}, None)
        self.assertEqual(code, 405)
