import csv, os, re, tempfile, unittest
import gs_provision as g

class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        p = lambda n: os.path.join(self.d, n)
        with open(p("creds.csv"), "w", newline="") as f:
            w = csv.writer(f); w.writerow(["Extension", "Name", "SIP password"])
            w.writerow(["124", "Conference Room", "pw<&>124"]); w.writerow(["128", "Reception", "pw128"])
        with open(p("phones.csv"), "w", newline="") as f:
            w = csv.writer(f); w.writerow(["MAC", "Extension", "Site", "Name"])
            w.writerow(["00:0B:82:AA:BB:01", "124", "office", ""])
            w.writerow(["000b82aabb02", "128", "remote", "Front Desk"])
            w.writerow(["bad", "128", "office", ""]); w.writerow(["000b82aabb03", "999", "office", ""])
        with open(p("tpl.txt"), "w") as f:
            f.write("P34 = oldsecret\nP35 = 900\nP2 = adminpw\nP64 = auto\nP57 = 0\n")
        with open(p("s.ini"), "w") as f:
            f.write("[ldap]\npassword = ldappw\n")
        self.p = p

    def test_end_to_end(self):
        rc = g.main(["--phones", self.p("phones.csv"), "--credentials", self.p("creds.csv"),
                     "--template", self.p("tpl.txt"), "--template-all", "--secrets", self.p("s.ini"), "--out", self.p("out")])
        self.assertEqual(rc, 1)  # two bad rows skipped
        files = sorted(os.listdir(self.p("out")))
        self.assertEqual(files, ["cfg000b82aabb01.xml", "cfg000b82aabb02.xml"])
        a = open(self.p("out/cfg000b82aabb01.xml")).read()
        vals = dict(re.findall(r"<(P\d+)>(.*?)</\1>", a))
        self.assertEqual(vals["P35"], "124"); self.assertEqual(vals["P34"], "pw&lt;&amp;&gt;124")
        self.assertEqual(vals["P47"], "10.0.0.5:5060"); self.assertEqual(vals["P130"], "0")
        self.assertEqual(vals["P3"], "Conference Room"); self.assertEqual(vals["P64"], "auto"); self.assertEqual(vals["P57"], "0")
        self.assertNotIn("P2", vals)  # template admin password never copied
        self.assertEqual(vals["P8024"], "ldappw")
        b = dict(re.findall(r"<(P\d+)>(.*?)</\1>", open(self.p("out/cfg000b82aabb02.xml")).read()))
        self.assertEqual(b["P130"], "2"); self.assertEqual(b["P3"], "Front Desk")
        self.assertEqual(vals["P52"], "4"); self.assertEqual(vals["P8027"], "3")
        self.assertEqual(oct(os.stat(self.p("out")).st_mode & 0o777), "0o700")
        self.assertEqual(oct(os.stat(self.p("out/cfg000b82aabb01.xml")).st_mode & 0o777), "0o600")



class Minimal(T):
    def test_template_not_copied_without_flag(self):
        g.main(["--phones", self.p("phones.csv"), "--credentials", self.p("creds.csv"),
                "--template", self.p("tpl.txt"), "--out", self.p("o2")])
        v = dict(re.findall(r"<(P\d+)>(.*?)</\1>", open(self.p("o2/cfg000b82aabb01.xml")).read()))
        self.assertNotIn("P57", v); self.assertEqual(v["P64"], "auto"); self.assertNotIn("P8024", v)

if __name__ == "__main__":
    unittest.main()
