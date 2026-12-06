# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Read-only MySQL access through the `mysql` client (no Python driver).

The password goes into a 0600 temp defaults file, never on the command
line (it would show in `ps`).
"""

import os
import subprocess
import tempfile


class MySQLError(Exception):
    pass


def _unescape(value):
    if value == "NULL":
        return None
    return (
        value.replace("\\\\", "\x00").replace("\\t", "\t").replace("\\n", "\n")
        .replace("\\0", "").replace("\x00", "\\")
    )


def parse_batch(output):
    """Parse `mysql --batch` output (header line + TSV rows) to dicts."""
    lines = output.splitlines()
    if not lines:
        return []
    header = lines[0].split("\t")
    return [dict(zip(header, map(_unescape, line.split("\t")))) for line in lines[1:]]


def query(cfg, sql, runner=subprocess.run):
    fd, path = tempfile.mkstemp(prefix="pbx-my-", suffix=".cnf")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write("[client]\n")
            fh.write(f"host={cfg.db_host}\nport={cfg.db_port}\n")
            if cfg.db_user:
                fh.write(f"user={cfg.db_user}\n")
            if cfg.db_password:
                fh.write(f"password={cfg.db_password}\n")
        proc = runner(
            [cfg.mysql_bin, f"--defaults-extra-file={path}", "--batch",
             "--default-character-set=utf8mb4", cfg.db_name, "-e", sql],
            capture_output=True, text=True, timeout=60,
        )
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if proc.returncode != 0:
        raise MySQLError((proc.stderr or "mysql failed").strip().splitlines()[-1][:200])
    return parse_batch(proc.stdout)
