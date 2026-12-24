# Relay mode: nginx on a server, a reverse SSH tunnel to your workstation

Use this when your workstation cannot be reached from the internet (behind NAT or a firewall that blocks incoming connections) but you have a
small server that can, or when you want a public host name with a real TLS certificate and a login you already run.

```
browser ──https──▶ nginx on the server (TLS, login, security headers)
                     │ adds X-Panescope-Secret, sets X-Auth-Email / X-Auth-Cert-Subject / X-Auth-Cert
                     ▼ 127.0.0.1:9180 on the server
                   reverse SSH tunnel (started by the workstation)
                     ▼ 127.0.0.1:8765 on the workstation
                   panescope (mode "proxy", loopback only)
```

In proxy mode Panescope does **no login of its own**. It listens on loopback only and admits a request that
carries the shared secret header and an identity: it takes the user's identity from the headers your proxy sets,
and refuses (403) a request with neither a non-empty `X-Auth-Email` nor a non-empty `X-Auth-Cert-Subject`. A
certificate subject with `OU=decisions` reaches the decision routes only, whatever else is sent
([install](install.md#certificates-for-the-decision-page-only)). So the proxy must:

1. authenticate every request before it reaches Panescope (client certificates, or a login such as oauth2-proxy);
2. add `X-Panescope-Secret` with the secret, and never let a client's own value through;
3. **overwrite** `X-Auth-Email`, `X-Auth-Cert-Subject` and `X-Auth-Cert` on every route, with the verified value
   or with an empty one. A client that can send its own `X-Auth-Email` can claim to be anyone in the audit log.
   A certificate is not a secret, so a client that can send its own `X-Auth-Cert` and `X-Auth-Cert-Subject` can
   pass for another device by sending that device's certificate;
4. set the security headers itself (Panescope adds none in proxy mode): `Strict-Transport-Security`,
   `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, and `X-Frame-Options: DENY` everywhere except
   under `/code/`, where the editor frames its own pages.

In nginx, `proxy_set_header` replaces a header the client sent, and an empty value drops it; both do the overwrite.

The host names below are examples: `panescope.example.org` is the public name, `relay` is the server as your SSH
config knows it. Port `9180` on the server is any free loopback port.

## 1. The workstation

Install Panescope as in [`install.md`](install.md) up to `panescope init`. Then edit `panescope.toml`:

```toml
[auth]
mode = "proxy"

[server]
secret_file = "~/.config/panescope/secret"     # written by init, mode 0600
bind = "127.0.0.1"                             # proxy mode refuses anything but loopback
port = 8765
origin = "https://panescope.example.org"       # exactly what the browser shows, no trailing slash
```

The secret must be at least 32 characters; `init` wrote one. `PANESCOPE_SECRET` in the service's environment
overrides the file. Then `panescope service install` and `panescope doctor`.

Panescope serves the web app itself, so the proxy forwards every path. On the workstation, a request without the
secret is refused:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/api/health        # 401
```

## 2. The tunnel

On the server, make a user for the tunnel (here `tunnel`) and allow its key nothing but this one forward. In its
`~/.ssh/authorized_keys`:

```
restrict,port-forwarding,permitlisten="127.0.0.1:9180" ssh-ed25519 AAAA… panescope-tunnel
```

`permitlisten` needs OpenSSH 7.8 or newer on the server. Leave `GatewayPorts` at its default (`no`), so the
forwarded port listens on the server's loopback only.

On the workstation, a systemd user unit keeps the tunnel up,
`~/.config/systemd/user/panescope-tunnel.service`:

```ini
[Unit]
Description=Reverse SSH tunnel for Panescope
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/ssh -T -N \
    -o BatchMode=yes \
    -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=30 \
    -o ServerAliveCountMax=4 \
    -R 127.0.0.1:9180:127.0.0.1:8765 \
    relay
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now panescope-tunnel
```

`relay` is a `Host` entry in `~/.ssh/config` with the server's address, `User tunnel` and the key. Accept the
server's host key once by hand first; `BatchMode` will not ask.

## 3. The server's nginx

Get a TLS certificate for the host name (for example with certbot). Put the secret into a file only root can read,
`/etc/nginx/snippets/panescope-secret.conf` (mode `0600`):

```nginx
proxy_set_header X-Panescope-Secret "<the content of ~/.config/panescope/secret>";
```

Copy it over SSH rather than typing it on a command line, and keep it out of any repository.

### Login with client certificates

The devices use certificates from the workstation's instance CA, exactly as in standalone mode. Copy the CA's
public files to the server (never `ca.key`):

```bash
scp ~/.config/panescope/ca/ca.crt ~/.config/panescope/ca/crl.pem relay:/tmp/
# on the server: sudo install -D -m 644 /tmp/ca.crt /tmp/crl.pem -t /etc/nginx/panescope/
```

Then the site, for example `/etc/nginx/sites-available/panescope.example.org`:

```nginx
map $http_upgrade $panescope_connection {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl;
    server_name panescope.example.org;
    ssl_certificate     /etc/letsencrypt/live/panescope.example.org/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/panescope.example.org/privkey.pem;

    # Only devices with a valid, unrevoked certificate from the instance CA get in.
    ssl_client_certificate /etc/nginx/panescope/ca.crt;
    ssl_crl                /etc/nginx/panescope/crl.pem;
    ssl_verify_client      on;
    ssl_verify_depth       1;

    client_max_body_size 200M;            # Panescope's upload limit ([files] upload_max)

    location / {
        proxy_pass http://127.0.0.1:9180;
        include /etc/nginx/snippets/panescope-secret.conf;
        proxy_set_header X-Auth-Cert-Subject $ssl_client_s_dn;
        proxy_set_header X-Auth-Cert         $ssl_client_escaped_cert;   # the certificate itself
        proxy_set_header X-Auth-Email        "";       # overwrite: never trust a client's value
        proxy_set_header Host                $host;
        proxy_set_header X-Forwarded-For     $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto   $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection $panescope_connection;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_buffering off;

        add_header Strict-Transport-Security "max-age=31536000" always;
        add_header X-Content-Type-Options    "nosniff" always;
        add_header Referrer-Policy           "same-origin" always;
        add_header X-Frame-Options           "DENY" always;
    }

    # VS Code in the browser frames its own pages: the same proxy settings, no frame headers.
    location ^~ /code/ {
        proxy_pass http://127.0.0.1:9180;
        include /etc/nginx/snippets/panescope-secret.conf;
        proxy_set_header X-Auth-Cert-Subject $ssl_client_s_dn;
        proxy_set_header X-Auth-Cert         $ssl_client_escaped_cert;
        proxy_set_header X-Auth-Email        "";
        proxy_set_header Host                $host;
        proxy_set_header X-Forwarded-For     $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto   $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection $panescope_connection;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
        proxy_buffering off;

        add_header Strict-Transport-Security "max-age=31536000" always;
        add_header X-Content-Type-Options    "nosniff" always;
        add_header Referrer-Policy           "same-origin" always;
    }
}
```

`proxy_set_header` and `add_header` are not inherited into a location that sets its own, which is why each location
carries the full set. Then `sudo nginx -t && sudo systemctl reload nginx`.

### Let Panescope check the certificate too

By default the proxy alone judges client certificates, and reloading nginx with a new list does not do all of a
revoke: a browser that resumes an earlier TLS session is not checked against the new list (sessions survive a
reload when nginx has a shared session cache, as certbot's settings give it), and a terminal that is already open
stays open. With the two keys below, Panescope checks the certificate itself on every request and websocket,
and watches the open ones. They are off by default.

```toml
[auth]                                         # the section you already have: add the two keys to it
mode = "proxy"
client_ca = "~/.config/panescope/ca/ca.crt"    # the CA that issues the device certificates
crl = "~/.config/panescope/ca/crl.pem"         # its revocation list
```

Set both or neither: one without the other, an empty value, or either of them in standalone mode, and the service
does not start.

**The header.** The proxy sends the certificate in `X-Auth-Cert`, URL-encoded PEM, which is what nginx's
`$ssl_client_escaped_cert` holds (the site above already sends it). It goes together with `X-Auth-Cert-Subject`:
both filled from the same verified certificate, or both empty. Like the other identity headers it must be
overwritten on every route. Set up the proxy first, then add the keys and restart the service; with the keys set
and no header, every certificate is refused.

**The two files** must be readable by the user Panescope runs as. If the CA is this workstation's instance CA,
name its own files as above (when `PANESCOPE_CONFIG` is set, they are in `ca/` beside that config file):
`panescope cert revoke` writes the list there, so it takes effect in Panescope with nothing to copy. If the list
is written on another machine, copy each new one to the workstation, to a temporary name beside the old file, and
then rename it over the old one. Panescope reads a changed file by itself, without a restart.

**What is refused** (403), with or without an email beside it:

- a certificate subject without its certificate, or a certificate without its subject;
- either header sent twice, or an `X-Auth-Cert` that is longer than 8000 bytes or is not exactly one URL-encoded
  PEM certificate;
- a certificate that is revoked, outside its dates, limited to uses other than client authentication, or not
  issued directly by the CA that signed the list;
- a certificate without a readable device name (exactly one `CN`, of at most 40 lower-case letters, digits and
  hyphens, not starting with a hyphen), or with an `OU` other than one `OU=decisions`;
- a certificate whose device name or scope is not what `X-Auth-Cert-Subject` says;
- every certificate, while the list or the CA file is missing or unreadable, the list has no end date, is past
  it or is not signed by a CA in `client_ca`, or that CA is outside its own dates.

If `client_ca` holds several CAs, only certificates of the one that signed the list are accepted. A CA renewed
with the same key and name may be in the file beside the old one.

**What closes.** Once the new list is in the file `crl` names, the revoked certificate's next request is refused,
also on a resumed TLS session, and within about two seconds its open terminals and event streams close and a
response still being sent to it (a download, a VS Code page) is cut off. A list or CA file that goes missing or
breaks does the same to every certificate. When a certificate, the list or the CA simply reaches its end date, new
requests are refused at once and open connections close within about a minute.

**Email logins are not covered.** A login that comes through the proxy as `X-Auth-Email` alone is not watched:
when you remove it at the proxy, a terminal it already has open ends only when its connection drops. If a request
carries both an email and a certificate, the certificate is checked and watched as above.

### Revoking a device in relay mode

`panescope cert revoke <device>` writes a new `crl.pem` on the workstation; nginx knows nothing of it until you
copy it to the server (the `scp` above). What to do with nginx then depends on the keys:

- **With `client_ca` and `crl` set**, the revoke holds in Panescope as soon as the file `crl` names is the new list.
  Still copy the list to the server and reload nginx: nginx then turns the device away itself at its next full TLS
  handshake. It also keeps nginx's copy in date; once that copy is past its end date, nginx refuses every
  certificate.
- **Without them**, **restart** nginx, do not merely reload it: after a reload, a browser can resume its earlier
  TLS session and get in without its certificate being checked against the new list. A restart also closes the
  device's open websockets.

### Login with Google through oauth2-proxy

Instead of client certificates (or as a second way in), run [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/)
on the server on `127.0.0.1:4180`, with your email allow-list, and gate the site with nginx's `auth_request`:

```nginx
    auth_request /oauth2/auth;
    error_page 401 = @signin;
    auth_request_set $panescope_email $upstream_http_x_auth_request_email;

    location @signin { return 302 /oauth2/sign_in?rd=$scheme://$host$request_uri; }
    location /oauth2/ {
        auth_request off;
        proxy_pass http://127.0.0.1:4180;
        proxy_set_header X-Auth-Cert "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location = /oauth2/auth {
        internal;
        auth_request off;
        proxy_pass http://127.0.0.1:4180;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header X-Auth-Cert "";
        proxy_set_header Host $host;
    }
```

In the proxied locations, send `proxy_set_header X-Auth-Email $panescope_email;`,
`proxy_set_header X-Auth-Cert-Subject "";` and `proxy_set_header X-Auth-Cert "";`, and leave out the
`ssl_verify_client` lines. oauth2-proxy needs
`--set-xauthrequest` so that it returns the email, and the redirect URI `https://panescope.example.org/oauth2/callback`
registered with Google. Panescope's own `[auth] google_*` keys play no part in proxy mode.

To accept both a certificate and Google, set `ssl_verify_client optional`, let a verified certificate
(`$ssl_client_verify = SUCCESS`) answer the `auth_request` itself, and send the certificate subject and the
certificate only in that case, both under the same condition:

```nginx
# beside the site's first map, outside the server block
map $ssl_client_verify $panescope_cert_dn  { default ""; SUCCESS $ssl_client_s_dn; }
map $ssl_client_verify $panescope_cert_pem { default ""; SUCCESS $ssl_client_escaped_cert; }

# in every location that passes requests to Panescope
        proxy_set_header X-Auth-Cert-Subject $panescope_cert_dn;
        proxy_set_header X-Auth-Cert         $panescope_cert_pem;
        proxy_set_header X-Auth-Email        $panescope_email;
```

Test such a combined gate carefully: every path must still refuse a client that has neither.

A hub (several machines under one console, experimental) behind this site needs two more locations and
`ssl_verify_client optional`: [README](../README.md#a-hub-behind-a-reverse-proxy).

## 4. Check it

- From a browser without a certificate (or a Google session): refused.
- With one: the panel loads, a terminal opens and types (websockets pass), an upload works.
- `panescope doctor` on the workstation is clean, and `journalctl --user -u panescope` shows your identity
  (`cert:<device>` or the email) on changing requests.
- On the server, `curl -s http://127.0.0.1:9180/api/health` without the header gives 401: the tunnel works and the
  secret gate holds.

## Alternative: Cloudflare Tunnel

`cloudflared` on the workstation can replace the server and the SSH tunnel, with Cloudflare Access doing the
login. Panescope still needs something in front of it that adds the secret and the identity headers, so the tunnel
points at a local nginx on the workstation, which proxies to `127.0.0.1:8765` as above and takes the email from
Access (`Cf-Access-Authenticated-User-Email`).

One thing changes: that local nginx is reachable by every program and user on the workstation, not only by
`cloudflared`. Anything that reaches it without passing Access would get in. So the local nginx must either verify
the Access token (`Cf-Access-Jwt-Assertion`) on every request, or listen where only `cloudflared` can connect (a Unix
socket readable by its user alone).

This setup is not tested by the project yet; treat it as an outline.
