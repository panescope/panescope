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
  expiry, or the email leaving the allow-list. In proxy mode Panescope does this for certificates only when
  `[auth] client_ca` and `crl` are set (off by default) and the proxy hands over the certificate in `X-Auth-Cert`
  ([`docs/relay.md`](docs/relay.md#let-panescope-check-the-certificate-too)), counted from when the new list is in
  the file `crl` names; otherwise revoking is your proxy's job. Logins the proxy sends as an email are not covered.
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
  authenticate every request and overwrite the identity headers, `X-Auth-Cert` included, on every route
  ([`docs/relay.md`](docs/relay.md)).

## Several machines under one console (experimental)

This applies only to an instance that is a hub (`[hub] enabled`, off by default) or a member (it ran `panescope
join`; none by default). An instance that is neither opens no new port and makes no new outbound connection, and
the hub's two routes need the login like any other path (and then answer 404). How to use it: [`README.md`](README.md#several-machines-under-one-console).

A member opens one outbound websocket to its hub. The hub sends browser requests and terminal streams down it, and
the member answers on the same link. Trust runs both ways and is limited both ways.

**What a member trusts its hub for, and what it does not.**

- It trusts the hub for who the user is: the hub does the login and the `Origin` check and names the identity, and
  the member records it as `hub:<hub host[:port]>/<identity>` in its audit log. A hub that is taken over, or a device
  with full access to it, reaches every group the member has not refused.
- It applies its own switches first. Before anything of the app runs, a request from the hub must be a route in
  the member's own table that is served over the link and is not in `[member] refuse` (`sessions`, `file-writes`,
  `system-actions`, `code`); otherwise it gets 403. A route in no list is refused, and so are the pages, VS Code
  and the working-HTML run routes, and the hub's own routes. Nothing sent over the link changes these switches; for file
  writes see Known limits.
- It links only to the hub whose public key it stored at the join, and runs a handshake in which each side signs the
  other's fresh challenge; no other key is accepted, so streams come from that hub alone. A request from the hub
  enters the app through the link's own code, never through a header or an address: nothing sent to the member's
  own port can pass as one.
- It verifies TLS toward the hub every time, host name included, TLS 1.2 or newer. A hub that serves the instance
  CA's certificate has that CA's fingerprint in the invite: the member takes the CA from the hub's certificate chain,
  keeps it only if the fingerprint matches, and trusts it for that hub alone. Otherwise (proxy mode, or your own
  `[tls] cert`) it uses the system's trust.
- It reads each stream's header strictly: exactly the expected fields, a path under `/api/` or `/ws/` and nine
  request headers; anything else is refused and the link stays up.

**What the hub does not trust a member for.** Everything a member answers is served on the hub's address, so the hub
filters every answer:

- Of a member's response headers only `Content-Type`, `Content-Length`, `Content-Range`, `Accept-Ranges`, `ETag`,
  `Last-Modified`, `Cache-Control` and `Content-Disposition` pass. No `Set-Cookie` and no redirect (any 3xx but 304
  is answered 502).
- A route that returns JSON must say `application/json`, else 502; the file routes serve only the media types
  those routes produce and anything else as `application/octet-stream`.
- The hub sets, whatever the member sent, a content policy with `sandbox` (no script runs, nothing is framed),
  `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` and `Cross-Origin-Resource-Policy:
  same-origin`.
- A machine's pages are the hub's own web app, never anything the member sends. A member's websocket messages are
  capped at 4 MiB, a JSON answer at 64 MiB; a message of an unknown kind or text that is not UTF-8 closes the stream.
- The hub forwards only the content headers, `Range`, `If-None-Match`, `If-Range` and `Sec-Fetch-*`, as the browser
  sent them. Cookies, the identity headers and the proxy secret never go to a member. The hub's gate judges the
  path behind `/m/<name>`, so the cross-site, `Origin` and content-type rules hold there as on the hub's own
  routes, and a certificate limited to decisions gets nothing under `/m/`.
- A hub accepts no stream that a member opens.

A member can still lie about what it holds (wrong numbers, file names or terminal output). The filter stops it from
running script on the hub's address or setting cookies there, not from showing false data.

**The two routes that answer without a login.** A member cannot carry a browser login, so on a hub exactly
`POST /hub/join` and the websocket `/hub/link` pass the gate without one. Everything else about the gate still
holds for them: the secret in proxy mode, TLS in standalone mode, and a request with a header that only a browser
sends (`Origin`, `Sec-Fetch-*`) is refused. On an instance without the hub role both are refused like any other
path.

- `POST /hub/join` is found only while an invite is open (else 404), takes JSON only, reads at most 4 KiB within 10
  seconds, and answers every wrong, used or expired code with the same 403. There is no lockout, because behind a
  proxy every caller has one address and a lockout would let anyone block joins; the code is 256 random bits
  instead. The hub stores only its SHA-256 and spends the invite on the first join that names it, even when that
  join then fails. At most 64 invites and 256 machines are open at once. An invite is valid 15 minutes: until it is
  used or expires, whoever holds it can join under its name. Every successful join is written to the hub's audit
  log.
- `/hub/link` lets in a member only after the key handshake. The hub looks the member's public key up before it
  signs anything: a key it does not hold, including a removed machine's, is refused, and so is a link when the
  machine list cannot be read. Its message size is capped; a hub that runs without that cap (not started through
  `panescope serve`) refuses every link.

**The pages of all machines.** A hub asks each linked machine of its own minor version for a small summary (about every minute, every 10
seconds while somebody looks) and, when a page asks, for its open decisions. No person is behind these requests:
they carry the fixed identity `panescope:collector`. An email login that starts with `panescope:` is refused in
both auth modes, and a certificate's identity always starts with `cert:`. A member serves that identity `GET /api/system/summary` and `GET /api/decisions/open` only (a member that runs an
older build does not apply this limit). The limit does not restrain a taken-over hub, which can name any identity.
The hub bounds each answer in time and size, checks the type and range of every field it uses, drops fields it does
not know and refuses a wrong answer as a whole; the pages show a machine's text as text. The two combined lists
need a login with full access.

A member that lies can still show wrong numbers and invented decisions (an answer to one goes to that machine
only). It can claim to have no critical alarm, no alarms source, a build too old for the summary, or another
minor version, and so never be pushed while it stays linked; it can claim alarms and cause pushes. It cannot hide from the hub that it has no link.

**Phone pushes** (`[notify]`, off by default) go from the hub to the ntfy server you name: a fixed text and the
address of the hub's Machines page, naming no machine. Whoever runs that server sees that a push happened, when,
from which network address, and the hub's address. Whoever has the topic reads the pushes and can send their own,
with any link. The hub reads it from a file only its user can read, at its start and at each push, and writes it to no log or
answer. Muting a machine needs a full login and is written to the audit log. Nobody watches the hub: if it is
down, or cannot reach the ntfy server, no push arrives. Before you start a release from before this feature,
remove `[notify]` from `panescope.toml`: it refuses unknown keys and does not start.

**Keys, and where they are.** Ed25519 key pairs, made on the machine that uses them. The hub's private key is
`<state>/hub/key.pem`; the members' public keys are in `machines.json` and the hashes of open invites in
`invites.json`. A member's private key is `<state>/member/key.pem`; `hub.json` holds the hub's address, the name the
hub gave, the hub's public key and the hub's CA when there is one. `<state>` is `[paths] state_dir`, by default
`~/.local/state/panescope`. The folders must be owned by the user with mode `0700`; the files are written `0600` by
atomic rename. A symlink, a wrong owner, a wrong folder mode or a file that cannot be read in full is refused: the
hub then accepts no key and the member makes no link, until it is fixed. Whoever can read a `key.pem` can speak as
that hub or machine; keep them out of backups that leave your hands.

**What removal does.** `panescope hub remove NAME` deletes the machine's public key and any open invite for it.
A running hub looks at the list once a second, then closes the link and every stream on it, in both auth modes;
the old key is refused after that. A member that is linked at that moment deletes its keys; one that was off keeps
them and is refused. Only a removal announced on the authenticated link deletes a member's keys, and a hub that
cannot read its list closes links without that announcement. `panescope leave` deletes the member's keys; the hub
keeps listing the machine until it is removed there.

## Known limits

- All processes of all users are shown in the System view, as `ps` would show them. Command lines of other users'
  processes are therefore visible to everyone you let in.
- Google login sessions live in memory: a restart signs everyone out.
- A revoke cuts a response in flight within about two seconds, but what is already on its way (in the network's and
  the browser's buffers) still arrives.
- In proxy mode Panescope watches only the connections of certificates it checks itself (`[auth] client_ca` and
  `crl` set). Without the keys, and for a login the proxy sends as an email, cutting an open connection is your
  proxy's job: an open terminal of a login removed at the proxy ends when its connection drops.
- Chrome lists every client certificate you have when it asks for one, not only Panescope's
  ([`docs/troubleshooting.md`](docs/troubleshooting.md)).
- Several machines: on a hub in proxy mode a logout ends an open terminal or transfer on a member only when the
  proxy drops the browser's connection, and so does a revoked certificate unless the hub has `[auth] client_ca`
  and `crl` set (without them, restart nginx). With the keys set, and in standalone mode, a revoke ends it within
  about two seconds.
- Several machines: every identity with full access to a hub may open every machine of that hub. There are no
  groups or per-machine rights yet; a certificate limited to decisions gets no machine.
- Several machines: a terminal on a member is a shell with all of that user's rights, the member's keys and
  configuration included. Refusing `sessions` removes terminals. Unless the member refuses `file-writes`, a
  full-access user of the hub can write any file under the member's projects roots. When a root holds the home
  folder (what `init` picks when there is no `~/Projects`), that includes the member's state folder (keys), its
  `panescope.toml` (so `[member] refuse` can be undone at the next start) and shell or systemd start files (so
  commands run as that user). Refusing `sessions` without `file-writes` does not keep a hub out of a shell. Reads (files, System, Storage, processes,
  decisions) cannot be refused.
- Several machines: a member removed while it was off keeps its keys until you run `panescope leave` there; the
  hub refuses them, and the member retries with a growing pause, up to 5 minutes apart.
- Several machines: the invite is not encrypted and is not tied to a machine; protect it for its 15 minutes.

## No telemetry

Panescope sends nothing to its authors or to anyone else. It makes outbound connections only to what you
configure: your Netdata, Google (when you turn on Google login), the hub you joined (when you join one) and, on a
hub with phone pushes on, the ntfy server. One command contacts Microsoft, and only
when you run it: `panescope code install` asks Microsoft's update service (`update.code.visualstudio.com`) for
the newest VS Code CLI and downloads it from the https address that service names, checked against the
service's SHA-256 checksum ([`docs/install.md`](docs/install.md#vs-code-in-the-browser-optional)). The VS Code
server, when you use it, is Microsoft's own program and makes its own connections (its first start downloads
the matching server from Microsoft).
