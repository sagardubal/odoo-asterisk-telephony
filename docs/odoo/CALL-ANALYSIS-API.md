# Call analysis API (contract)

Odoo -> your API: `POST <endpoint url>` with `Authorization: Bearer <API key>` and JSON

```json
{"call_id": 123, "direction": "inbound", "disposition": "answered", "number": "+15550100123",
 "agent": {"name": "Alice Example", "email": "alice@example.com", "user_id": 5},
 "started_at": "2026-01-01 10:00:00", "talk_seconds": 95, "ring_seconds": 12,
 "line": "carrier", "did": "+15550100999",
 "records": [{"model": "crm.lead", "id": 7, "name": "...", "stage": "...", "salesperson": "..."}],
 "recording_url": "https://odoo.example.com/pbx_telephony/analysis/<token>/recording",
 "callback_url": "https://odoo.example.com/pbx_telephony/analysis/<token>/result",
 "links_expire_at": "2026-01-03 10:00:00"}
```

Both URLs carry the same one-off token (48 hours). `recording_url` streams the audio. Answer
with the result JSON at once, or POST it later to `callback_url`:

```json
{"summary": "...", "score": 7.5, "sentiment": "positive", "next_steps": ["..."], "transcript": "..."}
```

Other keys are kept under "More". Odoo keeps the result on the call and posts it on the lead.
