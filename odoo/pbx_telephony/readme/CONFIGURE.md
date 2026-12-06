Create the PBX Connection
-------------------------

- Access in Debug mode.
- Go to `Settings > Technical > Discuss > PBX Servers`.
- Create a PBX server and define the domain name and websocket link.

You can set it as ``Test`` or ``Production``. Test environment will never contact the PBX server.

Configure users
---------------

For each user, we need to define their PBX server, user and password if we want it to be able
to access the PBX server and make calls. To do this, we have two options:

1. Admin users can define the information directly in the user form for each user. For this,
go to Settings > Users & Companies > Users and go to VOIP tab and set the information.
2. By other hand, each user can go to Preferences and modify the information in the VOIP tab.

PA / Announcements and the Phone Directory
-------------------------------------------------------

After installing:

1. Telephony > DIDs > the GSM SIM line: untick **Show in Phone Directory**. The printed
   directory then leaves it out.
2. Telephony > PA / Announcements > Players:
   - create "Office PA" (paging extension = the PA Speaker Phone User, 130);
   - set the volume and the paging volume;
   - click **New key**;
   - give the key to IT, who put it in the player's agent configuration file.
3. Audio: songs on the player's USB drive are added with source **File on the player**, a file or a
   folder, for example `/media/player/Music`. Chimes and recorded announcements can be uploaded.
4. Schedules: the time, days, what to play and the volume (0 = the player's default). For music,
   "Music for (min)" loops the playlist that long.
5. Phone Directory: People & Phones > Number Directory. The department order, shared desks, the
   How to dial rules and the request codes are edited in the dialog and remembered.

## Click-to-call with several phones and an announcement

Other add-ons (for example the Web lead auto-call) can call
`user._pbx_c2c_start(number, targets=[...], announce="...")`.

- `targets`: the phones to ring, in order. Each one is a device of the
  user (desk, analog, mobile app or browser phone) or a mobile number.
  The PBX skips a phone that is offline and rings the next one.
- A "press 1 to take the call" step on mobile numbers exists in the
  connector (`[c2c] mobile_confirm`) but is off (owner decision).
- `announce`: short English text. The user hears it before the customer
  is dialled. The customer never hears it.
- System parameter `pbx_telephony.c2c_mobile_timeout`: how long a mobile
  rings, in seconds (default 30).
- `did`: one active `pbx.telephony.did`. The customer sees
  it as the caller ID on this call only. Any active line can be used, not
  only the user's own lines. The user's "next call" line is not used up,
  and a call to the user's own mobile keeps the normal caller ID. A
  retired or flagged line returns the error `bad_did`.
- Needs a current PBX connector.

## After-hours message

Settings > Telephony > After hours (administrators):

- After-hours message: when switched on, an unknown caller on a shared
  (general) number outside the business-hours calendar hears the message
  and can leave a voicemail. Known callers (last spoke to / record owner)
  and dedicated numbers are unchanged. Press "Make the voice file" after
  you change the text: the PBX connector voices it with the
  text-to-speech engine configured on the PBX (flite by default).
