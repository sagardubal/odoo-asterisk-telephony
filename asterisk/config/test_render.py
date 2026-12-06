import os, subprocess, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import render


class T(unittest.TestCase):
    def test_all_templates_render_with_example_env(self):
        out = tempfile.mkdtemp()
        self.assertEqual(render.main(["--env", os.path.join(HERE, "example.env"), "--out", out]), 0)
        for name in os.listdir(out):
            text = open(os.path.join(out, name)).read()
            self.assertNotRegex(text, r"\$\{PBX_[A-Z0-9_]+\}", name)
        self.assertEqual(oct(os.stat(os.path.join(out, "pjsip.auth_custom_post.conf")).st_mode & 0o777), "0o600")
        # Asterisk variables survive
        self.assertIn("${EXTEN}", open(os.path.join(out, "extensions_custom.conf")).read())

    def test_dialplan_contexts_exist(self):
        """Contexts that connector/ASTERISK-CONTRACT.md lists are in the rendered dialplan."""
        import re
        out = tempfile.mkdtemp()
        render.main(["--env", os.path.join(HERE, "example.env"), "--out", out])
        text = ""
        for n in ("extensions_custom.conf", "extensions_pbx_custom.conf"):
            text += open(os.path.join(out, n)).read() + "\n"
        ctx = set(re.findall(r"^\[([A-Za-z0-9_.-]+)\]", text, re.M))
        required = {"from-trunk", "ring-device", "vm-fallback", "vm-fallback-done", "c2c", "call-spy", "call-record",
                    "outcid", "from-gateway"}
        optional = {"ring-person", "away", "messages", "botcall-voice", "pickup", "mobile-leg"}
        self.assertEqual(required - ctx, set())
        self.assertEqual(optional - ctx, set())
        # the include lines point at files that exist or are written by the connector
        self.assertIn("#include extensions_pbx_custom.conf", text)
        self.assertIn("#tryinclude extensions_pbx_pickup.conf", text)
        # c2c matches what connector/pbx_connector/c2c.py sends and listens for
        self.assertIn("UserEvent(PbxC2C,ID: ${DP_C2C_ID},Status: CONNECTING)", text)
        self.assertIn("Status: NOCONFIRM", text)
        # the inbound context calls the routing AGI and then the AstDB table
        self.assertIn("pbx-route.agi,${FILTER(0-9+,${CALLERID(num)})},${EXTEN}", text)
        self.assertIn("${DB(PBX/did/${DP_K})}", text)
        # the extension that Odoo sends is filtered to digits before it is dialled
        self.assertIn("Local/${FILTER(0-9,${DP_EXTENSION})}@from-queue/n", text)
        self.assertNotIn("Local/${DP_EXTENSION}", text)

    def test_missing_variable_fails(self):
        with self.assertRaises(SystemExit):
            render.render("x ${PBX_NOPE}", {}, "t")

    def test_idempotent(self):
        out = tempfile.mkdtemp(); env = os.path.join(HERE, "example.env")
        render.main(["--env", env, "--out", out])
        r = subprocess.run([sys.executable, os.path.join(HERE, "render.py"), "--env", env, "--out", out], capture_output=True, text=True)
        self.assertIn("0 file(s) changed", r.stdout)

    def test_every_template_var_is_in_example_env(self):
        env = render.load_env(os.path.join(HERE, "example.env"))
        for n in os.listdir(os.path.join(HERE, "templates")):
            for v in render.VAR.findall(open(os.path.join(HERE, "templates", n)).read()):
                self.assertIn(v, env, f"{n}: {v}")


if __name__ == "__main__":
    unittest.main()
