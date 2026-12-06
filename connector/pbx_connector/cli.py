# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Command line: pbx-connector <command>.

  run         poller + sender + recording server (systemd service)
  poll-once   one poll + flush, prints a summary (diagnostics / tests)
  agi-route   AGI: inbound routing          (called by bin/pbx-route.agi)
  agi-outcid  AGI: outbound caller ID       (called by bin/pbx-outcid.agi)
  agi-message AGI: SIP MESSAGE bridge         (called by bin/pbx-message.agi)
  agi-dialcode AGI: dial code -> a webhook and/or staff boards (bin/pbx-dialcode.agi)
  backfill    re-post historical CDRs: --since YYYY-MM-DD [--until YYYY-MM-DD]
  messaging-once  post spooled SIP messages + deliver the Odoo outbox once
  directory-sync  refresh the directory cache (+ LDAP if enabled) [--force]
  queues      print the FreePBX queue checklist from Odoo teams
  check       test Odoo reachability and token (no secrets printed)
  pbx-extensions  list FreePBX extensions as Odoo sees them (secrets hidden)
  pbx-status      phone board data (contacts, calls, trunks, GSM) as JSON
  pbx-health      health data (disk, fail2ban, failed logins, backlog) as JSON
"""

import argparse
import logging
import signal
import sys
import threading

import time

from . import agi, config, dialcode, messaging
from .directory import LdapDirectory, LdapError
from .cdr import CdrPoller
from .odoo import OdooClient, OdooError
from .pbxadmin import AdminError, PbxServices
from .queues import render
from .recordings import make_server
from .spool import Spool

_logger = logging.getLogger("pbx")


def _ami_factory(cfg):
    if not cfg.ami_user:
        return None
    from .ami import AMI

    return lambda: AMI(cfg.ami_host, cfg.ami_port, cfg.ami_user, cfg.ami_secret, timeout=5)


def cmd_run(cfg):
    client = OdooClient(cfg)
    poller = CdrPoller(cfg)
    # shared with the /pbx/health endpoint (same process)
    stats = {"started": time.time(), "cdr_last_poll": None, "cdr_last_error": ""}
    spool = Spool(cfg, client)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    server = None
    if not cfg.rec_admin_token:
        _logger.warning("[recordings] admin_token is empty: /c2c, /tts and /pbx/* refuse every request")
    if cfg.rec_secret or cfg.rec_admin_token:
        from .c2c import ClickToCall

        admin = PbxServices(cfg, ami_factory=_ami_factory(cfg), stats=stats)
        server = make_server(cfg, ClickToCall(cfg, client) if cfg.ami_user else None, admin)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        if cfg.botcall_bind:
            from . import botcall
            threading.Thread(target=botcall.serve, args=(cfg,), daemon=True).start()
        _logger.info("recording server on %s:%s", cfg.rec_bind, cfg.rec_port)
    if cfg.board_enabled and cfg.boards:
        from . import board

        board_server = board.make_server(cfg)
        threading.Thread(target=board_server.serve_forever, daemon=True).start()
        _logger.info("staff boards %s on %s:%s", ",".join(cfg.boards), cfg.board_bind, cfg.board_port)
    _logger.info("connector started; Odoo %s", cfg.base_url)
    messenger = messaging.Messenger(cfg, client) if cfg.messaging_enabled else None
    next_cdr = next_dir = 0.0
    while not stop.is_set():
        now = time.time()
        if messenger:
            try:
                messenger.post_spool()
                messenger.deliver_outbox()
            except Exception as e:
                _logger.error("messaging failed: %s", str(e)[:200])
        if (cfg.messaging_enabled or cfg.ldap_enabled) and now >= next_dir:
            next_dir = now + cfg.ldap_sync_minutes * 60
            try:
                _logger.info("directory sync %s", directory_sync(cfg, client))
            except (OdooError, LdapError, OSError) as e:
                next_dir = now + 60
                _logger.error("directory sync failed: %s", str(e)[:200])
        if now < next_cdr:
            stop.wait(cfg.msg_poll_seconds if messenger else 1)
            continue
        next_cdr = now + cfg.poll_seconds
        try:
            for payload in (poller.poll() if cfg.cdr_enabled else []):
                spool.put(payload)
            stats["cdr_last_poll"] = time.time()
            stats["cdr_last_error"] = ""
        except Exception as e:  # never die on a bad poll; log and retry
            stats["cdr_last_error"] = str(e)[:200]
            _logger.error("CDR poll failed: %s", str(e)[:200])
        try:
            sent, dead, left = spool.flush()
            if sent or dead:
                _logger.info("events sent=%s dead=%s pending=%s", sent, dead, left)
        except Exception as e:
            _logger.error("flush failed: %s", str(e)[:200])
        stop.wait(cfg.msg_poll_seconds if messenger else 1)
    if server:
        server.shutdown()
    return 0


def directory_sync(cfg, client, force=False):
    data = client.get("/pbx_telephony/directory", {}, cfg.event_timeout)
    if not data.get("people") and not force:
        raise OdooError("empty directory from Odoo; refusing to publish it")
    messaging.write_directory_cache(cfg, data)
    stats = {"people": len(data.get("people", [])), "groups": len(data.get("groups", []))}
    if cfg.ldap_enabled:
        stats["ldap"] = LdapDirectory(cfg).sync(data, force=force)
    return stats


def cmd_backfill(cfg, since, until=None):
    """Idempotent: Odoo skips calls it already has (linkedid)."""
    from .cdr import backfill_payloads, fetch_range

    if not since:
        print("backfill needs --since YYYY-MM-DD")
        return 2
    rows = fetch_range(cfg, since, until)
    payloads = backfill_payloads(cfg, rows)
    spool = Spool(cfg, OdooClient(cfg))
    for payload in payloads:
        spool.put(payload)
    sent = dead = 0
    while True:
        s, d, left = spool.flush()
        sent, dead = sent + s, dead + d
        if not left or not (s or d):
            break
    print(f"cdr_rows={len(rows)} calls={len(payloads)} sent={sent} dead={dead} pending={left}")
    return 0 if not left else 1


def cmd_poll_once(cfg):
    poller = CdrPoller(cfg)
    spool = Spool(cfg, OdooClient(cfg))
    calls = poller.poll()
    for payload in calls:
        spool.put(payload)
    sent, dead, left = spool.flush()
    print(f"finished_calls={len(calls)} sent={sent} dead={dead} pending={left} "
          f"waiting_linkedids={len(poller.state['pending'])}")
    return 0


def cmd_check(cfg):
    try:
        data = OdooClient(cfg).route("0000000000", "")
        print(f"Odoo OK: route reason={data.get('reason')}")
        return 0
    except OdooError as e:
        print(f"Odoo NOT OK: {e}")
        return 1


def cmd_pbx(cfg, command):
    """Diagnostics from a root shell (outside the service sandbox)."""
    import json

    services = PbxServices(cfg, ami_factory=_ami_factory(cfg))
    try:
        if command == "pbx-extensions":
            if not services.extensions:
                print("[pbxadmin] enabled = false")
                return 1
            for ext in services.extensions.list():
                ext["secret"] = "<set>" if ext["secret"] else ""
                print(json.dumps(ext))
            return 0
        reader = services.status_reader.status if command == "pbx-status" else \
            services.health_reader.health
        print(json.dumps(reader(), indent=1))
        return 0
    except AdminError as e:
        print(f"failed: {e}")
        return 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="pbx-connector")
    p.add_argument("command", choices=["run", "poll-once", "agi-route", "agi-outcid",
                                       "agi-message", "agi-dialcode", "messaging-once", "directory-sync",
                                       "backfill",
                                       "queues", "check", "pbx-extensions",
                                       "pbx-status", "pbx-health"])
    p.add_argument("--force", action="store_true")
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--config")
    p.add_argument("--format", default="markdown", choices=["markdown", "json"])
    args, _rest = p.parse_known_args(argv)
    cfg = config.load(args.config)
    if args.command.startswith("agi"):
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
        handler = {"agi-route": agi.route, "agi-outcid": agi.outbound_cid,
                   "agi-message": messaging.handle_agi,
                   "agi-dialcode": dialcode.handle}[args.command]
        handler(agi.AGI(), cfg)
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.command == "run":
        return cmd_run(cfg)
    if args.command == "poll-once":
        return cmd_poll_once(cfg)
    if args.command == "check":
        return cmd_check(cfg)
    if args.command == "messaging-once":
        m = messaging.Messenger(cfg, OdooClient(cfg))
        posted = m.post_spool()
        sent, offline = m.deliver_outbox()
        print(f"posted={posted} sent={sent} offline={offline}")
        return 0
    if args.command == "backfill":
        return cmd_backfill(cfg, args.since, args.until)
    if args.command.startswith("pbx-"):
        return cmd_pbx(cfg, args.command)
    if args.command == "directory-sync":
        print(directory_sync(cfg, OdooClient(cfg), force=args.force))
        return 0
    print(render(OdooClient(cfg).queues(), args.format))
    return 0


if __name__ == "__main__":
    sys.exit(main())
