# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Something the PA can play: an uploaded file (song, recorded announcement,
chime) or a text the Pi turns into speech (offline TTS, e.g. Piper), or
 a file or folder already on the Pi, e.g. its USB music drive:
hours-long focus music is too big to upload.

The Pi caches by ``checksum``: a file's SHA-256, or for text-to-speech a hash
of text + language + voice, so it regenerates the speech only when they change.
"""

import base64
import hashlib

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

AUDIO_EXTENSIONS = (".mp3", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".flac", ".opus")
MAX_AUDIO_BYTES = 50 * 1024 * 1024


class PbxPaAudio(models.Model):
    _name = "pbx.pa.audio"
    _description = "PA Audio"
    _order = "kind, name, id"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    kind = fields.Selection(
        [("music", "Music"), ("announcement", "Announcement"), ("chime", "Chime")],
        required=True, default="announcement",
    )
    source = fields.Selection(
        [("file", "Audio file"), ("tts", "Text to speech"), ("local", "File on the player")],
        required=True, default="file",
        help="Audio file: upload an MP3/WAV/OGG. Text to speech: the Pi speaks the text "
        "with its offline voice (English and Hindi sound fine; record Gujarati as a file).",
    )
    data = fields.Binary("File", attachment=True)
    filename = fields.Char()
    file_size = fields.Integer(compute="_compute_file", store=True)
    tts_text = fields.Text("Text")
    tts_lang = fields.Selection(
        [("en", "English"), ("hi", "Hindi"), ("gu", "Gujarati")], "Language", default="en"
    )
    local_path = fields.Char(
        "Path on the player",
        help="A file or a folder on the Pi, e.g. '/media/ab/Music/Focus Music' (a folder plays "
        "all its audio files in name order, or shuffled).")
    tts_voice = fields.Char(
        "Voice", help="Optional Piper voice name on the Pi, e.g. en_IN-..., empty = the Pi's default"
    )
    checksum = fields.Char(compute="_compute_checksum", store=True, readonly=True)
    duration = fields.Float(
        "Length (s)", readonly=True, help="Reported by the Pi after it first plays the audio."
    )
    notes = fields.Text()
    schedule_count = fields.Integer(compute="_compute_schedule_count")

    @api.depends("data")
    def _compute_file(self):
        for audio in self:
            audio.file_size = len(base64.b64decode(audio.data)) if audio.data else 0

    @api.depends("source", "data", "tts_text", "tts_lang", "tts_voice", "local_path")
    def _compute_checksum(self):
        for audio in self:
            if audio.source == "file":
                raw = base64.b64decode(audio.data) if audio.data else b""
            elif audio.source == "local":
                raw = ("local:" + (audio.local_path or "").strip()).encode() if audio.local_path else b""
            else:
                raw = "\n".join([audio.tts_lang or "", audio.tts_voice or "",
                                 (audio.tts_text or "").strip()]).encode()
            audio.checksum = hashlib.sha256(raw).hexdigest() if raw.strip() else False

    def _compute_schedule_count(self):
        Line = self.env["pbx.pa.schedule"]
        for audio in self:
            audio.schedule_count = Line.search_count(
                ["|", ("item_ids", "in", audio.id), ("chime_id", "=", audio.id)]
            )

    @api.constrains("source", "data", "filename", "tts_text", "local_path")
    def _check_content(self):
        for audio in self:
            if audio.source == "file":
                if not audio.data:
                    raise ValidationError(_("%s: upload an audio file.", audio.name))
                name = (audio.filename or "").lower()
                if name and not name.endswith(AUDIO_EXTENSIONS):
                    raise ValidationError(_(
                        "%(name)s: %(file)s is not an audio file (use %(ext)s).",
                        name=audio.name, file=audio.filename, ext=", ".join(AUDIO_EXTENSIONS)))
                if audio.file_size > MAX_AUDIO_BYTES:
                    raise ValidationError(_("%s: the file is larger than 50 MB.", audio.name))
            elif audio.source == "local":
                if not (audio.local_path or "").strip().startswith("/"):
                    raise ValidationError(_("%s: give the full path on the player, starting with /.",
                                            audio.name))
            elif not (audio.tts_text or "").strip():
                raise ValidationError(_("%s: type the text to speak.", audio.name))

    def _pbx_pa_json(self):
        """What the Pi needs to fetch / generate this audio."""
        self.ensure_one()
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "checksum": self.checksum,
            "filename": self.filename if self.source == "file" else False,
            "url": "/pbx_pa/api/v1/audio/%d" % self.id if self.source == "file" else False,
            "tts_text": self.tts_text if self.source == "tts" else False,
            "tts_lang": self.tts_lang if self.source == "tts" else False,
            "tts_voice": self.tts_voice or False,
            "local_path": (self.local_path or "").strip() if self.source == "local" else False,
        }

    def action_play_now(self):
        return self.env["pbx.pa.play.wizard"]._pbx_open(audios=self)

    def action_view_schedules(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Schedules"),
            "res_model": "pbx.pa.schedule",
            "view_mode": "list,form",
            "domain": ["|", ("item_ids", "in", self.ids), ("chime_id", "in", self.ids)],
        }
