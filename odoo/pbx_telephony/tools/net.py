# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""IP allow-list entries: exact addresses or CIDR ranges."""

import ipaddress


def parse_entries(text):
    """"a, b" -> ["a", "b"] (comma separated, blanks dropped)."""
    return [e.strip() for e in (text or "").split(",") if e.strip()]


def valid_entry(entry):
    try:
        ipaddress.ip_network(entry.strip(), strict=False)
    except ValueError:
        return False
    return True


def ip_in(ip, entries):
    """True if ``ip`` is in one of ``entries`` (IPs or CIDR ranges). A bad IP
    or bad entry never matches."""
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    for entry in entries:
        try:
            if addr in ipaddress.ip_network(entry.strip(), strict=False):
                return True
        except ValueError:
            continue
    return False
