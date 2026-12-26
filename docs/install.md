# Install (standalone)

Standalone is the default: Panescope runs as a user service on your machine, terminates TLS itself and admits a
browser only with a client certificate from its own certificate authority (CA), or with a Google login you allow.
For a reverse proxy in front of it, see [`relay.md`](relay.md).

## What you need

- Linux with systemd (the service is a systemd user unit).
- Python 3.11 or newer and [`pipx`](https://pipx.pypa.io/); `panescope code install` needs 3.11.4 or newer.
- Node.js 24 and npm, to build the web app into the package.
- tmux 3.8 or newer (next section).
- Optional, each enabling more views: Netdata, an NVIDIA driver, Docker, git (the README's table), and VS Code
  in the browser (`panescope code install`, [below](#vs-code-in-the-browser-optional)).

### tmux

Panescope watches your tmux server through tmux's control mode, and older versions of tmux can crash in that mode.
It therefore needs **tmux 3.8 or newer**; with an older one the Sessions view stays off and says so, and the other
views work. Distribution packages are often older. Any of these gives a current tmux:

```bash
conda install -c conda-forge tmux        # no root needed
brew install tmux                        # Homebrew / Linuxbrew
```

or build a release from <https://github.com/tmux/tmux/releases>. `panescope init` looks for tmux 3.8 or newer on
`PATH` and in `~/.local/bin`. A tmux elsewhere goes into the config:

```toml
[tmux]
bin = "/path/to/tmux"
```

Panescope shows the tmux server of the user it runs as, on the default socket (`[tmux] socket` picks another).

## Build and install

```bash
git clone https://github.com/panescope/panescope && cd panescope
bin/build-wheel                          # about a minute; writes dist/panescope-<version>-py3-none-any.whl
pipx install ./dist/panescope-*.whl
```

`bin/build-wheel` builds the web app (`npm ci`, `npm run build`) and packs it into the wheel. Set `PYTHON` to pick
the interpreter it builds with.

## Set up

```bash
panescope init
panescope service install
panescope doctor
```

`init` writes, and never overwrites without `--force` (which keeps a `.bak`):

- `~/.config/panescope/panescope.toml`, the commented config, with `[auth] mode = "standalone"`, the address
  `127.0.0.1:8765` and the origin `https://localhost:8765`;
- `~/.config/panescope/secret` (mode `0600`), used in proxy mode only;
- the instance CA and a server certificate in `~/.config/panescope/ca/`.

To open the panel from another machine, give `init` the address the browser will open
(`panescope init --address 192.0.2.10`; [Another address](#another-address)).

Set `PANESCOPE_CONFIG` to keep the config file elsewhere; every command reads the same variable. The secret and
the CA folder then live beside that file: `ca/` in the same folder (with
`PANESCOPE_CONFIG=/srv/panescope/panescope.toml`, the CA is in `/srv/panescope/ca/`). Set the variable the same
way for `init`, `cert`, `serve`, `doctor` and `service install` (the unit it writes carries it).

`service install` checks the config like `serve` does, then writes and starts the user unit `panescope.service`.
If it prints `sudo loginctl enable-linger $USER`, run that once: without it the service stops when you log out.
`panescope service status` and `panescope service uninstall` do what they say.

`doctor` checks the config, the TLS files, the certificates' expiry, the address and the optional dependencies,
and prints the command that fixes each problem. It exits non-zero when Panescope cannot start.

## Give a browser a certificate

Each device gets its own certificate, so you can revoke one without touching the others.

```bash
panescope cert new laptop                # name: lowercase letters, digits and dashes
panescope cert ca-cert > panescope-ca.crt
```

`cert new` writes `~/.config/panescope/ca/devices/laptop/laptop.p12` (under the CA folder beside your config when
`PANESCOPE_CONFIG` is set) and prints its password once (it is not
stored). The `.p12` holds the device's key and certificate only, so the device also trusts the CA once. Copy both
files to the device over a channel you trust, then:

- **Windows (Chrome, Edge):** double-click `panescope-ca.crt` → Install Certificate → Current User → "Place all
  certificates in the following store" → Browse… → Trusted Root Certification Authorities → Finish, and answer
  Yes to the security warning. Then double-click the `.p12` →
  Current User → the password → "Automatically select the certificate store". Restart the browser.
- **Android:** Settings → Security → Encryption & credentials → Install a certificate (the path differs by
  maker; searching Settings for "Install a certificate" finds it): the `.crt` as a "CA
  certificate", the `.p12` as a "VPN & app user certificate".
- **Linux (Chrome, Chromium):** Settings → Privacy and security → Security → Manage certificates. The `.crt`:
  Local certificates → Installed by you → Trusted Certificates → Import. The `.p12`: Your certificates → View
  imported certificates from Linux → Import. Older versions have two tabs instead: Authorities (trust it for
  websites) and Your certificates.
- **Firefox (any system):** Settings → Privacy & Security → Certificates → View Certificates (newer versions say "Manage
  certificates"; searching the settings for "certificates" finds it): the `.crt` under
  Authorities ("Trust this CA to identify websites"), the `.p12` under Your Certificates.
- **macOS, iPhone and iPad:** not tested yet. The files are the standard kind (a PEM CA certificate, a
  PKCS#12 file): on macOS, Keychain Access imports both and the CA is set to "Always Trust"; on iOS, after
  installing the CA's profile it must also be switched on under Settings → General → About → Certificate
  Trust Settings.

Open `https://localhost:8765` and pick the certificate when the browser asks. A browser without a usable
certificate gets a page that says so and how to install one.

`panescope cert list` shows every certificate issued. Certificates last 730 days by default (`--days`, at most 1100).

### Certificates for the decision page only

```bash
panescope cert new build-box --scope decisions   # OU=decisions in the subject
```

Such a certificate reaches the decision routes and nothing else: listing, reading, posting, withdrawing,
answering and objecting under `/api/decisions`. Every other route, every websocket (terminals included) and the
editor under `/code/` answer 403. Use it for a machine that posts questions to the decision page (the routes:
[decision-page.md](decision-page.md#posts-from-other-machines)); its key and
certificate are `key.pem` and `cert.pem` in `~/.config/panescope/ca/devices/<name>/`. The client that uses them on
that machine is one Python file in the decision skill's folder ([set up a machine](decision-page.md#set-up-a-machine)). A certificate whose subject
has any other `OU`, or more than one, is refused everywhere.

**Guard `ca/ca.key`.** The CA signs the server certificate too, so a device that trusts the CA would accept a
certificate for any site signed with a leaked key. Keep it on this machine only, mode `0600`.

## Revoke a device

```bash
panescope cert revoke laptop             # every certificate of that device; or a serial from `cert list`
```

No restart is needed: the device's next request is refused, and within about two seconds its open terminals and
event streams close and a download still in progress fails. Remove the certificate from the device too
([troubleshooting](troubleshooting.md)).

## Renewals

When the server certificate, the revocation list or a device certificate ends within 30 days, the panel shows a
banner over every view with the command that renews it, `doctor` lists it, and the service writes a warning to its
journal at start. A renewal clears the banner without a restart; a new server certificate needs one
(`systemctl --user restart panescope`).

## Another address

By default Panescope listens on `127.0.0.1:8765`. To open it from another machine:

- **Over SSH, nothing to change:** `ssh -L 8765:127.0.0.1:8765 <host>`, then open `https://localhost:8765` on your
  machine.
- **On your LAN or a VPN (for example a Tailscale address), on a new install:** give `init` the address the
  browser will open, an IP address, a host name or a URL, with a port if not 8765:

  ```bash
  panescope init --address 192.0.2.10            # or box.lan, box.lan:8443, https://box.lan:8443
  panescope doctor                               # "Address" says whether bind, origin and certificate agree
  ```

  `init` then writes `[server] bind`, `port` and `origin = "https://<address>:<port>"`, and issues the server
  certificate with that name besides `localhost` and `127.0.0.1`. The bind follows the address: `localhost`
  binds `127.0.0.1`, an IP address binds itself, and a host name binds the one address it resolves to. `init`
  stops without writing anything, and says to set the address by hand (below), when an IP address is not one of
  this machine's (an address behind NAT or a router's port forward), or when a name does not resolve, resolves to
  more than one address, to a loopback address (Debian maps the machine's own name to `127.0.1.1`) or to an
  address of another machine.

- **By hand, or on an existing install:** `init --address` refuses when a config exists, and `init --force
  --address …` writes a new config and secret (it keeps the CA and the device certificates, issues a new server
  certificate and keeps the previous pair as `server/cert.pem.bak` and `server/key.pem.bak`). To keep your config,
  set `[server] bind` to the address and `origin` to the URL the browser opens in `panescope.toml`, issue a
  server certificate that names it, and restart:

  ```bash
  panescope cert server --name 192.0.2.10        # an IP address or a host name; repeat --name for more
  systemctl --user restart panescope
  panescope doctor                               # "Address" says whether bind, origin and certificate agree
  ```

  Standalone binds a non-loopback address only once TLS loads. A certificate from elsewhere (Let's Encrypt,
  Tailscale) goes into `[tls] cert` and `key`; device certificates are still checked against the instance CA.

### The CA folder

The instance CA, the server certificate and the device certificates live in one folder (mode `0700`; `ca.key`
mode `0600`): `~/.config/panescope/ca/`, or `ca/` beside the config file when `PANESCOPE_CONFIG` is set. `[tls]
cert`, `key` and `client_ca` override the server pair and the CA certificate; the revocation list always comes
from the CA folder. A CA made before this rule sits in `~/.config/panescope/ca/` even when `PANESCOPE_CONFIG` is
set: `panescope doctor` names it and prints the `mv` that moves it beside the config, then restart.

The folder sits beside the path exactly as `PANESCOPE_CONFIG` gives it: a symlink puts it beside the link, and a
relative path beside wherever the command runs. Set the variable to an absolute path that is not a symlink.

## Google login (optional)

Devices without a certificate can then sign in with a Google account on your allow-list.

1. In Google Cloud Console, create an OAuth client of type "Web application" with the redirect URI
   `<origin>/auth/callback` (`https://localhost:8765/auth/callback` by default).
2. Put the client secret alone in a file with mode `0600`.
3. In `panescope.toml`:

   ```toml
   [auth]
   mode = "standalone"
   google_client_id = "….apps.googleusercontent.com"
   google_secret_file = "~/.config/panescope/google-secret"
   google_emails = ["you@example.com"]
   ```

4. `systemctl --user restart panescope`, then `panescope doctor`.

Sessions last 12 hours and live in memory, so a restart signs everyone out.

## VS Code in the browser (optional)

"Open in VS Code" on a project opens Microsoft's VS Code in a new tab, behind the same certificate or Google login
as the panel. It runs Microsoft's own `code serve-web`, which Panescope installs with one command:

```bash
panescope code install
```

It prints the link to Microsoft's licence for the VS Code server and asks whether you accept it; anything but `y`
or `yes` stops it before anything is downloaded. Then it:

1. asks Microsoft's update service (`update.code.visualstudio.com`) for the newest stable VS Code CLI for this
   machine (Linux x64 or arm64), downloads it from the address that answer names, and checks it against the
   SHA-256 checksum the same answer gives; a mismatch stops it before anything is unpacked;
2. unpacks the one file `code` into `[vscode] install_dir`/`code-<commit>` (default
   `~/.local/opt/panescope-code`) and points the link `current` there;
3. writes the user unit `~/.config/systemd/user/panescope-code.service` and runs `systemctl --user daemon-reload`.

The unit is not enabled: Panescope starts it on the first "Open in VS Code" and stops it after 2 hours without an
open editor. The server listens on a unix socket in a folder of mode `0700` in your runtime folder
(`$XDG_RUNTIME_DIR/panescope-code/`), never on a TCP port, and runs without a connection token: the folder's
permissions are what keeps other users of the machine out. The unit sets `UMask=0077`, so files and folders
created from the editor and its terminals are private to your user (mode `0600` or `0700`). Its first start downloads the VS Code server that
matches the CLI, again from Microsoft. Its data (extensions, settings) lives in `~/.local/share/panescope-code/`.

Run the command again to update to Microsoft's newest release; a running VS Code keeps its old version until
`systemctl --user restart panescope-code.service`. The command replaces only what it wrote itself: a unit
without its first-line marker, or a `current` link while no unit of Panescope exists, is replaced only with
`panescope code install --force` (an existing unit is kept as `panescope-code.service.bak`, or `.bak.1`, `.bak.2`
… when an earlier copy is there: a kept copy is never replaced). A unit that is a
symlink, and a `current` that is a real file or folder, are never replaced: remove them first.

VS Code is on unless `panescope.toml` says `enabled = false` under `[vscode]`. The unit always listens on the
default socket, so leave `[vscode] socket` unset. To remove it: `systemctl --user stop panescope-code.service`,
delete the unit file, `systemctl --user daemon-reload`, then delete `~/.local/opt/panescope-code` and
`~/.local/share/panescope-code`.

## Memory actions (optional, needs root)

The System view can clear the kernel's RAM cache ("Clear RAM cache" under the swap numbers). Panescope does not
run as root, so this goes through a small root helper: one Python file, shipped in the wheel, that does exactly
one thing, writing `3` to `/proc/sys/vm/drop_caches`, and refuses any other argument. A sudoers line lets the
user who runs Panescope call it with that one argument, without a password. Only clean pages are dropped, so no
data is lost, but disk reads are slower for a while afterwards for everyone on the machine, running jobs
included. That is why the helper refuses a run within 10 minutes of the last one ("too soon", with the time
left).

The action is off by default, and while it is off the panel never calls `sudo`. To turn it on:

```bash
panescope memory-helper        # prints the root commands; read them, then run them (or pipe them to sh)
```

They install the helper as `/usr/local/libexec/panescope-memory` (owned by root, mode `0755`), write
`/etc/sudoers.d/panescope-memory` and check it with `visudo -c` before it takes effect. Panescope never runs
them itself and never asks for a password. Then set the switch and restart:

```toml
[system]
memory_actions = true          # or PANESCOPE_MEMORY_ACTIONS=1
```

The panel asks `sudo -n -l` whether the helper is allowed, without running it: once after each start and when you press
"Check again" on the card, never on a timer. Until the helper is ready, the card shows the button disabled, with
the steps. `panescope doctor` reports the same, and also an installed helper that differs from the wheel's copy
or that someone other than root could change. Every press is written to the audit log with the identity and the
result.

To remove it: `panescope memory-helper --remove` prints the two `rm` commands; then set `memory_actions = false`
(or remove the line) and restart.

Clearing the cache is a one-off. If the machine keeps swapping while there is cache to spare, the setting to look
at is the kernel's `vm.swappiness` (a lower value makes the kernel prefer dropping cache to swapping out
programs), set with `sysctl` and kept in `/etc/sysctl.d/`. Panescope does not change it.

## Phone pushes from a hub (optional, experimental)

A hub ([several machines](../README.md#several-machines-under-one-console)) can push to your phone when a machine
needs a look; the [README](../README.md#all-machines-on-one-page) says when. Off by default.

1. Make a topic nobody can guess, in a file only you can read. If the file exists already, delete it first.

   ```bash
   (umask 077; python3 -c 'import secrets; print(secrets.token_hex(16))' > ~/.config/panescope/ntfy-topic)
   ```

2. Subscribe to that topic (the file's one line) in the ntfy app, on the same server.
3. Add to the hub's `panescope.toml`:

   ```toml
   [notify]
   ntfy_topic_file = "~/.config/panescope/ntfy-topic"
   # ntfy_server = "https://ntfy.sh"     # the default
   ```

4. `systemctl --user restart panescope`

The topic file must be a regular file (no symlink) of the user who runs Panescope, with mode `0600` or `0400`,
holding one topic of 1 to 64 letters, digits, `-` or `_`. It is read at every push; a file that cannot be used is
reported in the service's journal. `ntfy_server` is scheme, host and port only, without a path. Use `https://`:
over `http://` anyone on the way can read the topic. Redirects are not followed and the environment's proxy
settings are not used.

What was pushed and which machines are muted is kept in the hub's state folder. If that record cannot be read, the
hub starts without it: a push may come again and the mutes are gone. A machine that joins again starts unmuted.

The topic is a secret: whoever has it reads your pushes and can send some. Before you start an older release that
does not know `[notify]`, remove the section: that release does not start with it.

## Configuration

Everything machine-specific lives in `panescope.toml`; `init` writes a commented one. A bad or unknown key refuses
to start and names the key. The sections:

| Section | Keys |
|---|---|
| `[instance]` | `name`: the machine's name in the UI (default: the host name) |
| `[auth]` | `mode` (`standalone` or `proxy`), the Google keys above; `client_ca`, `crl` (proxy mode only, both or neither, default unset): the CA of the client certificates and its revocation list, so that Panescope checks them too ([relay](relay.md#let-panescope-check-the-certificate-too)) |
| `[server]` | `bind`, `port`, `origin`, `secret_file` (proxy mode) |
| `[tls]` | `cert`, `key`, `client_ca` (defaults: the instance CA's files) |
| `[tmux]` | `bin`, `socket` |
| `[projects]` | `roots`: a list of paths or `{name = "…", path = "…"}`; default `["~/Projects"]` |
| `[storage]` | `enabled`, `include`, `exclude` (mounts are detected), `weekly`, `hour`, `cap_bytes`; `slow`: drives that may stop answering (below) |
| `[netdata]` | `url` (default `http://127.0.0.1:19999`); `interfaces`: more network interfaces to chart (below) |
| `[recorder]` | `enabled`, `cap_bytes` (the process history) |
| `[system]` | `memory_actions`: the "Clear RAM cache" action, default `false` (above) |
| `[hub]` | `enabled`: this instance is a hub that other machines join, default `false`; experimental ([README](../README.md#several-machines-under-one-console)) |
| `[member]` | `hub`: pin the one hub (its `https://` address) a join may be for; `refuse`: groups this machine refuses over its link (`sessions`, `file-writes`, `system-actions`, `code`); both optional, read at start; experimental (same place) |
| `[notify]` | `ntfy_topic_file`, `ntfy_server`: a hub's phone pushes, off without `ntfy_topic_file` ([above](#phone-pushes-from-a-hub-optional-experimental)) |
| `[vscode]` | `enabled` |
| `[files]` | `text_max`, `upload_max` |
| `[paths]` | `state_dir` (default `~/.local/state/panescope`) |
| `[web]` | `spa`, `static_dir` |

The full list with defaults is `SCHEMA` in `backend/panescope/config.py`. Many keys can also be set by an
environment variable named there (`PANESCOPE_…`); the environment wins over the file. `[hub]` and `[member]` have
none.

**Network charts.** The System view charts every network interface that Netdata labels `real` (the machine's
own network cards, such as `eno1`, `enp3s0` or `wlan0`). Interfaces Netdata labels `virtual` (bridges, `veth`
pairs, `docker0`, VPN and tunnel links such as `wg0` or `tailscale0`) are charted only when `[netdata]
interfaces` names them, for example `interfaces = ["wg0", "docker0"]`. Netdata's own setting decides which
interfaces it collects at all (by default it leaves out `lo`).

**Slow drives.** A drive that may stop answering, such as a network share whose server goes away, can be marked
by its mount path: `slow = ["/mnt/share"]` in `[storage]` (environment: `PANESCOPE_STORAGE_SLOW`, comma-separated).
A marked drive is left out of the daily and weekly scans and out of the nightly detection of mounts, and so is
every other mount point of the same filesystem (a bind mount of it). Whether a path lies on a marked drive is
decided from the path's text and the mount table, without touching the drive. Nothing is marked by default:
`panescope doctor` names each network mount that is not marked and prints the line that marks it.

A marked drive is scanned on its own, beside the other drives and never in their way: in short parts (each one
a small process that reads a few folders, level by level) with pauses between them, one marked drive at a
time, once a day; a rescan from the Storage page starts a round at once. When the parts are done they are put
together into one tree like any other drive's. A part that stays silent for a minute is stopped, the folder it
was reading is shown as "gave up", and the drive counts as not answering until a 10-second check (`stat -f`)
answers again; then the round goes on. Three folders in a row that hang end the round, to be tried again the
next day. The Storage page shows since when the drive does not answer, its sizes from the last check with their
age, and how far the round is; asking the page never touches the drive. A process stuck on the drive is
not waited for, and no second one starts on that drive while it lives. When the panel runs as a systemd user
service, these processes run in a scope of their own (`systemd-run --user --scope`), so a stop or restart of the
service does not wait for a stuck one. Without a user manager they stay inside the service: a stop then waits
for a stuck process until systemd's stop timeout (90 seconds by default) and the stop is reported as failed.

The Files and Projects pages and a new session's folder work on a marked drive too, but every read or change
there runs in a few threads of its own (four per drive), with a limit of 10 seconds. When the drive does not
answer in time, the request answers `503` with `{"detail": "the drive does not answer", "why": "no-answer",
"drive": "/mnt/share"}` and the panel goes on; a link from elsewhere into the drive counts as the drive, and an
entry on it in an ordinary folder's listing is shown by name only (`no_answer`). A change that passed the limit
may still be finished by the drive later: it is written to the audit log with `"outcome": "unknown"`. Git
status is not read for projects on a marked drive.

**Netdata and a marked drive.** Netdata's disk-space collector asks every mount in turn, so a drive that hangs
stops the disk-space numbers of all disks. Tell Netdata to leave a marked drive alone: in `netdata.conf`, section
`[plugin:proc:diskspace]`, add the drive to `exclude space metrics on paths` (for `/mnt/share`: `/mnt/share
/mnt/share/*`). Setting this option replaces Netdata's default list, so write the default list too (`netdata.conf`
from `http://127.0.0.1:19999/netdata.conf` shows it), then restart Netdata. The System view then shows the marked
drive's sizes from the panel's own last check, with their time. Any disk row or chart whose numbers stopped
arriving (no value for 5 collection intervals, and at least 30 seconds) is marked as stopped, with the time of
its last value, instead of being shown as current.

A drive that is not marked and stops answering holds the other drives' scans for minutes, not hours: a
network mount is probed for 10 seconds before each scan and skipped when it does not answer, a scan that
reports no progress for 10 minutes is given up as stalled, and no new scan of a drive starts while an
earlier scanner of it is still alive. A scan does not touch another drive that was mounted inside the one it scans when the scan started.

State (the process history, storage scans, project settings, decisions, and a hub's or member's link keys in
`hub/` and `member/`, a hub's sent pushes and mutes included) lives under `[paths] state_dir`.

## Upgrade and remove

```bash
git pull && bin/build-wheel && pipx install --force ./dist/panescope-*.whl
systemctl --user restart panescope
```

To remove: `panescope service uninstall && pipx uninstall panescope`. Your config, CA and state stay in
`~/.config/panescope/` (or the folder of `PANESCOPE_CONFIG`) and `~/.local/state/panescope/` until you delete them.
