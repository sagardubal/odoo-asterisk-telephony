=============
PBX Telephony
=============

WebRTC softphone for Odoo 18 plus CRM sticky-agent call routing for an
Asterisk / FreePBX PBX, by Sagar Dubal (https://github.com/sagardubal/odoo-asterisk-telephony).

The softphone part derives from the OCA module ``voip_oca``
(OCA/connector-telephony, branch 18.0). Its models, fields and data are
kept. The routing layer, extension and DID management, reporting, the
Call API and the PA (public address) pages are added on top. The module
depends only on stock Odoo 18 Community modules (``mail``, ``sales_team``,
``hr``, ``crm``, ``web``). It excludes ``voip`` and ``voip_oca``: never
install them together with this module.

The PBX side (a connector service that posts call events to this module)
is in ``connector/`` of this repository. The Asterisk configuration is in
``asterisk/``.

The original ``voip_oca`` documentation is in ``readme/``.

License
=======

AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

Credits
=======

Authors
-------

* Sagar Dubal (routing layer)
* Dixmit (voip_oca)
* Odoo Community Association (OCA) (voip_oca)

voip_oca contributors
---------------------

* Dixmit (https://www.dixmit.com): Enric Alomar, Luis Rodríguez
* Tecnativa (https://www.tecnativa.com): Carlos Roca

voip_oca other credits
----------------------

The development of voip_oca was financially supported by the Associacion
Española de Odoo (AEODOO, https://www.aeodoo.org/).

The call tone comes from Pixabay (Jeremay Jimenez). The ringback and dial
tones were synthesized by Sagar Dubal (ffmpeg, Indian cadence)
and are licensed with the module (AGPL-3); they replace
voip_oca's Pixabay recordings (freesound_community), which had constant
background hiss.

voip_oca is maintained by the OCA (https://odoo-community.org) as part of
https://github.com/OCA/connector-telephony (maintainer: etobella).
