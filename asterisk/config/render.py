#!/usr/bin/env python3
# Copyright 2026 Sagar Dubal
# License: see repository LICENSE.
"""Render config/templates/*.tmpl into an output directory (default /etc/asterisk).

Replaces ${PBX_NAME} with the value from the env file. Only names that start with PBX_ are
touched, so Asterisk's own ${EXTEN} and similar stay as they are. A ${PBX_...} with no value
is an error. Output files are written 0600 when the template name contains "secret" markers
(auth/registration) or the env file is 0600, else 0644. Idempotent: unchanged files are not
rewritten. Stdlib only.

Usage: render.py --env /etc/pbx/pbx.env [--templates DIR] [--out DIR] [--dry-run]
"""
import argparse, os, re, sys

VAR = re.compile(r"\$\{(PBX_[A-Z0-9_]+)\}")
HERE = os.path.dirname(os.path.abspath(__file__))
PRIVATE = ("auth_custom", "registration_custom", "swanctl", "ipsec")


def load_env(path):
    env = {}
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise SystemExit(f"{path}:{n}: expected KEY=VALUE")
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def render(text, env, name="?"):
    missing = sorted({m for m in VAR.findall(text) if m not in env})
    if missing:
        raise SystemExit(f"{name}: no value for {', '.join(missing)}")
    return VAR.sub(lambda m: env[m.group(1)], text)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env", required=True)
    ap.add_argument("--templates", default=os.path.join(HERE, "templates"))
    ap.add_argument("--out", default="/etc/asterisk")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    env = load_env(a.env)
    changed = 0
    for name in sorted(os.listdir(a.templates)):
        if not name.endswith(".tmpl"):
            continue
        out_name = name[:-5]
        text = render(open(os.path.join(a.templates, name), encoding="utf-8").read(), env, name)
        dest = os.path.join(a.out, out_name)
        if os.path.exists(dest) and open(dest, encoding="utf-8").read() == text:
            print(f"unchanged {dest}")
            continue
        changed += 1
        print(f"{'would write' if a.dry_run else 'wrote'} {dest}")
        if a.dry_run:
            continue
        os.makedirs(a.out, exist_ok=True)
        mode = 0o600 if any(p in out_name for p in PRIVATE) else 0o644
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    print(f"{changed} file(s) {'to change' if a.dry_run else 'changed'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
