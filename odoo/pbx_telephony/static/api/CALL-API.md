# Call API v1

For developers of client apps (a telecalling app, a CRM front end). The API lets the app start **click-to-call** calls: Odoo rings the agent's desk phone first and, when the agent picks up, dials the customer. The app can name the agent or let Odoo pick one by **round robin** within a team. It can read the call's status, list agents and caller-ID lines, download the recording, and receive a **webhook** when the call is over.

There are no dialer campaigns and no automatic (AI) calling: every call rings a person first.

- **Base URL:** `https://odoo.example.com/pbx_telephony/api/v1`
- **Format:** JSON in, JSON out (UTF-8). Recordings are `audio/wav`.
- **Times:** ISO 8601 in India time, e.g. `2026-09-28T10:30:08+05:30`.
- **Phone numbers:** returned in E.164 (`+919990012345`). Any Indian format is accepted.
- Module: `pbx_telephony` 18.0.2.2.0 or later.

## Authentication

Every request carries the API key:

```
Authorization: Bearer pbx_live_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

- Keys are created by a Telephony manager in Odoo (Telephony → API Keys) and shown **once**. Odoo keeps only a hash, so a lost key cannot be recovered, only regenerated. Regenerating a key stops the old one at once.
- Each key belongs to one system (e.g. "Telecalling App") and may be limited to **teams** and to **IP addresses**.
- A key only sees the calls it placed itself.
- Keep the key on your server. Never put it in a mobile app, a browser or a git repository.

Missing or wrong key → `401`. Right key from an address that is not allowed → `403`.

## Endpoints

| Method | Path | What it does |
|---|---|---|
| POST | `/calls` | Start a click-to-call call |
| GET | `/calls/{call_id}` | One call |
| GET | `/calls` | Calls placed with this key (`reference`, `since`, `limit`) |
| GET | `/calls/{call_id}/recording` | The call recording (audio/wav) |
| GET | `/lines` | Caller-ID lines (DIDs) usable for outbound calls |
| GET | `/agents` | Agents of the key's teams and whether they are free |

### POST /calls

```http
POST /pbx_telephony/api/v1/calls
Authorization: Bearer pbx_live_...
Content-Type: application/json

{
  "agent": "139",
  "team": null,
  "to": "99900 12345",
  "line": null,
  "reference": "LEAD-4711",
  "callback_url": "https://app.example.com/pbx/webhook",
  "metadata": {"lead_id": 4711, "campaign": "Diwali"}
}
```

| Field | Required | Meaning |
|---|---|---|
| `to` | yes | Customer number. Indian numbers only (mobile or landline, any format). Internal extensions are refused. |
| `agent` | one of agent/team | The agent's PBX extension (e.g. `"139"`) or Odoo login. The agent must have a click-to-call device and "Takes API calls" switched on. |
| `team` | one of agent/team | Team id or exact name (case-insensitive). With no `agent`, Odoo picks the agent by round robin in this team. With an `agent`, the agent must be a member. |
| `line` | no | Caller ID to show the customer: a line `id` from `/lines`, or its number. The agent must be allowed to use it. Empty = the agent's default caller ID. |
| `reference` | no | Your id for the call, up to 64 characters. Returned everywhere and searchable. |
| `metadata` | no | Any JSON object up to 2 KB. Stored and returned unchanged. |
| `callback_url` | no | Where the webhook goes for this call. Default: the key's webhook URL. Must be `https`, or `http` to a 10.x / 192.168.x address. |

**Response `202 Accepted`:** the agent's phone is ringing.

```json
{
  "call_id": 5123,
  "status": "ringing_agent",
  "reference": "LEAD-4711",
  "agent": {"extension": "139", "name": "Alice Example"},
  "line": {"id": 1, "number": "+919876520001", "name": "Sales line", "line_type": "plivo"}
}
```

`line` is the caller ID the PBX will present (it can be `null` if the agent has no caller-ID pool; the PBX trunk's default number is then used).

What happens next:
1. The agent's desk (or analog) phone rings for up to 30 s.
2. When the agent answers, the PBX dials the customer (up to 60 s), with the chosen caller ID. The call is recorded.
3. About 2 minutes after hang-up the PBX call record reaches Odoo; the call becomes `completed` (or `no_answer` / `busy` / `failed`) and the webhook is sent.

### GET /calls/{call_id}

```json
{
  "call_id": 5123,
  "reference": "LEAD-4711",
  "metadata": {"lead_id": 4711, "campaign": "Diwali"},
  "agent": {"extension": "139", "name": "Alice Example"},
  "to": "+919990012345",
  "line": {"id": 1, "number": "+919876520001", "name": "Sales line", "line_type": "plivo"},
  "status": "completed",
  "reason": null,
  "started_at": "2026-09-28T10:29:51+05:30",
  "answered_at": "2026-09-28T10:30:08+05:30",
  "ended_at": "2026-09-28T10:31:13+05:30",
  "duration": 65,
  "recording_available": true,
  "recording_url": "https://odoo.example.com/pbx_telephony/api/v1/calls/5123/recording"
}
```

- `started_at`: when the API request was accepted.
- `answered_at` / `ended_at`: from the PBX record, accurate to a few seconds. `null` until known.
- `duration`: customer talk time in seconds (0 if not answered).
- `recording_url` needs the same `Authorization` header.
- A call placed with another key, or from Odoo itself, returns `404`.

### Status values

| `status` | Meaning | Final? |
|---|---|---|
| `requested` | Reserved: logged but not yet handed to the PBX. POST only answers after the PBX accepted, so you normally never see it | no |
| `ringing_agent` | The agent's phone is ringing | no |
| `ringing_customer` | The agent answered; the customer is being dialled | no |
| `answered` | The customer answered; they are talking | no |
| `completed` | The call ended after the customer answered | yes |
| `no_answer` | The customer did not answer (or it went to voicemail) | yes |
| `busy` | The customer's line was busy | yes |
| `failed` | The call could not be completed; see `reason` | yes |

`reason` explains a non-completed call: `agent_no_answer`, `agent_busy`, `agent_unreachable` (the agent's phone), `customer_no_answer`, `customer_busy`, `customer_failed`, `customer_chanunavail`, `customer_congestion` (the customer's side), or `pbx_error`. It is `null` otherwise.

A call that ends at the agent's phone (`agent_*`) is final at once. A call that fails on the customer's side shows `no_answer` / `busy` straight away and is confirmed by the PBX record about 2 minutes later.

### GET /calls

Calls placed with this key, newest first.

| Parameter | Meaning |
|---|---|
| `reference` | Only calls with this reference |
| `since` | Only calls requested at or after this time: `2026-09-28` or `2026-09-28T10:00:00+05:30`. Without an offset, India time. URL-encode the `+` as `%2B`. |
| `limit` | 1–100, default 50 |

```json
{"calls": [{"call_id": 5123, "status": "completed", "...": "..."}], "count": 1}
```

### GET /calls/{call_id}/recording

Streams the recording (`audio/wav`). `Range` requests are supported, so audio players can seek. `404` with `{"error": "no_recording"}` if the call has none (not answered, or not recorded yet) **or the recording is private** (from 18.0.4.1.0 recordings are private by default; private ones are never available through the API, and the call JSON says `recording_available: false`). Recordings stay on the PBX for about 10 days; download them if you need them longer.

```bash
curl -H "Authorization: Bearer $PBX_KEY" -o call-5123.wav \
  https://odoo.example.com/pbx_telephony/api/v1/calls/5123/recording
```

### GET /lines

Caller-ID lines that can be used for outbound calls (active; flagged and retired numbers are left out). With a team-limited key, only lines of those teams or used by their members.

```json
{
  "lines": [
    {"id": 1, "number": "+919876520001", "name": "Sales line", "line_type": "plivo",
     "team": {"id": 1, "name": "Sales"}, "agents": ["119", "139"]}
  ]
}
```

`agents` lists the extensions allowed to present that line. `line_type` is `plivo`, `gsm` or `other`.

### GET /agents

Members of the key's teams (all teams if the key has none). `?team=<id or name>` limits it to one team. An agent in two teams appears once per team.

```json
{
  "agents": [
    {"extension": "139", "name": "Alice Example", "login": "alice@example.com",
     "team": {"id": 1, "name": "Sales"}, "available": true, "has_c2c_device": true}
  ]
}
```

- `available`: "Takes API calls" is on and the agent is not on a call right now.
- `has_c2c_device`: the agent has a desk/analog phone chosen for click-to-call. Agents without one cannot receive API calls.

## Round robin

When `agent` is empty, Odoo picks the agent in `team`:

1. The team's members are taken in a fixed order.
2. Odoo starts **after the agent who got the team's previous round-robin call** and wraps around to the start.
3. It takes the first member who:
   - has "Takes API calls" on (a manager's switch in Odoo: Telephony → Users & Phones, or the user's VOIP tab),
   - has a click-to-call device and a PBX extension,
   - is **not on a call** (no ringing or active call started in the last 30 minutes),
   - may use the requested `line`, if one was given.
4. If nobody qualifies: `409 {"error": "no_agent_available"}`. Try again later.

Two requests arriving at the same moment never get the same agent: the team is locked while one agent is picked. Calls to a named `agent` do not move the round-robin pointer.

## Errors

Errors are JSON: `{"error": "<code>", "message": "<text>"}`.

| HTTP | `error` | When |
|---|---|---|
| 400 | `invalid_json` | The body is not a JSON object |
| 400 | `invalid_team` | `team` is neither an id nor a name |
| 400 | `invalid_since`, `invalid_limit` | Bad `GET /calls` parameters |
| 401 | `unauthorized` | Missing, wrong, regenerated or archived key |
| 403 | `forbidden_ip` | The key does not allow your IP address |
| 403 | `team_not_allowed` | The team is not one of the key's teams |
| 403 | `agent_not_allowed` | The agent is not in any of the key's teams |
| 404 | `not_found` | No such call for this key |
| 404 | `no_recording` | The call has no recording |
| 404 | `agent_not_found`, `team_not_found`, `line_not_found` | Unknown agent / team / line |
| 409 | `no_agent_available` | Round robin found nobody free |
| 409 | `agent_unavailable` | The named agent has "Takes API calls" off |
| 422 | `invalid_number` | `to` is not an Indian phone number, or is an internal extension |
| 422 | `invalid_reference` | Longer than 64 characters |
| 422 | `invalid_metadata` | Not a JSON object, or larger than 2 KB |
| 422 | `invalid_callback_url` | Not https (or http to 10.x / 192.168.x) |
| 422 | `team_required` | Neither `agent` nor `team` given |
| 422 | `agent_not_in_team` | The named agent is not in the named team |
| 422 | `agent_no_device` | The agent has no click-to-call device |
| 422 | `line_not_usable` | The line is flagged or retired |
| 422 | `line_not_allowed` | The agent may not use that line |
| 500 | `server_error` | Something broke in Odoo; tell your administrator |
| 502 | `pbx_unavailable`, `pbx_not_configured` | The phone system did not accept the call. Nothing was recorded; retry later. |

No rate limit is enforced, but please do not poll `GET /calls/{id}` more than once every few seconds; use the webhook.

## Webhook: call.completed

When a call is over, Odoo POSTs the call JSON (exactly as `GET /calls/{id}`) plus `"event": "call.completed"` to the call's `callback_url`, or else the key's webhook URL. No URL, no webhook.

```http
POST /pbx/webhook
Content-Type: application/json
User-Agent: PBX-Telephony-Webhook/1
X-PBX-Event: call.completed
X-PBX-Signature: sha256=5f1c...e9
X-PBX-Delivery: 5123-1

{"call_id":5123,"reference":"LEAD-4711","metadata":{"lead_id":4711},"status":"completed", ..., "event":"call.completed"}
```

- **When:** after the PBX call record arrives (about 2 minutes after hang-up), or at once if the agent's phone did not answer. If the PBX record never arrives for a failed call, the webhook is sent 10 minutes later with what is known.
- **Answer** with any `2xx` within 5 seconds. Do the real work afterwards.
- **Retries:** up to 5 attempts in total, about 1, 5, 15 and 60 minutes apart. Redirects are not followed.
- **Duplicates are possible** (for example a retry after a timeout, or an update when a late PBX record arrives). Use `call_id` to de-duplicate; the latest delivery wins.
- **Always verify the signature** before trusting the body: `X-PBX-Signature` is `sha256=` + the hex HMAC-SHA256 of the **raw request body** with your webhook secret (shown together with the API key). Compare in constant time.

**Python (Flask):**

```python
import hashlib
import hmac
import os

from flask import Flask, abort, request

app = Flask(__name__)
SECRET = os.environ["PBX_WEBHOOK_SECRET"].encode()


@app.post("/pbx/webhook")
def pbx_webhook():
    body = request.get_data()  # raw bytes, before any JSON parsing
    expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("X-PBX-Signature", "")):
        abort(401)
    call = request.get_json()
    # queue your own processing here, keyed on call["call_id"]
    return "", 204
```

**JavaScript (Node.js / Express):**

```js
const crypto = require("crypto");
const express = require("express");

const app = express();
const SECRET = process.env.PBX_WEBHOOK_SECRET;

app.post("/pbx/webhook", express.raw({ type: "application/json" }), (req, res) => {
  const expected = "sha256=" + crypto.createHmac("sha256", SECRET).update(req.body).digest("hex");
  const given = req.get("X-PBX-Signature") || "";
  if (given.length !== expected.length ||
      !crypto.timingSafeEqual(Buffer.from(given), Buffer.from(expected))) {
    return res.sendStatus(401);
  }
  const call = JSON.parse(req.body.toString("utf8"));
  // queue your own processing here, keyed on call.call_id
  res.sendStatus(204);
});
```

## Examples (curl)

```bash
export PBX_KEY=pbx_live_...
BASE=https://odoo.example.com/pbx_telephony/api/v1

# round robin in team "Sales"
curl -s -X POST "$BASE/calls" -H "Authorization: Bearer $PBX_KEY" \
  -H "Content-Type: application/json" \
  -d '{"team": "Sales", "to": "9990012345", "reference": "LEAD-4711"}'

# status
curl -s "$BASE/calls/5123" -H "Authorization: Bearer $PBX_KEY"

# today's calls for a lead
curl -s "$BASE/calls?reference=LEAD-4711&since=2026-09-28" -H "Authorization: Bearer $PBX_KEY"

# who is free
curl -s "$BASE/agents?team=Sales" -H "Authorization: Bearer $PBX_KEY"
```

## Good to know

- The **caller ID** requested with `line` applies to that one call. It is logged in Odoo's caller-ID log with reason "API".
- The customer is dialled through the normal outbound route, so the call is recorded and counts in Odoo's call reports and customer ownership (sticky agent) like any other call.
- Calls are visible in Odoo (Telephony → Call Analysis) with the reference and metadata.
- Contact: your Odoo administrator for keys, teams and agents' phones.
