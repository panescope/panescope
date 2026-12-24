# Troubleshooting

Start with `panescope doctor`: it checks the config, the TLS files, the certificates' expiry, the address and the
optional dependencies, and prints the command that fixes each problem it finds. The service's log is
`journalctl --user -u panescope`.

## The browser is refused, or says a certificate is required

In standalone mode a browser gets in only with a device certificate from this instance's CA (or a Google session,
when that is on). A browser without one gets a page that says a certificate is required.

- Did the device get both files? The CA (`panescope cert ca-cert > panescope-ca.crt`), installed as a trusted
  root, and the device's `.p12` ([install](install.md#give-a-browser-a-certificate)). Restart the browser after
  importing; Chrome remembers its earlier choice until then.
- `panescope cert list` shows each certificate's status. A revoked or expired one is refused: issue a new one.
- Did the browser offer a certificate from another install, or an old one? See the next two sections.

## Chrome lists all my client certificates, not only Panescope's

When a site asks for a client certificate, a server can name the CAs it accepts, and Chrome then offers only
certificates from those. Panescope's TLS layer (Python's `ssl` module) cannot send that list, so Chrome shows every
client certificate you have. Pick the one named after your device.

To make Chrome pick it by itself, set the Chrome policy `AutoSelectCertificateForUrls` for the panel's address and
your CA's name. Find the CA's name with:

```bash
panescope cert ca-cert | openssl x509 -noout -subject
```

- **Linux:** a file such as `/etc/opt/chrome/policies/managed/panescope.json` (Chromium:
  `/etc/chromium/policies/managed/`):

  ```json
  {
    "AutoSelectCertificateForUrls": [
      "{\"pattern\":\"https://localhost:8765\",\"filter\":{\"ISSUER\":{\"CN\":\"Panescope Device CA (myhost 2026-01-31 3f2a)\"}}}"
    ]
  }
  ```

- **Windows:** in the registry key `HKEY_LOCAL_MACHINE\SOFTWARE\Policies\Google\Chrome\AutoSelectCertificateForUrls`,
  a string value named `1` with the same JSON as one line:
  `{"pattern":"https://localhost:8765","filter":{"ISSUER":{"CN":"Panescope Device CA (myhost 2026-01-31 3f2a)"}}}`.

Use your own address and CA name. `chrome://policy` shows whether Chrome read it.

## Removing an old or revoked certificate from a device

- **Windows:** run `certmgr.msc`. Device certificates are under Personal → Certificates; the CA is under Trusted
  Root Certification Authorities → Certificates. Delete them, then restart the browser.
- **Android:** Settings → Security → Encryption & credentials → User credentials (device certificates) and Trusted
  credentials → User (the CA).
- **Chrome on Linux, Firefox:** the certificate manager in the browser's settings, under Your certificates and
  Authorities (current Chrome: Local certificates → Installed by you).

Each install's CA has its own name, with the host, the date and four random hex digits, so CAs from several
installs can be told apart. To be sure which one a device holds, compare its serial number or fingerprint with
`panescope cert ca-cert | openssl x509 -noout -serial -fingerprint -sha256`.

## The browser warns that the connection is not private

- The CA is not installed as a trusted root on that device, or was installed in the wrong store (Windows: it must
  go into Trusted Root Certification Authorities).
- You opened an address the server certificate does not name. `panescope doctor` says so under "Address". Issue a
  certificate for it (`panescope cert server --name <host-or-ip>`) and restart the service
  ([install](install.md#another-address)).
- The server certificate has expired. The panel and `doctor` warn 30 days ahead; renew with `panescope cert server`
  and restart.

## Every device is refused at once

The revocation list (CRL) has an end date; once it passes, every device certificate is refused. `panescope cert crl`
writes a new one. In standalone mode the panel warns 30 days ahead. Behind a proxy, see the next section.

## Behind a proxy, every certificate is refused

First find who refuses. If the proxy does (nginx answers 400, "The SSL certificate error"), look at its own log
and its copy of the list: an nginx `ssl_crl` past its end date refuses every certificate, until you copy a new list
to the server and reload nginx. If Panescope does (403, and `journalctl --user -u panescope` has
`reject` lines), this applies when `[auth] client_ca` and `crl` are set ([relay](relay.md)):

- Run `panescope doctor`. Its "Revocation list" line says whether the list can be read, is signed by the CA in
  `client_ca`, and when it ends. A "Client CA" line appears when that CA is outside its dates or ends within 30
  days. These are warnings: on their own they do not make `doctor` exit non-zero.
- "certificate subject without its certificate (X-Auth-Cert)" in the log: the proxy does not send
  `X-Auth-Cert`. In nginx: `proxy_set_header X-Auth-Cert $ssl_client_escaped_cert;` in every location that sends
  the subject.
- "revocation list unavailable" or "revocation list expired": the files named by the keys must exist, be readable
  by the user Panescope runs as, and the list must be in date. `panescope cert crl` on the machine that holds the
  CA writes a new one; if that is another machine, copy it over. A changed file is read without a restart.
- "client certificate not issued by the client CA": `client_ca` and `crl` belong to another CA than the one that
  issued the device certificates. With several CAs in `client_ca`, only the one that signed the list is accepted.

To go back to the proxy's check alone, remove both keys and restart the service; revoking then needs a restart of
nginx ([relay](relay.md#revoking-a-device-in-relay-mode)).

## "forbidden origin", or terminals do not connect

Changing requests and websockets must come from the configured origin. `[server] origin` must be exactly the URL in
the browser's address bar: scheme, host and port, no trailing slash. After changing it, restart the service.

## The Sessions view says tmux is missing or too old

Panescope needs tmux 3.8 or newer ([install](install.md#tmux)). Set `[tmux] bin` to a newer tmux if the one on `PATH`
is older, and restart. The other views work without it.

## A view says a dependency is missing

Netdata, NVIDIA's driver, Docker, git and VS Code are optional. The view says what is missing and how to install
it; after installing, press "Re-check" in that view.

## The service stops when I log out

Systemd stops a user's services at logout unless lingering is on: `sudo loginctl enable-linger $USER`.
`panescope service install` prints this when it is needed.

## Google login fails

- "redirect_uri_mismatch": the redirect URI registered with Google must be exactly `<origin>/auth/callback`.
- The account is refused: its email must be in `[auth] google_emails`.
- Everyone is signed out after a restart: sessions live in memory, by design.

## Relay mode

- 401 on every request: the proxy does not send `X-Panescope-Secret`, or sends a different value from the
  workstation's secret file.
- 403 on every request, with the right secret: the proxy sends neither `X-Auth-Email` nor
  `X-Auth-Cert-Subject` (both empty), so the request names nobody. A check that calls the workstation directly
  must send one of them too.
- 502 from nginx: the tunnel is down (`systemctl --user status panescope-tunnel` on the workstation) or Panescope is
  not running.
- A revoked device still gets in: with `[auth] client_ca` and `crl` set, check that the file `crl` names is the
  new list. Without them, copy the new `crl.pem` to the server and restart nginx
  ([relay](relay.md#revoking-a-device-in-relay-mode)).
