# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Voicemail messages as call recordings.

A call to a shared line that nobody answers ends in [vm-fallback] (VoiceMail(490@default)).
Asterisk stores the message as
    /var/spool/asterisk/voicemail/<context>/<box>/<FOLDER>/msgNNNN.{wav,txt}
and the hangup handler tags the call's CDR with ``VM:<that path without
extension>`` (VM_MESSAGEFILE). The CDR poller turns it into a reference
that survives the message being listened to on a phone (INBOX -> Old,
renumbering), because it names the message by its msg_id:

    voicemail/<context>/<box>/<msg_id>          e.g. voicemail/default/490/1790662627-00000000
    voicemail/<context>/<box>/<FOLDER>/msgNNNN.wav   (old .txt without msg_id)

Without the tag (e.g. CDR closed before the hangup handler ran), the
message is found by its .txt: same calling channel, or same caller number
within two minutes of the voicemail leg.

Only the boxes allowed in the config are ever read or served
(``[recordings] voicemail_boxes``, default the routing voicemail box / 490).
"""

import os
import re

PREFIX = "voicemail/"
_WORD = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_MSG_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_MSG_FILE = re.compile(r"^msg\d{4}\.(wav|gsm|mp3|ogg)$", re.IGNORECASE)
AUDIO_EXTS = (".wav", ".mp3", ".ogg", ".gsm")


def allowed_boxes(cfg):
    """{(context, box)} the connector may read and serve."""
    entries = list(getattr(cfg, "voicemail_boxes", None) or [])
    if not entries:
        box = (cfg.voicemail_box or "").strip()
        entries = [box if box.isdigit() else "490"]
    out = set()
    for entry in entries:
        box, _, ctx = entry.strip().partition("@")
        ctx = ctx or "default"
        if _WORD.match(box) and _WORD.match(ctx):
            out.add((ctx, box))
    return out


def parse_txt(path):
    """The [message] key=value lines of a voicemail .txt ({} if unreadable)."""
    data = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith(";"):
                    data[key.strip()] = value.strip()
    except OSError:
        return {}
    return data


def _box_dir(cfg, ctx, box):
    base = os.path.realpath(cfg.voicemail_dir)
    path = os.path.realpath(os.path.join(base, ctx, box))
    if not path.startswith(base + os.sep):
        return ""
    return path


def _audio_for(stem):
    for ext in AUDIO_EXTS:
        if os.path.isfile(stem + ext):
            return stem + ext
    return ""


def _messages(box_dir):
    """(folder, stem, txt dict) for every message of a box."""
    try:
        folders = sorted(os.listdir(box_dir))
    except OSError:
        return
    for folder in folders:
        fdir = os.path.join(box_dir, folder)
        if not _WORD.match(folder) or not os.path.isdir(fdir):
            continue
        for name in sorted(os.listdir(fdir)):
            if re.match(r"^msg\d{4}\.txt$", name):
                stem = os.path.join(fdir, name[:-4])
                yield folder, stem, parse_txt(stem + ".txt")


def _ref(ctx, box, folder, stem, info):
    msg_id = info.get("msg_id") or ""
    if msg_id and _MSG_ID.match(msg_id):
        return f"{PREFIX}{ctx}/{box}/{msg_id}"
    audio = _audio_for(stem)
    if not audio:
        return ""
    return f"{PREFIX}{ctx}/{box}/{folder}/{os.path.basename(audio)}"


def _digits(value):
    return re.sub(r"\D", "", value or "")


def find_message(cfg, tag="", lastdata="", channel="", caller="", start_epoch=None,
                 seconds=0):
    """Reference of the voicemail message a call left, or "".

    tag: CDR userfield "VM:/var/spool/asterisk/voicemail/default/490/INBOX/msg0000"
    lastdata: the VoiceMail leg's "490@default,s" (which box to search)
    channel / caller / start_epoch / seconds: the VoiceMail leg's CDR row
    (for the .txt match: the message started within that row +- 2 min)
    """
    allowed = allowed_boxes(cfg)
    base = os.path.realpath(cfg.voicemail_dir)
    # 1) the hangup handler's tag
    path = tag[3:] if tag.startswith("VM:") else ""
    if path:
        real = os.path.realpath(path)
        rel = os.path.relpath(real, base) if real.startswith(base + os.sep) else ""
        parts = rel.split(os.sep) if rel else []
        if len(parts) == 4 and (parts[0], parts[1]) in allowed:
            info = parse_txt(real + ".txt")
            if info and (not channel or info.get("callerchan", channel) == channel):
                ref = _ref(parts[0], parts[1], parts[2], real, info)
                if ref:
                    return ref
            boxes = [(parts[0], parts[1])]
        else:
            boxes = []
    else:
        boxes = []
    # 2) search the box the VoiceMail leg used (else every allowed box)
    target = (lastdata or "").split(",")[0]
    box, _, ctx = target.partition("@")
    if box:
        boxes.append((ctx or "default", box))
    boxes = [b for b in dict.fromkeys(boxes or sorted(allowed)) if b in allowed]
    want = _digits(caller)[-10:]
    best = None
    for ctx, box in boxes:
        box_dir = _box_dir(cfg, ctx, box)
        if not box_dir:
            continue
        for folder, stem, info in _messages(box_dir):
            try:
                origtime = int(info.get("origtime") or 0)
            except ValueError:
                continue
            if start_epoch is None or not (
                start_epoch - 120 <= origtime <= start_epoch + (seconds or 0) + 120
            ):
                continue
            gap = abs(origtime - start_epoch)
            same_chan = bool(channel) and info.get("callerchan") == channel
            same_caller = bool(want) and _digits(info.get("callerid")).endswith(want)
            if not (same_chan or same_caller):
                continue
            rank = (0 if same_chan else 1, gap)
            if best is None or rank < best[0]:
                best = (rank, ctx, box, folder, stem, info)
    if best:
        return _ref(*best[1:])
    return ""


def resolve(cfg, rel):
    """Absolute audio file for a ``voicemail/...`` reference, or None.
    Only allowed boxes; never outside the voicemail directory."""
    if not rel.startswith(PREFIX):
        return None
    parts = rel[len(PREFIX):].split("/")
    if len(parts) not in (3, 4) or (parts[0], parts[1]) not in allowed_boxes(cfg):
        return None
    ctx, box = parts[0], parts[1]
    box_dir = _box_dir(cfg, ctx, box)
    if not box_dir or not os.path.isdir(box_dir):
        return None
    if len(parts) == 4:
        folder, name = parts[2], parts[3]
        if not _WORD.match(folder) or not _MSG_FILE.match(name):
            return None
        path = os.path.realpath(os.path.join(box_dir, folder, name))
        if path.startswith(box_dir + os.sep) and os.path.isfile(path):
            return path
        return None
    msg_id = parts[2]
    if not _MSG_ID.match(msg_id):
        return None
    for _folder, stem, info in _messages(box_dir):
        if info.get("msg_id") == msg_id:
            audio = _audio_for(stem)
            if audio and os.path.realpath(audio).startswith(box_dir + os.sep):
                return os.path.realpath(audio)
    return None
