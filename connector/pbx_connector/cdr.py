# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Turn FreePBX CDR legs into one Odoo call_event per call (linkedid).

Why polling and not AMI: CDR rows are the PBX's own final record (billsec,
disposition, recordingfile, did, userfield) and survive connector
restarts; the poller is restart-safe through a small state file.

Row discovery: FreePBX's cdr table has no auto-increment id, and a leg's
row is inserted when the leg ENDS with calldate = leg START. So we read a
sliding window (calldate >= now - lookback_hours), remember the
(uniqueid, sequence) keys already seen, and hold each linkedid until no new
leg has appeared for settle_seconds. Then the legs are aggregated and the
payload is handed to the spool.
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import voicemail as vm
from .extmap import desk_extension
from .mysqlcli import query

COLUMNS = (
    "calldate", "clid", "src", "dst", "dcontext", "channel", "dstchannel",
    "lastapp", "lastdata", "duration", "billsec", "disposition", "uniqueid",
    "userfield", "did", "recordingfile", "cnum", "outbound_cnum", "linkedid",
    "sequence",
)
DISPOSITIONS = {
    "ANSWERED": "answered",
    "NO ANSWER": "no_answer",
    "BUSY": "busy",
    "FAILED": "failed",
    "CONGESTION": "failed",
}
_DIAL_NUMBER = re.compile(r"(?:PJSIP|SIP|IAX2)/(?:[^/,@]+/)?(?:sip:)?\+?(\d{8,15})@?")


def _int(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


class CdrAggregator:
    def __init__(self, cfg):
        self.cfg = cfg

    # -- channel helpers -------------------------------------------------
    def trunk_of(self, channel):
        m = self.cfg.rx("trunk_channel_regex").match(channel or "")
        if not m:
            return ""
        gd = m.groupdict()
        if gd.get("dahdi"):
            return self.cfg.dahdi_trunk
        return gd.get("trunk") or ""

    def endpoint_of(self, channel):
        m = self.cfg.rx("endpoint_regex").match(channel or "")
        if not m:
            return ""
        gd = m.groupdict()
        return gd.get("ext") or gd.get("lext") or ""

    def is_matrix(self, trunk):
        # matrix_trunk empty = no Matrix (FXS gateways instead)
        return bool(trunk and self.cfg.matrix_trunk) and trunk.lower() == self.cfg.matrix_trunk.lower()

    def to_utc(self, local_str):
        dt = datetime.strptime(str(local_str)[:19], "%Y-%m-%d %H:%M:%S")
        dt = dt.replace(tzinfo=ZoneInfo(self.cfg.timezone))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def to_epoch(self, local_str):
        dt = datetime.strptime(str(local_str)[:19], "%Y-%m-%d %H:%M:%S")
        return int(dt.replace(tzinfo=ZoneInfo(self.cfg.timezone)).timestamp())

    def voicemail_ref(self, rows, vm_tag, caller):
        """The message this call left in [vm-fallback] (voicemail.py)."""
        leg = next((r for r in rows if (r.get("lastapp") or "").lower() == "voicemail"),
                   None) or rows[-1]
        try:
            start = self.to_epoch(leg["calldate"])
        except (KeyError, ValueError):
            start = None
        try:
            return vm.find_message(
                self.cfg, tag=vm_tag,
                lastdata=leg.get("lastdata") if (leg.get("lastapp") or "").lower() == "voicemail"
                else "",
                channel=leg.get("channel") or "", caller=caller,
                start_epoch=start, seconds=_int(leg.get("duration")),
            )
        except OSError:
            return ""

    def recording_path(self, row):
        name = (row.get("recordingfile") or "").strip()
        if not name:
            return ""
        mon = self.cfg.monitor_dir.rstrip("/") + "/"
        if name.startswith(mon):
            return name[len(mon):]
        if "/" in name:
            return name.lstrip("/")
        day = str(row["calldate"])[:10].replace("-", "/")
        return f"{day}/{name}"

    # -- aggregation -----------------------------------------------------
    def aggregate(self, rows):
        rows = sorted(rows, key=lambda r: (str(r["calldate"]), _int(r.get("sequence"))))
        first = rows[0]
        cfg = self.cfg
        src_trunk = self.trunk_of(first.get("channel"))
        src = (first.get("cnum") or first.get("src") or "").strip()
        analog_desk = (
            self.is_matrix(src_trunk)
            and bool(cfg.analog_ext_regex)
            and bool(cfg.rx("analog_ext_regex").match(src))
        )
        dst_trunk_rows = [r for r in rows if self.trunk_of(r.get("dstchannel"))]
        tags = []
        vm_tag = ""
        for r in rows:
            uf = (r.get("userfield") or "").strip()
            if uf.startswith("VM:"):
                vm_tag = uf  # [vm-fallback-done]: the message file
            elif uf and uf not in tags:
                tags.append(uf)
        gsm_tag = next((t for t in tags if t.upper().startswith("GSM")), "")

        if src_trunk and not analog_desk:
            direction = "inbound"
        elif dst_trunk_rows:
            direction = "outbound"
        else:
            direction = "internal"

        payload = {
            "uniqueid": first.get("linkedid") or first.get("uniqueid"),
            "direction": direction,
            "start": self.to_utc(first["calldate"]),
            "tags": ",".join(tags),
            "recording": next(
                (self.recording_path(r) for r in rows if (r.get("recordingfile") or "").strip()),
                "",
            ),
            "queue": next(
                ((r.get("lastdata") or "").split(",")[0] for r in rows
                 if (r.get("lastapp") or "").lower() == "queue"),
                "",
            ),
            "legs": len(rows),
        }

        if direction == "inbound":
            agent_rows = [
                r for r in rows
                if (r.get("disposition") or "").upper() == "ANSWERED"
                and self.endpoint_of(r.get("dstchannel"))
                and _int(r.get("billsec")) > 0
            ]
            voicemail = bool(vm_tag) or any(
                (r.get("lastapp") or "").lower() == "voicemail" for r in rows
            )
            agent = agent_rows[0] if agent_rows else None
            if voicemail and not agent:
                # the caller's message plays as the call's recording in Odoo
                ref = self.voicemail_ref(rows, vm_tag, src)
                if ref:
                    payload["recording"] = ref
                    payload["voicemail"] = ref
            rang = []
            for r in rows:
                ep = self.endpoint_of(r.get("dstchannel"))
                if not ep and self.is_matrix(self.trunk_of(r.get("dstchannel"))):
                    ep = re.sub(r"\D", "", r.get("dst") or "")  # analog port via Matrix
                if ep and ep not in rang:
                    rang.append(ep)
            did = (first.get("did") or "").strip()
            if not did and gsm_tag:
                did = re.sub(r"\D", "", gsm_tag)
            payload.update(
                {
                    "caller": src,
                    "callee": first.get("dst") or "",
                    "did": did or (first.get("dst") or ""),
                    "trunk": src_trunk,
                    "extension": desk_extension(self.endpoint_of(agent["dstchannel"]), cfg)
                    if agent else "",
                    "endpoint": self.endpoint_of(agent["dstchannel"]) if agent else "",
                    "rang": rang,
                    "answered": 1 if agent else 0,
                    "disposition": "answered" if agent
                    else ("voicemail" if voicemail else "no_answer"),
                    "duration": _int(agent["billsec"]) if agent else 0,
                    "ring_seconds": (_int(agent["duration"]) - _int(agent["billsec"]))
                    if agent else max(_int(r.get("duration")) for r in rows),
                }
            )
        elif direction == "outbound":
            leg = next(
                (r for r in dst_trunk_rows if (r.get("disposition") or "").upper() == "ANSWERED"),
                dst_trunk_rows[-1],
            )
            m = _DIAL_NUMBER.search(leg.get("lastdata") or "")
            number = m.group(1) if m else (leg.get("dst") or "")
            agent_ext = self.endpoint_of(first.get("channel")) or src
            disp = DISPOSITIONS.get((leg.get("disposition") or "").upper(), "failed")
            payload.update(
                {
                    "caller": number,
                    "callee": number,
                    "did": (leg.get("outbound_cnum") or "").strip()
                    or (re.sub(r"\D", "", gsm_tag) if gsm_tag else ""),
                    "trunk": self.trunk_of(leg.get("dstchannel")),
                    "extension": desk_extension(agent_ext, cfg),
                    "endpoint": agent_ext,
                    "answered": 1 if disp == "answered" else 0,
                    "disposition": disp,
                    "duration": _int(leg.get("billsec")) if disp == "answered" else 0,
                    "ring_seconds": _int(leg.get("duration")) - _int(leg.get("billsec")),
                }
            )
            if src_trunk:  # analog desk on the Matrix going out via Plivo/GSM
                payload["tags"] = ",".join(filter(None, [payload["tags"], "MATRIX-DESK"]))
        else:
            answered = [r for r in rows if (r.get("disposition") or "").upper() == "ANSWERED"]
            payload.update(
                {
                    "caller": src,
                    "callee": first.get("dst") or "",
                    "did": "",
                    "trunk": src_trunk,
                    "extension": desk_extension(self.endpoint_of(first.get("channel")) or src, cfg),
                    "endpoint": self.endpoint_of(first.get("channel")) or src,
                    "answered": 1 if answered else 0,
                    "disposition": "answered" if answered else "no_answer",
                    "duration": _int(answered[0]["billsec"]) if answered else 0,
                    "ring_seconds": (_int(answered[0]["duration"]) - _int(answered[0]["billsec"]))
                    if answered else 0,
                }
            )
        if gsm_tag:
            payload["line"] = "gsm"
        return payload


class CdrPoller:
    """Discovers finished calls. State: seen leg keys + pending linkedids."""

    def __init__(self, cfg, fetch=None, now=time.time):
        self.cfg = cfg
        self.agg = CdrAggregator(cfg)
        self.fetch = fetch or self._fetch_mysql
        self.now = now
        self.path = os.path.join(cfg.state_dir, "cdr_state.json")
        self.state = {"seen": {}, "pending": {}, "initialized": False}
        if os.path.exists(self.path):
            with open(self.path) as fh:
                self.state = json.load(fh)

    def save(self):
        os.makedirs(self.cfg.state_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.path)

    def _fetch_mysql(self):
        since = datetime.now(ZoneInfo(self.cfg.timezone)) - timedelta(
            hours=self.cfg.lookback_hours
        )
        return fetch_range(self.cfg, since.strftime("%Y-%m-%d %H:%M:%S"))

    @staticmethod
    def key(row):
        return f"{row.get('uniqueid')}|{row.get('sequence')}"

    def poll(self):
        """One round. Returns the list of finished call payloads."""
        now = self.now()
        rows = self.fetch()
        seen, pending = self.state["seen"], self.state["pending"]
        if not self.state.get("initialized"):
            # First start: do not replay history already in the window.
            for r in rows:
                seen[self.key(r)] = now
            self.state["initialized"] = True
            self.save()
            return []
        for r in rows:
            k = self.key(r)
            if k in seen:
                continue
            seen[k] = now
            lid = r.get("linkedid") or r.get("uniqueid")
            entry = pending.setdefault(lid, {"rows": [], "last_new": now})
            entry["rows"].append({c: r.get(c) for c in COLUMNS})
            entry["last_new"] = now
        done = []
        for lid in list(pending):
            entry = pending[lid]
            if now - entry["last_new"] >= self.cfg.settle_seconds:
                done.append(self.agg.aggregate(entry["rows"]))
                del pending[lid]
        horizon = now - (self.cfg.lookback_hours + 1) * 3600
        for k in [k for k, t in seen.items() if t < horizon]:
            del seen[k]
        self.save()
        return done


def fetch_range(cfg, since, until=None, runner=None):
    """CDR rows with since <= calldate (< until), local PBX time strings."""
    for value in (since, until):
        if value and not re.match(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$", value):
            raise ValueError(f"bad date {value!r}")
    cols = ", ".join(f"`{c}`" for c in COLUMNS)
    where = f"calldate >= '{since}'" + (f" AND calldate < '{until}'" if until else "")
    sql = f"SELECT {cols} FROM `{cfg.db_table}` WHERE {where} ORDER BY calldate, sequence"
    return query(cfg, sql, runner=runner) if runner else query(cfg, sql)


def backfill_payloads(cfg, rows):
    """Group historical rows by linkedid and aggregate (marked backfill)."""
    groups = {}
    for r in rows:
        groups.setdefault(r.get("linkedid") or r.get("uniqueid"), []).append(r)
    agg = CdrAggregator(cfg)
    out = []
    for legs in groups.values():
        payload = agg.aggregate(legs)
        payload["backfill"] = 1
        out.append(payload)
    return out
