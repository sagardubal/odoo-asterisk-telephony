# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""pbx-connector: runs on FreePBX, talks to Odoo pbx_telephony.

Standard library only (Python >= 3.11). Pieces:
  agi          inbound routing + outbound caller-ID AGI handlers
  cdr          polls asteriskcdrdb.cdr (mysql CLI), groups legs per linkedid
  spool        durable outbox -> POST /pbx_telephony/call_event with backoff
  recordings   LAN-only HTTP server streaming recordings to Odoo (HMAC URLs)
  queues       renders FreePBX queue definitions from Odoo teams
  board        staff boards: dial-code messages on a LAN screen (pantry, reception)
"""

__version__ = "1.10.0"
