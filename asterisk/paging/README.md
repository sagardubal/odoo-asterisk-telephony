# PA player (optional)

`pa_agent.py` plays announcement and music schedules on a Raspberry Pi connected to an amplifier.
It talks to the Odoo telephony addon (`/pbx_pa/api/v1/*`, see `odoo/`). Python 3.11+, stdlib only.
Licence: AGPL-3.0-or-later.

`baresip` (user service `pbx-pa-sip`) registers as the paging extension (`PBX_PA_EXT` in
`config/example.env`) with auto-answer. The player pauses music while someone speaks.

## Install
1. `sudo apt install baresip-core pipewire-alsa ffmpeg`. **pipewire-alsa is required:** without it ALSA's
   "default" can be the HDMI output and paging goes to the screen, not the amplifier.
2. Copy `pa_agent.py` to `~/pbx-pa/` and `pbx-pa-agent.service` to `~/.config/systemd/user/`.
3. `~/.baresip/config`: `module ctrl_tcp.so` and `ctrl_tcp_listen 127.0.0.1:4444`; set the account to the
   paging extension with `answermode=auto`; run it as user service `pbx-pa-sip`.
4. In Odoo create a player and a key. Create `~/.config/pbx-pa/agent.ini` (mode 0600):
   ```
   [odoo]
   url = https://odoo.example.com
   key = <device key>
   ```
5. `loginctl enable-linger $USER`, then `systemctl --user enable --now pbx-pa-agent`.

## Behaviour
- Every 30 s a heartbeat; commands (Play now / Stop) and the config version come back. A new config is kept
  on disk, so schedules run on the Pi's clock when Odoo or the network is down.
- A schedule that starts stops what is playing. An announcement pauses the music slot only; it resumes after.
- Audio sources: file or folder on the player, uploaded files (cached by SHA-256), text-to-speech with Piper
  if installed in `/opt/piper`.
- The paging extension is restricted in the dialplan (`PBX_PAGE_ALLOWED`).

Tests: `python3 -m unittest test_pa_agent`.
