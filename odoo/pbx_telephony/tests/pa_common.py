# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import base64


def make_audio(env, name="Chime", kind="chime", data=b"ID3fake-mp3-bytes", **kw):
    vals = {"name": name, "kind": kind, "source": "file",
            "data": base64.b64encode(data), "filename": name.lower().replace(" ", "-") + ".mp3"}
    vals.update(kw)
    return env["pbx.pa.audio"].create(vals)


def make_tts(env, name="Break start", text="Tea break starts now.", lang="en"):
    return env["pbx.pa.audio"].create(
        {"name": name, "kind": "announcement", "source": "tts", "tts_text": text, "tts_lang": lang})


def new_key(device):
    action = device.action_new_key()
    return device.env["pbx.pa.key.reveal"].browse(action["res_id"]).key
