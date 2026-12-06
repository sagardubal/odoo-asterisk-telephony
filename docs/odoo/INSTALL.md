# Odoo addon `pbx_telephony`

Odoo 18 Community. Depends only on stock modules: `mail`, `sales_team`, `hr`, `crm`, `web`.
It excludes `voip` (Enterprise) and `voip_oca`: do not install them with this module.

## Install

1. Copy `odoo/pbx_telephony` into an addons path of the Odoo server.
2. Update the app list and install **PBX Telephony** (or `odoo -i pbx_telephony`).
3. Settings > Telephony (administrators):
   - **Routing token** (system parameter `pbx_telephony.route_token`): made on install. Put it in
     `[odoo] token` of the connector ini file.
   - **PBX connector**: URL (`http://<pbx>:8765`, or the HTTPS URL of your reverse proxy) and two
     different secrets: **Signing secret** (= `[recordings] secret`, signs recording URLs) and
     **Connector token** (= `[recordings] admin_token`, header for click-to-call, text to speech and
     PBX administration). Both stay empty until you set them: the function that needs one refuses.
   - Optional: allowed IPs of the PBX (exact IPs or CIDR ranges), business-hours calendar,
     after-hours message, analysis API (below).
   - Optional, only if you buy DIDs from Plivo: Plivo credentials for "Sync DIDs from Plivo".
     Nothing else needs them.
   - **Phone numbers**: system parameter `pbx_telephony.default_country_code` (digits, e.g. `44`,
     `91`). Empty = the phone code of the company's country (Settings > Companies). It says which
     country a number without `+` belongs to. Contacts store the normalised number: after you
     change the code, re-save the phone fields (or recompute `pbx_phone_norm` / `pbx_mobile_norm`).
     `pbx_telephony.forward_number_regex` (empty = any valid E.164 number) limits "Forward to my
     mobile"; for Indian mobiles only use `^\+91[6-9]\d{9}$`. Click-to-call dials
     `c2c_dial_prefix` + national number inside the country and `c2c_dial_prefix` +
     `c2c_international_prefix` (default `00`) + number elsewhere.
4. Telephony > Phone Users: one record per person with desk, browser and mobile numbers.
5. Install the connector on the PBX (`connector/README.md`).

Telephony is on for the main company after install. Other companies: Settings > Companies >
Telephony.

## What the addon adds on top of `voip_oca`

- Routing endpoint for the PBX (`/pbx_telephony/route`): sticky agent by recent contact, lead owner,
  DID owner or team queue, staged ringing, forwarding to a mobile.
- Call log from the PBX (`/pbx_telephony/call_event`) with reports, a call timeline and a dashboard.
- Click-to-call, call recordings with access rules (private recordings), voicemail.
- Extension, DID, trunk and gateway management; optional push to FreePBX through the connector.
- Phone board, health alerts, failed-login view.
- Call API v1 for client apps (`CALL-API.md`) with API keys and webhooks.
- PA (public address) pages for a PA player (`/pbx_pa/api/v1/*`).
- Optional external call analysis (below).

## HTTP routes

| Route | Auth | Purpose |
|---|---|---|
| `/pbx_telephony/route`, `/outbound_cid`, `/call_event`, `/queues`, `/directory`, `/did_tune`, `/sip_message`, `/sip_outbox`, `/sip_outbox/ack`, `/c2c_status` | header `X-PBX-Token` = `pbx_telephony.route_token` (a `token` query parameter is refused), optional IP allow-list (IPs or CIDR) | called by the connector and the PBX |
| `/pbx_telephony/recording/<call id>` | Odoo user session, record rules, private-recording check | recording stream (proxied from the connector through a short-lived signed URL) |
| `/pbx_telephony/api/v1/*` | `Authorization: Bearer <API key>` | Call API v1 |
| `/pbx_telephony/analysis/<token>/recording`, `/result` | one-off token (48 h) | external call analysis |
| `/pbx_telephony/lp/<token>` | one-off token | phone setup link |
| `/pbx_pa/api/v1/config`, `/audio/<id>`, `/heartbeat` | device key (Bearer) | PA player |

## Call analysis API (optional)

Settings > Telephony > Call analysis: endpoint URL + API key. "Send for analysis" on a call POSTs
the call details and a one-off, 48-hour recording link to the endpoint (API key as Bearer token).
The API answers with `{summary, score, sentiment, next_steps, transcript}` at once or POSTs the
same JSON later to the callback link it received (`/pbx_telephony/analysis/<token>/result`).
The result is stored on the call and logged on the lead.

## Tests

```sh
docker run --rm --network <net> -e HOST=<pg host> -e USER=odoo -e PASSWORD=odoo \
  -v "$PWD/odoo:/mnt/addons:ro" odoo:18 \
  odoo -d t --addons-path=/mnt/addons,/usr/lib/python3/dist-packages/odoo/addons \
  -i pbx_telephony --test-enable --test-tags=/pbx_telephony --stop-after-init
```

## Known limits

- Phone numbers: national numbers need the default country code (parameter or company country).
  The 91 (India) rules for 10-digit and trunk-0 numbers are built in; for other codes the national
  trunk `0` is dropped and the code is prefixed. Number-plan checks beyond that (length per
  country, mobile versus landline) are not made: use `forward_number_regex` for forwarding. The
  promotional-DID check (140 series) applies to `+91` numbers only.
- The connector port speaks plain HTTP. Bind it to a LAN/VPN address or put a TLS proxy in front
  (`../connector/HTTP-API.md`). Odoo -> connector uses the URL you give, so use `https://` for a proxy.
- Odoo has no rate limit on failed tokens: put it behind a reverse proxy / fail2ban. The
  connector limits failed tokens per IP itself.
- There are no migrations: version `18.0.1.0.0` is a fresh start.
- Translations are not shipped. Export the `.pot` from Odoo to start one.
