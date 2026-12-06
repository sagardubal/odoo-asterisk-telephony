# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import unittest
from urllib.parse import parse_qs

from pbx_connector.gateway import (
    Dinstar, GatewayError, GatewayService, display_name, from_config, hexenc)


class FakeDinstar:
    """Just enough of the DAG2000 web UI (as seen on the real units)."""

    def __init__(self, ports=24):
        self.ports = {}  # index -> (number, name, secret)
        self.page = 0
        self.logins = 0
        self.size = ports
        self.posts = []

    def connection(self):
        return FakeConn(self)

    def handle(self, method, path, body, cookie):
        form = {k: v[0] for k, v in parse_qs(body or "", keep_blank_values=True).items()}
        if path == "/Login.htm":
            return 200, "", "", '<input id="verificationCode" value="L-1">'
        if path == "/goform/IADIdentityAuth":
            if not cookie:
                return 403, "", "", "Need Cookie!"
            if form.get("username") == hexenc("admin") and form.get("password") == hexenc("admin"):
                self.logins += 1
                return 302, "https://x/Frame.htm", f"devckie=s{self.logins}; path=/", ""
            return 302, "https://x/Login.htm", "", ""
        if cookie != f"devckie=s{self.logins}" or not self.logins:
            return 302, "https://x/Login.htm", "", ""
        vc = '<input id="verificationCode" value="V-9">'
        if method == "POST":
            self.posts.append((path, form))
            if form.get("verificationCode") != "V-9":
                return 302, "https://x/SetFail.htm", "", ""
        if path == "/PortAdd.htm":
            used = "".join("1" if i in self.ports else "0" for i in range(self.size))
            return 200, "", "", f"{vc}<body onLoad=\"MM_callJS('no', '{self.size}','{used}','1')\">"
        if path == "/Port.htm":
            # like the device: row ids restart at 0 per page, checkbox = real port
            rows = "".join(
                f"<tr id='idPort{i % 16}' align='center'><td><input name='PortEnable{i}'></td>"
                f"<td id='idPrimDisplayName{i % 16}'>{self.ports[i][1]}</td>"
                f"<td id='idPrimSipAcc{i % 16}'>{self.ports[i][0]}</td></tr>"
                for i in range(self.page * 16, min(self.page * 16 + 16, self.size)) if i in self.ports)
            return 200, "", "", vc + rows
        if path == "/goform/EiaPortPageChange":
            self.page = int(form["page"])
            return 302, "https://x/Port.htm", "", ""
        if path == "/goform/EiaPortGoClear":
            for k in form:
                if k.startswith("PortEnable"):
                    idx = int(k[len("PortEnable"):])
                    if idx // 16 != self.page:
                        return 302, "https://x/SetFail.htm", "", ""
                    self.ports.pop(idx, None)
            return 302, "https://x/Port.htm", "", ""
        if path == "/goform/EiaPortAdd":
            idx = int(form["Port"])
            name = form["PrimDisplayName"]
            if idx in self.ports or not name.isalnum() or "AutodialDelayTime" in form:
                return 302, "https://x/SetFail.htm", "", ""
            secret = bytes.fromhex(form["PrimAuthPswd"][2:]).decode()
            self.ports[idx] = (form["PrimAcnt"], name, secret)
            return 302, "https://x/Port.htm", "", ""
        return 404, "", "", ""


class FakeConn:
    def __init__(self, dev):
        self.dev = dev

    def request(self, method, path, body=None, headers=None):
        self.result = self.dev.handle(method, path, body, (headers or {}).get("Cookie", ""))

    def getresponse(self):
        return FakeResp(*self.result)

    def close(self):
        pass


class FakeResp:
    def __init__(self, status, location, cookie, body):
        self.status, self._h, self._body = status, {"Location": location, "Set-Cookie": cookie}, body

    def read(self):
        return self._body.encode()

    def getheader(self, name):
        return self._h.get(name) or None


def make(dev=None, password="admin"):
    dev = dev or FakeDinstar()
    return dev, Dinstar("u1", "10.0.9.2", "admin", password, connection_factory=dev.connection)


class TestHelpers(unittest.TestCase):
    def test_hexenc(self):
        self.assertEqual(hexenc("admin"), "0x61646d696e")
        self.assertEqual(hexenc(""), "")

    def test_display_name(self):
        self.assertEqual(display_name("Pat Owner", "101"), "PatOwner")
        self.assertEqual(display_name("  ", "101"), "101")
        self.assertEqual(len(display_name("x" * 40, "1")), 31)

    def test_from_config(self):
        gws = from_config({"unit1": {"host": "10.0.9.2", "password": "p"}, "Bad Key": {"host": "x"},
                           "nohost": {}})
        self.assertEqual(list(gws), ["unit1"])
        self.assertEqual(gws["unit1"].ports, 24)


class TestDinstar(unittest.TestCase):
    def test_add_free_port_logs_in_once(self):
        dev, gw = make()
        gw.set_port(3, "101", "s3cretABC123", "Pat Owner")
        self.assertEqual(dev.ports[3], ("101", "PatOwner", "s3cretABC123"))
        gw.set_port(4, "102", "s3cretABC124", "Pam")
        self.assertEqual(dev.logins, 1)

    def test_reassign_clears_on_the_right_page(self):
        dev, gw = make()
        dev.ports[20] = ("444", "Test444", "old")
        gw.set_port(20, "105", "newsecret123", "Dan Owner")
        self.assertEqual(dev.ports[20][0], "105")
        clears = [f for p, f in dev.posts if p == "/goform/EiaPortGoClear"]
        self.assertEqual(clears[0]["page"], "1")

    def test_clear_only(self):
        dev, gw = make()
        dev.ports[0] = ("221", "Test221", "x")
        gw.set_port(0, "", "", "")
        self.assertNotIn(0, dev.ports)

    def test_read_ports_both_pages(self):
        dev, gw = make()
        dev.ports[0] = ("221", "Test221", "x")
        dev.ports[23] = ("244", "Test244", "x")
        ports = gw.read_ports()
        self.assertEqual(len(ports), 24)
        self.assertEqual(ports[0]["number"], "221")
        self.assertEqual(ports[23]["name"], "Test244")
        self.assertEqual(ports[5]["number"], "")

    def test_wrong_password(self):
        _dev, gw = make(password="nope")
        with self.assertRaises(GatewayError):
            gw.set_port(0, "101", "abc123abc123", "x")

    def test_session_expiry_relogin(self):
        dev, gw = make()
        gw.set_port(1, "101", "abc123abc123", "A")
        dev.logins += 1  # device forgot our session
        gw.set_port(2, "102", "abc123abc124", "B")
        self.assertIn(2, dev.ports)


class TestService(unittest.TestCase):
    def setUp(self):
        self.dev, gw = make()
        self.secrets = {"101": "abc123abc123"}
        self.svc = GatewayService({"u1": gw}, lambda n: self.secrets.get(n, ""))

    def test_set_uses_freepbx_secret(self):
        res = self.svc.set_port({"gateway": "u1", "port": 2, "number": "101", "name": "Pat"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.dev.ports[2][2], "abc123abc123")

    def test_rejects(self):
        for body, msg in (({"gateway": "zz", "port": 1, "number": "101"}, "unknown"),
                          ({"gateway": "u1", "port": 24, "number": "101"}, "port must"),
                          ({"gateway": "u1", "port": 1, "number": "1x"}, "bad number"),
                          ({"gateway": "u1", "port": 1, "number": "999"}, "not on FreePBX")):
            with self.assertRaisesRegex(GatewayError, msg):
                self.svc.set_port(body)

    def test_list(self):
        self.dev.ports[0] = ("221", "Test221", "x")
        rows = self.svc.list()
        self.assertTrue(rows[0]["reachable"])
        self.assertEqual(rows[0]["port_list"][0]["number"], "221")


if __name__ == "__main__":
    unittest.main()


class TestGatewayTLS(unittest.TestCase):
    """Fingerprint pinning and the TLS floor, against a real local TLS server."""

    @classmethod
    def setUpClass(cls):
        import hashlib, shutil, socket, ssl, subprocess, tempfile, threading
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl not found")
        cls.tmp = tempfile.mkdtemp()
        key, crt = cls.tmp + "/k.pem", cls.tmp + "/c.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                        "-out", crt, "-days", "2", "-subj", "/CN=gw.test"], check=True, capture_output=True)
        der = ssl.PEM_cert_to_DER_cert(open(crt).read())
        cls.fp = hashlib.sha256(der).hexdigest()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(crt, key)
        cls.srv = socket.socket()
        cls.srv.bind(("127.0.0.1", 0))
        cls.srv.listen(5)
        cls.port = cls.srv.getsockname()[1]

        def serve():
            while True:
                try:
                    conn, _ = cls.srv.accept()
                    tls = ctx.wrap_socket(conn, server_side=True)
                    tls.recv(4096)
                    tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                    tls.close()
                except OSError:
                    if cls.srv.fileno() == -1:
                        return

        threading.Thread(target=serve, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def _gw(self, **kw):
        from pbx_connector.gateway import Dinstar
        return Dinstar("u1", "127.0.0.1", "admin", "x", port=self.port, timeout=3, **kw)

    def test_pin_match_and_colons(self):
        gw = self._gw(cert_sha256=":".join(self.fp[i:i + 2].upper() for i in range(0, 64, 2)))
        status, _loc, _c, body = gw._request("GET", "/")
        self.assertEqual((status, body), (200, "ok"))

    def test_pin_mismatch_refused(self):
        from pbx_connector.gateway import GatewayError
        with self.assertRaises(GatewayError):
            self._gw(cert_sha256="0" * 64)._request("GET", "/")

    def test_no_pin_still_connects(self):
        self.assertEqual(self._gw()._request("GET", "/")[0], 200)

    def test_bad_pin_text_rejected(self):
        with self.assertRaises(ValueError):
            self._gw(cert_sha256="abc")

    def test_tls_floor(self):
        import ssl
        from pbx_connector.gateway import tls_context
        self.assertEqual(tls_context().minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertNotEqual(tls_context(legacy=True).minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_from_config_reads_keys(self):
        gws = from_config({"u1": {"host": "h", "gateway_cert_sha256": "AB" * 32, "gateway_legacy_tls": "yes"}})
        self.assertEqual((gws["u1"].cert_sha256, gws["u1"].legacy_tls), ("ab" * 32, True))
