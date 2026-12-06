# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Public Linphone remote-provisioning URL (see models/pbx_telephony_provision.py).

GET /pbx_telephony/lp/<token>
    200 application/xml  the Linphone config (account, codecs, directory)
    404                  unknown / expired / used up / revoked (no detail)
    429                  more than 30 requests from this IP in 10 minutes

No session, no CSRF; the token is the only credential. Always
``Cache-Control: no-store``. Nothing about the token or the password is
logged by this module (Odoo's and the proxy's access logs do contain the
URL path: the link is single-purpose, expires and runs out after 3
downloads; see DEPLOY.md for the nginx exclusion).
"""

import logging

from werkzeug.wrappers import Response

from odoo import SUPERUSER_ID, api, http
from odoo.http import request

_logger = logging.getLogger(__name__)
NO_STORE = [("Cache-Control", "no-store, no-cache, must-revalidate, private"),
            ("Pragma", "no-cache"), ("X-Robots-Tag", "noindex")]


class PbxLinphoneProvisioning(http.Controller):
    @http.route("/pbx_telephony/lp/<string:token>", type="http", auth="none",
                methods=["GET"], csrf=False, save_session=False, readonly=False)
    def linphone_config(self, token, **kw):
        env = api.Environment(request.env.cr, SUPERUSER_ID, {})
        Token = env["pbx.telephony.provision.token"]
        ip = request.httprequest.remote_addr or ""
        user_agent = request.httprequest.headers.get("User-Agent", "")
        limited, count = Token._pbx_rate_limited(ip)
        if limited:
            if count < 2 * int(Token._pbx_param("provision_rate_limit") or 30):
                env["pbx.telephony.provision.log"]._pbx_add(ip, user_agent, "rate_limited",
                                                              "rate_limited")
            _logger.warning("pbx_telephony: Linphone setup rate limit for %s", ip)
            return Response("Too many requests", status=429, headers=NO_STORE,
                            content_type="text/plain")
        extension = Token._pbx_redeem(token, ip, user_agent)
        if not extension:
            return Response("Not found", status=404, headers=NO_STORE, content_type="text/plain")
        _logger.info("pbx_telephony: Linphone setup served for extension %s to %s",
                     extension.number, ip)
        body = Token._pbx_linphone_xml(extension)
        return Response(body, status=200, headers=NO_STORE,
                        content_type="application/xml; charset=utf-8")
