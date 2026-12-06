# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Client IP allow-lists (exact IPs or CIDR ranges) and a failed-token limiter."""

import collections
import ipaddress
import threading
import time


def _addr(ip):
    addr = ipaddress.ip_address(str(ip).strip())
    return addr.ipv4_mapped or addr if addr.version == 6 else addr


def ip_allowed(ip, entries):
    """True if ``ip`` is in one of ``entries`` ("192.0.2.20" or "10.0.0.0/16").
    Fail closed: an empty list, a bad IP or a bad entry allows nobody."""
    try:
        addr = _addr(ip)
    except ValueError:
        return False
    for entry in entries or ():
        try:
            if addr in ipaddress.ip_network(str(entry).strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def check_entries(entries):
    """Raise ValueError naming the first entry that is neither an IP nor a CIDR."""
    for entry in entries or ():
        try:
            ipaddress.ip_network(str(entry).strip(), strict=False)
        except ValueError:
            raise ValueError(f"{entry!r} is not an IP address or CIDR range") from None


class FailLimiter:
    """Sliding window per source IP: ``limit`` failures in ``window`` seconds
    -> blocked until the oldest one leaves the window. In memory only."""

    MAX_IPS = 10000

    def __init__(self, limit=10, window=300, clock=time.monotonic):
        self.limit, self.window, self.clock = int(limit), float(window), clock
        self.fails = {}
        self.lock = threading.Lock()

    def _recent(self, ip, now):
        q = self.fails.get(ip)
        while q and q[0] <= now - self.window:
            q.popleft()
        if q is not None and not q:
            del self.fails[ip]
        return q

    def blocked(self, ip):
        if self.limit <= 0:
            return False
        with self.lock:
            q = self._recent(ip, self.clock())
            return bool(q) and len(q) >= self.limit

    def fail(self, ip):
        if self.limit <= 0:
            return
        with self.lock:
            now = self.clock()
            if len(self.fails) >= self.MAX_IPS:
                for key in list(self.fails):
                    self._recent(key, now)
                if len(self.fails) >= self.MAX_IPS:  # still full: forget the oldest
                    self.fails.pop(next(iter(self.fails)))
            self.fails.setdefault(ip, collections.deque()).append(now)
