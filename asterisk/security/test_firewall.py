import os, subprocess, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "pbx-firewall.sh")


def run(env_text, **extra):
    d = tempfile.mkdtemp()
    path = os.path.join(d, "pbx.env")
    open(path, "w").write(env_text)
    env = dict(os.environ, PBX_ENV=path, PBX_FW_DRYRUN="1", **extra)
    return subprocess.run(["bash", SCRIPT], env=env, capture_output=True, text=True)


class T(unittest.TestCase):
    def test_v4_and_v6_chains(self):
        r = run("PBX_ALLOW_NETS=10.0.0.0/24 192.0.2.5\nPBX_ALLOW_NETS6=2001:db8::/32\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        v4, v6 = r.stdout.split("### ip6tables")
        self.assertIn("-A PBX-IN -s 10.0.0.0/24 -j RETURN", v4)
        self.assertNotIn("2001:db8", v4)
        self.assertIn("-A PBX-IN -s 2001:db8::/32 -j RETURN", v6)
        self.assertNotIn("10.0.0.0/24", v6)
        for part in (v4, v6):
            self.assertIn("--dport 5061 -j RETURN", part)
            self.assertIn("--dport 8089 -m conntrack --ctstate NEW -m hashlimit", part)
            self.assertIn("--dport 10000:20000 -j RETURN", part)
            self.assertIn("-A PBX-IN -j DROP\n", part)
            self.assertIn("-i lo -j RETURN", part)
            self.assertIn("ESTABLISHED,RELATED", part)
        self.assertIn("--icmpv6-type 135 -j RETURN", v6)
        self.assertNotIn("icmpv6", v4)

    def test_v6_allow_list_defaults_empty(self):
        r = run("PBX_ALLOW_NETS=10.0.0.0/24\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        v6 = r.stdout.split("### ip6tables")[1]
        self.assertNotIn("PBX-IN -s 10.", v6)
        self.assertEqual([l for l in v6.splitlines() if l.startswith("-A PBX-IN -s ") and "fe80" not in l], [])

    def test_bad_entry_stops_before_any_output(self):
        for env in ("PBX_ALLOW_NETS=10.0.0.0/24 10.0.0.999\n",
                    "PBX_ALLOW_NETS=10.0.0.0/24\nPBX_ALLOW_NETS6=2001:db8::/129\n",
                    "PBX_ALLOW_NETS=10.0.0.0/24;reboot\n",
                    "PBX_ALLOW_NETS=10.0.0.0/24\nPBX_ALLOW_PUBLIC_IPS=-j ACCEPT\n",
                    "PBX_ALLOW_NETS=10.0.0.0/24\nPBX_SIP_TLS_PORT=5061;x\n"):
            r = run(env)
            self.assertNotEqual(r.returncode, 0, env)
            self.assertEqual(r.stdout, "", env)

    def test_bad_entry_fails_before_real_apply_too(self):
        # not a dry run: the script must exit 1 at validation, before it touches iptables
        d = tempfile.mkdtemp()
        path = os.path.join(d, "pbx.env")
        open(path, "w").write("PBX_ALLOW_NETS=bogus\n")
        fake = os.path.join(d, "bin")
        os.mkdir(fake)
        marker = os.path.join(d, "called")
        for tool in ("iptables", "ip6tables", "iptables-restore", "ip6tables-restore"):
            open(os.path.join(fake, tool), "w").write(f"#!/bin/sh\ntouch {marker}\n")
            os.chmod(os.path.join(fake, tool), 0o755)
        env = dict(os.environ, PBX_ENV=path, PATH=fake + ":" + os.environ["PATH"])
        env.pop("PBX_FW_DRYRUN", None)
        r = subprocess.run(["bash", SCRIPT], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(marker))

    def test_missing_ip6tables_only_warns(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "pbx.env")
        open(path, "w").write("PBX_ALLOW_NETS=10.0.0.0/24\n")
        fake = os.path.join(d, "bin")
        os.mkdir(fake)
        log = os.path.join(d, "log")
        for tool in ("iptables", "iptables-restore"):
            open(os.path.join(fake, tool), "w").write(f"#!/bin/sh\necho {tool} \"$@\" >> {log}\ncat >/dev/null\n")
            os.chmod(os.path.join(fake, tool), 0o755)
        # a PATH with the fakes plus only the basics: no ip6tables
        bash_dir = os.path.dirname(subprocess.check_output(["which", "bash"], text=True).strip())
        env = dict(os.environ, PBX_ENV=path, PATH=f"{fake}:{bash_dir}:/usr/bin:/bin")
        env.pop("PBX_FW_DRYRUN", None)
        r = subprocess.run(["bash", SCRIPT], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ip6tables not found", r.stderr)
        self.assertIn("iptables-restore --noflush", open(log).read())


if __name__ == "__main__":
    unittest.main()
