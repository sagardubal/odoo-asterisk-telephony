# Asterisk contract

Everything the connector reads or writes on the Asterisk side. All contexts below ship in
`asterisk/config/templates/` (`extensions_custom.conf.tmpl`, `extensions_pbx_custom.conf.tmpl`).
Optional features stay off until their ini section is enabled.

## AGI scripts (install path `/usr/local/lib/pbx-connector/bin/`)

| Script | Arguments | Sets |
|---|---|---|
| `pbx-route.agi` | `<caller> <did>` | `DP_TARGET_TYPE` (user, team, voicemail), `DP_EXTENSION`, `DP_QUEUE`, `DP_RING`, `DP_FORWARD`, `DP_OWNER_NAME`, `DP_OWNER_ID`, `DP_TARGETS`, `DP_RING1`, `DP_TARGETS2`, `DP_RING2`, `DP_VM_BOX`, `DP_ROUTE_REASON` |
| `pbx-outcid.agi` | `<extension>` | `DP_CID` |
| `pbx-message.agi` | SIP MESSAGE fields | `DP_MSG_ACTION` |
| `pbx-dialcode.agi` | `<code> <ext> <name> <uniqueid>` | `DP_DC_RESULT` (sent, denied, unknown, failed) |

Example use in the inbound context:

```
exten => _X.,1,AGI(/usr/local/lib/pbx-connector/bin/pbx-route.agi,${CALLERID(num)},${EXTEN})
 same => n,GotoIf($["${DP_TARGET_TYPE}"="voicemail"]?vm-fallback,s,1)
 same => n,Dial(${DP_TARGETS},${DP_RING1})
```

## Dialplan contexts

| Context | Used by | Meaning |
|---|---|---|
| `ring-device` | routing, `fwdsync`, `pbxadmin` | `Local/<ext>@ring-device/n` rings every registered device of an extension |
| `ring-person` | `fwdsync` | `Local/<person id>@ring-person/n` rings a person who forwards calls (reads AstDB `PBX/person/<id>`) |
| `vm-fallback` | routing | voicemail when nobody answers (mailbox from `DP_VM_BOX`); `vm-fallback-done` after the message |
| `c2c` | click-to-call | `[c2c]` exten `<number>`: plays `DP_C2C_ANN`, asks `DP_C2C_CONFIRM` on mobile legs, dials the customer, sends `UserEvent(PbxC2C,Status: ...)` |
| `messages` | SIP MESSAGE bridge | calls `pbx-message.agi` for each message |
| `from-trunk` | inbound | carrier / gateway inbound context (AstDB `PBX/did/<DID>`) |
| `call-spy` | `pbxadmin` `/pbx/spy` | `ChanSpy` on `DP_SPY_CHAN` with options `DP_SPY_OPTS` |
| `call-record` | routing | optional per-leg recording (`record_owner_leg`) |
| `away` | `pbxadmin` ring modes | reads `PBX/ringmode/<ext>` and `PBX/away/<ext>` |
| `outcid` | `fwdsync` | reads `PBX/outcid/<ext>` |
| `pickup-groups` | `pbx-pickup-sync` | the connector writes `/etc/asterisk/extensions_pbx_pickup.conf` with this context; `#include` it |
| `botcall-voice` | `[botcall]` | your own context, exten `out`, runs when the callee answers |

## AstDB keys (family/key = value)

| Key | Writer | Reader | Value |
|---|---|---|---|
| `PBX/fwd1` .. `PBX/fwd5`, `<DID>` | `pbx-fwd-sync` | inbound context | Dial targets of ring stage 1..5 |
| `PBX/fwd1s` .. `PBX/fwd5s`, `<DID>` | `pbx-fwd-sync` | inbound context | seconds of that stage |
| `PBX/did_tune`, `<DID>` | `pbx-fwd-sync` | inbound context | MOH class name (`did-<id>`) or `none` |
| `PBX/person`, `<person id>` | `pbx-fwd-sync` | `ring-person` | `devices|mobile|ext` |
| `PBX/outcid`, `<ext>` | `pbx-fwd-sync` | `outcid` | DID shown on outgoing calls |
| `PBX/disabled`, `<ext>` | `pbxadmin` | dialplan / presence | `1` = extension disabled |
| `PBX/ringmode`, `<ext>` | `pbxadmin` | `away` | ring mode |
| `PBX/away`, `<ext>` | `pbxadmin` | `away` | `devices|mobile` |
| `PBX/botcall_token` | you | `botcall.py` | shared token of the bot call API |
| `CF`, `DND`, `AMPUSER/<ext>/...` | `pbxadmin` | FreePBX | standard FreePBX keys |

## Files the connector writes

| File | Writer |
|---|---|
| `/etc/asterisk/musiconhold_did.conf` (`#include` it from `musiconhold_custom.conf`) and `/var/lib/asterisk/moh/did-<id>/` | `pbx-fwd-sync` |
| `/etc/asterisk/extensions_pbx_pickup.conf` | `pbx-pickup-sync` |
| `/var/lib/asterisk/sounds/tts/<hash>.wav` | click-to-call announcement, `/tts` |

## AMI

User `pbxconnector` (see `connector.ini.example`): `read = system,reporting,call,user`, `write = system,message,originate` (`asterisk/install/30-integration-users.sh` creates it). Why each privilege, checked on Asterisk 22.11 with `manager show command <Action>`:

| Action | Needs | Used for |
|---|---|---|
| `PJSIPShowContacts` | `system` (Asterisk lists `system,all`) | which desks are online |
| `MessageSend` | `message` | SIP MESSAGE to a desk |
| `Originate` | `originate` | click-to-call, bot calls, spy |
| `UserEvent` / `OriginateResponse` (read) | `user` / `call` | `PbxC2C` result, originate result |

`write = system` is the widest of these: with it, an AMI client can also use `Originate` with `Application: System`. The connector never does, and it rejects CR or LF in every header it sends. Keep the AMI user on loopback (`deny = 0.0.0.0/0.0.0.0`, `permit = 127.0.0.1`), the secret mode 0600, and do not add `command`.
The connector uses `Originate` (click-to-call, bot calls, spy) and listens for `OriginateResponse`
and `UserEvent`. Channel variables set on `c2c` calls: `DP_C2C_ID`, `DP_C2C_EXT`, `DP_C2C_DID`,
`DP_C2C_ANN`, `DP_C2C_PROMPT`, `DP_C2C_CONFIRM`. Bot calls set `BOT_OUT_ID`, `BOT_OUT_TRUST`, `BOT_OUT_TO`.

## Names that are configuration, not contract

Trunk names (`[cdr] trunk_channel_regex`, `[status] trunks`), the voicemail box (`[routing] voicemail_box`),
the GSM registration name (`[status] gsm_registration`) and the extension ranges
(`browser_ext_regex`, `analog_ext_regex`, `desk_ext_regex`) all come from the ini file.
