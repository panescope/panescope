# Security

## Reporting a vulnerability

Please do not open a public issue. Report it privately through GitHub's "Report a vulnerability" button on this
repository's Security tab, or by mail to alievabbas1@gmail.com. Say what you found, how to reproduce it and which version
(`panescope version`) you ran. Fixes go into the latest release only.

## Threat model

Panescope is a remote shell. It runs as one user and gives whoever passes its login that user's rights: open
terminals, read and write files under the projects roots, start tmux sessions, see every process on the machine.
**Anyone who gets past the login owns that account.** Run it as a user whose rights you are willing to hand to
every device and person you let in.

What it defends against:

- **Strangers on the network.** There is no mode without authentication and no switch to turn it off.
  - *standalone* (the default): Panescope terminates TLS itself. A request is admitted only with a client
    certificate issued by the instance's own CA, checked against the revocation list (CRL) on every request and
    websocket, or, when you turn it on, with a Google login whose email is on your allow-list. Plain HTTP is not
    served. It refuses to start on a non-loopback address unless TLS loads.
  - *proxy*: it binds `127.0.0.1` or `::1` only and refuses every request that lacks the shared secret header
    `X-Panescope-Secret` (compared in constant time) or names no user or certificate. Your proxy does the login;
    see [`docs/relay.md`](docs/relay.md).
  - In both modes a client certificate with `OU=decisions` in its subject (`panescope cert new <name> --scope
    decisions`) reaches the decision routes only; terminals, files, the editor and every other route refuse it. A
    subject with any other or a second `OU` is refused everywhere.
- **Other websites in your browser.** Websockets and every changing request must come from the configured origin;
  changing requests must send JSON (a few named exceptions, such as uploads, have their own rule). Every `/api`
  and `/ws` request that the browser marks cross-site, or that comes from an opaque origin (`Origin: null`), is
  refused. This stops cross-site request forgery.
- **Lost devices.** `panescope cert revoke <device>` takes effect without a restart: the device's next request is
  refused, and within about two seconds its open terminals and event streams close and a response still being
  sent to it (a download, a VS Code page) is cut off. The same happens when a Google login ends: sign-out,
  expiry, or the email leaving the allow-list.
- **Mistakes in the file browser.** File routes resolve every path on the server and refuse anything outside the
  configured projects roots. This guards against mistakes, not against people: anyone who can log in also has a
  terminal with the user's full rights. File contents are served so that a browser never runs them as part of the
  app.
- **Silent changes.** Every changing request is written to the audit log (the `panescope.audit` logger, in the
  service's journal) with the identity that made it. Text typed or pasted into a terminal is never logged.
- **Clickjacking and content sniffing.** In standalone mode every response carries `X-Content-Type-Options:
  nosniff`, `Referrer-Policy: same-origin`, `X-Frame-Options: DENY` and a `frame-ancestors 'none'` policy, except
  `/api/files/html/body` (an HTML file's Run), which only the panel's own run page may frame and so sends
  `SAMEORIGIN` and `frame-ancestors 'self'`. In proxy mode your proxy must set them, but must not force `DENY` or
  `frame-ancestors 'none'` on `/api/files/html/body`, or Run stops working.

What it does not defend against:

- Anyone who already has a shell as the same user, or root, on the machine.
- A device that holds a valid certificate, or a Google account on your allow-list. Revoke the certificate or
  remove the email.
- A leaked CA key. The instance CA signs the server certificate too, so a device that trusts the CA would accept a
  certificate for any site signed with a leaked key. Keep `~/.config/panescope/ca/ca.key` on this machine only, mode
  `0600`, and out of backups that leave your hands.
- A misconfigured proxy. In proxy mode Panescope trusts whatever identity your proxy sends; the proxy must
  authenticate every request and overwrite the identity headers ([`docs/relay.md`](docs/relay.md)).

## Known limits

- All processes of all users are shown in the System view, as `ps` would show them. Command lines of other users'
  processes are therefore visible to everyone you let in.
- Google login sessions live in memory: a restart signs everyone out.
- A revoke cuts a response in flight within about two seconds, but what is already on its way (in the network's and
  the browser's buffers) still arrives. In proxy mode Panescope does not watch open connections: cutting them on a
  revoke is your proxy's job.
- Chrome lists every client certificate you have when it asks for one, not only Panescope's
  ([`docs/troubleshooting.md`](docs/troubleshooting.md)).

## No telemetry

Panescope sends nothing to its authors or to anyone else. It makes outbound connections only to what you
configure: your Netdata and Google (when you turn on Google login). One command contacts Microsoft, and only
when you run it: `panescope code install` asks Microsoft's update service (`update.code.visualstudio.com`) for
the newest VS Code CLI and downloads it from the https address that service names, checked against the
service's SHA-256 checksum ([`docs/install.md`](docs/install.md#vs-code-in-the-browser-optional)). The VS Code
server, when you use it, is Microsoft's own program and makes its own connections (its first start downloads
the matching server from Microsoft).
