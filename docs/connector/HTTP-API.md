# Connector HTTP API

Server: `[recordings] bind:port` (default `127.0.0.1:8765`). The port speaks **plain HTTP**: the
connector builds no TLS. Bind to a LAN or VPN address only, or keep `127.0.0.1` and put a TLS
reverse proxy in front (see "TLS" below). Never bind a public interface.

**WARNING: this API carries SIP secrets** (extension passwords, the admin token, signed recording
URLs). If Odoo is not on the same host as the PBX, you MUST use one of: (a) a TLS reverse proxy
in front of the connector (Odoo uses the `https://` URL), or (b) a WireGuard or other VPN tunnel
between Odoo and the PBX with the connector bound to the tunnel address. Plain HTTP over a LAN is
acceptable only on an isolated, trusted segment (a dedicated VLAN with no other hosts and no
guest or Wi-Fi access). Plain HTTP over the internet is never acceptable.

Every request except `GET /recording` needs:

- a client IP in `[recordings] allowed_ips` (exact IPs or CIDR ranges, for example
  `192.0.2.20, 10.0.8.0/24`; an empty list allows nobody), and
- the header `X-PBX-Connector-Token: <[recordings] admin_token>` (compared in constant time; an
  empty `admin_token` refuses everything).

`GET /recording` needs an allowed client IP and a valid signature instead of the token. The
signature key is `[recordings] secret`, a different secret from `admin_token`.

Failed token or signature checks are counted per source IP: more than `fail_limit` (default 10)
in `fail_window` seconds (default 300) answer **HTTP 429** until the oldest failure leaves the
window, even for the right token. The counter is in memory (a restart clears it). Behind a reverse
proxy every client has the proxy address: the limit then applies to the proxy as a whole, so use
the proxy's own limits too. `[botcall]` uses the same limiter and CIDR lists.

| Method and path | Purpose |
|---|---|
| `GET /recording?file=YYYY/MM/DD/name.wav&exp=<unix>&sig=<hex>` | stream a recording (one `Range` supported). `sig = HMAC-SHA256(secret, "<file>\n<exp>")`, `exp` at most `max_ttl` seconds ahead. Voicemail: `file=voicemail/<context>/<box>/<msg id>` for allowed boxes. |
| `POST /c2c` | click-to-call job from Odoo (see `pbx_connector/c2c.py`) |
| `POST /tts` | `{"text": "..."}` -> `{"ok": true, "sound": "tts/<hash>"}` (flite) |
| `GET /pbx/extensions` | extensions as FreePBX has them (secrets hidden) |
| `POST /pbx/extensions` | create, update, delete, enable, disable extensions (needs `[pbxadmin] enabled = true`) |
| `POST /pbx/spy` | listen in, whisper or join a live call |
| `POST /pbx/ringmode` | set a person's ring mode |
| `GET /pbx/gateways`, `POST /pbx/gateways/port` | FXS gateway ports |
| `GET /pbx/status`, `GET /pbx/health`, `GET /pbx/auth-failures` | phone board, health and failed-login data |
| `GET /pbx/ldap-reader` | directory reader password for phone setup |

Optional second listeners (own bind address, same process): `[board]` pages (`/board/<name>`),
`[botcall]` (`POST /botcall/call`, header `X-PBX-Token`).

## TLS

Keep the connector on `bind = 127.0.0.1` and let a proxy on the same host listen on the LAN/VPN
address. The connector then sees `127.0.0.1` as the client: list `127.0.0.1` in `allowed_ips` and restrict
the real clients in the proxy (as below). Set the Odoo connector URL to the proxy's
HTTPS URL.

Caddy (`/etc/caddy/Caddyfile`):

```
pbx.example.com:8443 {
    @odoo remote_ip 192.0.2.20
    handle @odoo {
        reverse_proxy 127.0.0.1:8765
    }
    respond 403
}
```

nginx:

```
server {
    listen 8443 ssl;
    server_name pbx.example.com;
    ssl_certificate     /etc/ssl/pbx/fullchain.pem;
    ssl_certificate_key /etc/ssl/pbx/privkey.pem;
    allow 192.0.2.20;
    deny  all;
    client_max_body_size 256k;
    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
    }
}
```

On a private network without a proxy, a VPN (WireGuard, IPsec) between the Odoo host and the
PBX gives the same protection.
