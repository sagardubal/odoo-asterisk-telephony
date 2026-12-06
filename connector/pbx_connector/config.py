# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Configuration (/etc/pbx-connector.ini, root-only, mode 0600)."""

import configparser
import os
import re
from dataclasses import dataclass, field

from .netacl import check_entries

DEFAULT_PATH = "/etc/pbx-connector.ini"


@dataclass
class Config:
    # [odoo]
    base_url: str = "https://odoo.example.com"
    token: str = ""
    route_timeout: float = 0.8
    event_timeout: float = 10.0
    verify_tls: bool = True
    # [routing]
    default_queue: str = ""
    # box of [vm-fallback] (DP_VM_BOX); empty = the dialplan's 490,
    # "off" = hang up instead
    voicemail_box: str = "490"
    browser_ext_regex: str = r"^99(\d{3})\d?$"
    analog_ext_regex: str = r"^3\d\d$"
    analog_offset: int = 200
    cid_format: str = "e164_noplus"  # e164 | e164_noplus | national
    # Country calling code without "+" (e.g. "44"): used by cid_format national
    # and for the number dialled when forwarding. Empty = dial international.
    default_country_code: str = ""
    # Which forwarding / ring-mode mobiles are accepted, as digits without "+".
    # Default: any E.164 number. India only: ^91[6-9]\d{9}$
    forward_number_regex: str = r"^[1-9]\d{7,14}$"
    record_owner_leg: bool = True
    # [cdr]
    cdr_enabled: bool = True
    mysql_bin: str = "/usr/bin/mysql"
    db_host: str = "localhost"
    db_port: int = 3306
    db_user: str = ""
    db_password: str = ""
    db_name: str = "asteriskcdrdb"
    db_table: str = "cdr"
    poll_seconds: int = 10
    settle_seconds: int = 120
    lookback_hours: int = 6
    timezone: str = "UTC"
    trunk_channel_regex: str = (
        r"^(?:PJSIP|SIP|IAX2)/(?P<trunk>Plivo|Matrix|GSM[\w]*)-|^(?P<dahdi>DAHDI)/"
    )
    dahdi_trunk: str = "Matrix"
    matrix_trunk: str = "Matrix"
    endpoint_regex: str = r"^(?:PJSIP|SIP)/(?P<ext>\d{2,8})-|^Local/(?P<lext>\d{2,8})@"
    # [state]
    state_dir: str = "/var/lib/pbx-connector"
    # [botcall] outbound calls started by an external AI voice bot, botcall.py;
    # empty bind = off
    botcall_bind: str = ""
    botcall_allowed_ips: list = field(default_factory=list)
    botcall_result_url: str = ""
    botcall_fixed_number: str = ""  # digits (E.164 without +); "" = a number is required
    botcall_allow_other_numbers: bool = False
    botcall_trunk: str = "carrier"
    botcall_dial_prefix: str = ""
    botcall_cid: str = ""
    botcall_context: str = "botcall-voice"
    botcall_ring_timeout: int = 40
    botcall_per_hour: int = 6
    botcall_per_day: int = 30
    botcall_per_number: int = 3
    botcall_asterisk_bin: str = "/usr/sbin/asterisk"
    # [fwdsync]
    fwdsync_outcid_did_prefix: str = ""  # only DIDs with this prefix set an outgoing caller ID
    # [recordings]
    rec_bind: str = "127.0.0.1"
    rec_port: int = 8765
    rec_secret: str = ""  # signs recording URLs only
    rec_admin_token: str = ""  # header X-PBX-Connector-Token for /c2c, /tts, /pbx/*
    rec_allowed_ips: list = field(default_factory=list)  # IPs or CIDR ranges
    rec_fail_limit: int = 10  # failed token / signature checks per IP ...
    rec_fail_window: int = 300  # ... within this many seconds -> HTTP 429
    rec_max_ttl: int = 300
    monitor_dir: str = "/var/spool/asterisk/monitor"
    # voicemail messages served as recordings (voicemail.py); boxes as
    # "490" or "490@context". Empty = the routing voicemail_box (else 490).
    voicemail_dir: str = "/var/spool/asterisk/voicemail"
    voicemail_boxes: list = field(default_factory=list)
    # [messaging]
    messaging_enabled: bool = False
    msg_spool_dir: str = "/var/spool/pbx-connector/messages"
    directory_cache: str = "/var/spool/pbx-connector/directory.json"
    msg_poll_seconds: int = 2
    sip_domain: str = "pbx.example.com"
    desk_ext_regex: str = r"^(1\d\d)$"
    # [ami]
    ami_host: str = "127.0.0.1"
    ami_port: int = 5038
    ami_user: str = ""
    ami_secret: str = ""
    # [c2c] click-to-call (served by the recording server, same token/IPs)
    c2c_context: str = "c2c"
    c2c_desk_timeout: int = 30
    c2c_customer_timeout: int = 60
    c2c_max_call: int = 7200  # seconds a connected call may last before we stop waiting
    # ordered targets, announcement (flite TTS), press 1 on mobile legs
    c2c_mobile_confirm: bool = False  # off: no press 1
    c2c_tts_dir: str = "/var/lib/asterisk/sounds/tts"
    c2c_tts_voice: str = "slt"
    c2c_flite: str = "/usr/bin/flite"
    c2c_sox: str = "/usr/bin/sox"
    # [ldap]
    ldap_enabled: bool = False
    ldap_uri: str = "ldapi:///"
    ldap_base_dn: str = "dc=example,dc=com"
    ldap_sync_minutes: int = 15
    ldap_max_shrink_pct: int = 50
    # [ldap] extra_codes: "521 = Pantry: Bell" lines (codes that are not board dial codes)
    ldap_extra_codes: dict = field(default_factory=dict)
    # [pbxadmin] Odoo is the master for extensions (pbxadmin.py). Off until
    # the FreePBX side is checked; status/health/ldap-reader work regardless.
    pbxadmin_enabled: bool = False
    php_bin: str = "/usr/bin/php"
    ext_helper: str = ""  # default: <install dir>/bin/pbx-ext.php
    fwconsole_bin: str = "/usr/sbin/fwconsole"
    asterisk_bin: str = "/usr/sbin/asterisk"
    # the service runs sandboxed (ProtectSystem=strict); FreePBX writes all
    # over /etc/asterisk, so the PHP helper and fwconsole run outside it
    admin_wrapper: str = "systemd-run --quiet --wait --pipe --collect"
    reload_debounce: float = 3.0
    desk_message_context: str = "messages"
    desk_max_contacts: int = 3
    browser_max_contacts: int = 1
    # extra sip keywords for browser (WebRTC) extensions, as on the live
    # 99xxx: webrtc=yes (Asterisk then defaults DTLS/ICE/AVPF itself).
    # direct_media=no is always added (pbxadmin.FORCED_SETTINGS) unless the
    # ini names direct_media itself: the live box runs no direct media.
    # qualifyfreq=0: no OPTIONS qualify on browser
    # phones. A background Odoo tab misses the 3 s qualify, the contact goes
    # Unreachable for minutes and calls skip it; the WebSocket closing
    # already removes the contact when the tab goes away.
    browser_settings: str = "webrtc=yes, direct_media=no, qualifyfreq=0"
    # extra sip keywords for new desk / softphone (PJSIP) extensions
    desk_settings: str = "direct_media=no"
    recording: str = "force"
    ldap_reader_file: str = "/root/pbx-ldap-reader.txt"
    # [status] what the phone board / health check report
    status_trunks: list = field(default_factory=lambda: ["Plivo", "Matrix"])
    gsm_registration: str = "gsm-gateway-reg"
    # [health]
    spool_path: str = "/var/spool/asterisk"
    security_log: str = "/var/log/asterisk/fail2ban"
    fail2ban_bin: str = "/usr/bin/fail2ban-client"
    # [notify] signed notification webhook (alerts, dial codes; dialcode.py).
    # The secret must be in the AGI ini (the AGI runs as asterisk).
    notify_url: str = ""
    notify_secret: str = ""
    notify_timeout: float = 6.0
    notify_verify_tls: bool = True
    # [dialcodes] code -> DialCode (dialcode.parse_codes)
    dialcodes: dict = field(default_factory=dict)
    # [board] staff boards (board.py): dial-code messages on a screen.
    # The AGI writes the spool, the service serves the pages on the LAN.
    board_enabled: bool = False
    board_bind: str = "127.0.0.1"
    board_port: int = 8780
    board_allowed_ips: list = field(default_factory=lambda: ["10.0.0.0/16"])
    board_key: str = ""
    board_spool_dir: str = "/var/spool/pbx-connector/board"
    board_auto_clear_minutes: int = 60
    board_remind_minutes: int = 3
    board_late_minutes: int = 10
    board_retention_days: int = 30
    # [board:<name>] title = ...  -> {name: title}
    boards: dict = field(default_factory=dict)
    # [gateway:<key>] Dinstar FXS gateways (gateway.py): host, user, password, ports
    gateways: dict = field(default_factory=dict)

    # compiled helpers
    def rx(self, name):
        cache = self.__dict__.setdefault("_rx", {})
        if name not in cache:
            cache[name] = re.compile(getattr(self, name), re.IGNORECASE)
        return cache[name]


def load(path=None):
    path = path or os.environ.get("PBX_CONNECTOR_INI", DEFAULT_PATH)
    cp = configparser.ConfigParser(interpolation=None)
    if not cp.read(path):
        raise SystemExit(f"pbx-connector: cannot read config {path}")
    c = Config()

    def get(section, key, attr=None, conv=str):
        if cp.has_option(section, key):
            raw = cp.get(section, key)
            if conv is bool:
                val = raw.strip().lower() in ("1", "true", "yes", "on")
            elif conv is list:
                val = [x.strip() for x in raw.split(",") if x.strip()]
            else:
                val = conv(raw)
            setattr(c, attr or key, val)

    get("odoo", "base_url")
    get("odoo", "token")
    get("odoo", "route_timeout_ms", "route_timeout", lambda v: int(v) / 1000.0)
    get("odoo", "event_timeout", conv=float)
    get("odoo", "verify_tls", conv=bool)
    for key in ("default_queue", "voicemail_box", "browser_ext_regex",
                "analog_ext_regex", "cid_format", "default_country_code",
                "forward_number_regex"):
        get("routing", key)
    get("routing", "analog_offset", conv=int)
    get("routing", "record_owner_leg", conv=bool)
    for key in ("mysql_bin", "db_host", "db_user", "db_password", "db_name",
                "db_table", "timezone", "trunk_channel_regex", "dahdi_trunk",
                "matrix_trunk", "endpoint_regex"):
        get("cdr", key)
    get("cdr", "enabled", "cdr_enabled", bool)
    for key in ("db_port", "poll_seconds", "settle_seconds", "lookback_hours"):
        get("cdr", key, conv=int)
    get("state", "dir", "state_dir")
    get("recordings", "bind", "rec_bind")
    get("recordings", "port", "rec_port", int)
    get("recordings", "secret", "rec_secret")
    get("recordings", "admin_token", "rec_admin_token")
    get("recordings", "allowed_ips", "rec_allowed_ips", list)
    get("recordings", "fail_limit", "rec_fail_limit", int)
    get("recordings", "fail_window", "rec_fail_window", int)
    get("recordings", "max_ttl", "rec_max_ttl", int)
    get("recordings", "monitor_dir")
    get("recordings", "voicemail_dir")
    get("recordings", "voicemail_boxes", conv=list)
    get("messaging", "enabled", "messaging_enabled", bool)
    get("messaging", "spool_dir", "msg_spool_dir")
    get("messaging", "directory_cache")
    get("messaging", "poll_seconds", "msg_poll_seconds", int)
    get("messaging", "sip_domain")
    get("messaging", "desk_ext_regex")
    get("ami", "host", "ami_host")
    get("ami", "port", "ami_port", int)
    get("ami", "user", "ami_user")
    get("ami", "secret", "ami_secret")
    get("fwdsync", "outcid_did_prefix", "fwdsync_outcid_did_prefix")
    get("botcall", "bind", "botcall_bind")
    get("botcall", "allowed_ips", "botcall_allowed_ips", list)
    get("botcall", "result_url", "botcall_result_url")
    get("botcall", "fixed_number", "botcall_fixed_number")
    for key in ("trunk", "dial_prefix", "cid", "context", "asterisk_bin"):
        get("botcall", key, "botcall_" + key)
    get("botcall", "allow_other_numbers", "botcall_allow_other_numbers", bool)
    for key in ("per_hour", "per_day", "per_number", "ring_timeout"):
        get("botcall", key, "botcall_" + key, int)
    get("c2c", "context", "c2c_context")
    get("c2c", "desk_timeout", "c2c_desk_timeout", int)
    get("c2c", "customer_timeout", "c2c_customer_timeout", int)
    get("c2c", "max_call", "c2c_max_call", int)
    get("c2c", "mobile_confirm", "c2c_mobile_confirm", bool)
    get("c2c", "tts_dir", "c2c_tts_dir")
    get("c2c", "tts_voice", "c2c_tts_voice")
    get("c2c", "flite", "c2c_flite")
    get("c2c", "sox", "c2c_sox")
    get("ldap", "enabled", "ldap_enabled", bool)
    get("ldap", "uri", "ldap_uri")
    get("ldap", "base_dn", "ldap_base_dn")
    get("ldap", "sync_minutes", "ldap_sync_minutes", int)
    get("ldap", "max_shrink_pct", "ldap_max_shrink_pct", int)
    if cp.has_option("ldap", "extra_codes"):
        for line in cp.get("ldap", "extra_codes").splitlines():
            code, _eq, label = line.partition("=")
            if code.strip().isdigit() and label.strip():
                c.ldap_extra_codes[code.strip()] = label.strip()
    get("pbxadmin", "enabled", "pbxadmin_enabled", bool)
    for key in ("php_bin", "ext_helper", "fwconsole_bin", "asterisk_bin", "admin_wrapper",
                "desk_message_context", "browser_settings", "desk_settings", "recording", "ldap_reader_file"):
        get("pbxadmin", key)
    get("pbxadmin", "reload_debounce", conv=float)
    get("pbxadmin", "desk_max_contacts", conv=int)
    get("pbxadmin", "browser_max_contacts", conv=int)
    get("status", "trunks", "status_trunks", list)
    get("status", "gsm_registration")
    for key in ("spool_path", "security_log", "fail2ban_bin"):
        get("health", key)
    get("notify", "url", "notify_url")
    get("notify", "secret", "notify_secret")
    get("notify", "timeout", "notify_timeout", float)
    get("notify", "verify_tls", "notify_verify_tls", bool)
    get("board", "enabled", "board_enabled", bool)
    get("board", "bind", "board_bind")
    get("board", "port", "board_port", int)
    get("board", "allowed_ips", "board_allowed_ips", list)
    get("board", "key", "board_key")
    get("board", "spool_dir", "board_spool_dir")
    get("board", "auto_clear_minutes", "board_auto_clear_minutes", int)
    get("board", "remind_minutes", "board_remind_minutes", int)
    get("board", "late_minutes", "board_late_minutes", int)
    get("board", "retention_days", "board_retention_days", int)
    for section in cp.sections():
        if section.startswith("board:"):
            name = section.split(":", 1)[1].strip().lower()
            c.boards[name] = cp.get(section, "title", fallback=name.title()).strip()
    if cp.has_section("dialcodes"):
        from .dialcode import parse_codes
        c.dialcodes = parse_codes(cp.items("dialcodes"))
    for section in cp.sections():
        if section.startswith("gateway:"):
            c.gateways[section.split(":", 1)[1].strip()] = dict(cp.items(section))
    c.base_url = c.base_url.rstrip("/")
    c.default_country_code = re.sub(r"\D", "", c.default_country_code)
    for name in ("rec_allowed_ips", "botcall_allowed_ips"):
        try:
            check_entries(getattr(c, name))
        except ValueError as e:
            raise SystemExit(f"pbx-connector: {name.split('_')[0]} allowed_ips: {e}") from None
    return c
