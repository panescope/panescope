# Panescope

A self-hosted web cockpit for one Linux workstation: every tmux pane live on one screen, with the status of the AI
coding agents running in them (Claude Code, Codex, `agy`), interactive terminals, system metrics with per-process
history, a storage tree and a projects view. You install it on your own machine and open it in your browser.
Nothing is hosted by anyone else.

> Status: early. It runs daily on the machine it was built for; expect rough edges elsewhere. Linux with systemd
> only for now. Read [Known issues](#known-issues) before you rely on it.

## What you get

- **Sessions.** Every pane of your tmux server as a live, scaled terminal preview. Agent panes show whether the
  agent is working, waiting for you or idle. Open any pane as a full interactive terminal, or start a new session
  in a folder.
- **System.** CPU, memory, disks, network and GPUs (from Netdata and NVIDIA's NVML), alarms, and a history of the
  heavy processes, so you can see what ran yesterday and what it used.
- **Storage.** A size tree of each disk, scanned on a schedule, with growth over time and the space Docker uses.
- **Projects.** Each folder under your projects roots with its git state, its tmux panes, its processes and its
  containers; a file browser, viewer and editor confined to those roots; "Open in VS Code" in the browser.
- **Decisions.** A page where scripts and agents post a question with options, and you answer from any device
  ([below](#the-decision-page)).
- **Phone.** The same views work in a phone browser.
- **Several machines (experimental).** One Panescope can be the hub for others and show each machine's pages
  under one console ([below](#several-machines-under-one-console)).

A view whose optional dependency is missing stays visible and says what is missing and how to install it.

## Install on Linux

This walk-through takes a fresh Debian 13 or Ubuntu 24.04 (or newer) machine to a working panel. You need a user
account with `sudo` for the system packages and for linger; Panescope itself, tmux and VS Code
install into your home folder without root, and Panescope runs as your user, never as root.

### 1. System packages

```bash
sudo apt update
sudo apt install pipx dbus-user-session curl bzip2 git
```

- `pipx` installs Panescope into its own environment. It needs Python 3.11 or newer (Debian 13 has 3.13, Ubuntu
  24.04 has 3.12).
- `dbus-user-session` lets `systemctl --user` work in an SSH login; Panescope runs as a systemd user service.
  **Log out and log in again** after installing it.
- `curl` and `bzip2` are for the tmux step below; `git` gives each project its branch and changes.

Then make sure `~/.local/bin` is on your `PATH` (pipx and the tmux step put commands there):

```bash
pipx ensurepath        # then log out and in again, or: source ~/.profile
```

### 2. tmux 3.8 or newer, without root

Panescope watches your tmux server through tmux's control mode, and older versions of tmux can crash in that mode.
It therefore needs **tmux 3.8 or newer**; with an older one the Sessions view stays off and says so, and the other
views work. Distribution packages are often older, so take tmux from [conda-forge](https://conda-forge.org/) with
`micromamba`, a single program that needs no root and touches nothing outside your home folder:

```bash
mkdir -p ~/.local/bin
curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj -C ~/.local bin/micromamba
~/.local/bin/micromamba create -y -r ~/.local/share/mamba -p ~/.local/opt/tmux -c conda-forge 'tmux>=3.8'
ln -sf ~/.local/opt/tmux/bin/tmux ~/.local/bin/tmux
tmux -V                  # tmux 3.8 or newer
```

Check that `tmux -V` in a new login shows 3.8 or newer. `pipx ensurepath` adds `~/.local/bin` at the end of your
`PATH`, so a distribution `tmux` in `/usr/bin` can still come first (`command -v tmux` says which one runs). If it
does, put `export PATH="$HOME/.local/bin:$PATH"` at the end of `~/.bashrc` (or your shell's startup file), then
log out and in again.

On an ARM machine (`uname -m` says `aarch64`) use `linux-aarch64` in place of `linux-64`. If you already use conda
or Homebrew, `conda install -c conda-forge tmux` or `brew install tmux` works as well; or build a release from
<https://github.com/tmux/tmux/releases>.

Do this **before** `panescope init` (below): `init` looks for tmux 3.8 or newer on your `PATH` and in
`~/.local/bin` and writes the one it finds into the config. Use the same tmux yourself (with `~/.local/bin` first on
your `PATH`, plain `tmux` is the new one): the panel shows the tmux server of your user on the default socket, and
it never attaches to a server started by an older tmux; it lists that server as not watched, with the reason. If
you installed the distribution's `tmux` package, end its sessions (or remove the package) so that the new tmux
starts the server.

A tmux elsewhere goes into the config later (then `systemctl --user restart panescope`):

```toml
[tmux]
bin = "/path/to/tmux"
```

### 3. Panescope

From PyPI:

```bash
pipx install panescope
```

or from a wheel file you downloaded or built ([Build from source](#build-from-source)), in the folder that holds it:

```bash
pipx install ./panescope-*-py3-none-any.whl
```

`panescope version` prints the version; `panescope --help` lists the commands.

### 4. Configure: `panescope init`

Panescope shows the folders under your projects roots, `~/Projects` by default (`init` takes your home folder when
`~/Projects` does not exist; change `[projects] roots` in the config any time). Then pick the address your browser
will open:

- **The browser runs on this machine, or you reach the machine over SSH:**

  ```bash
  panescope init
  ```

  The panel listens on `127.0.0.1:8765` and you open `https://localhost:8765`. From another computer, forward the
  port over SSH first: `ssh -L 8765:127.0.0.1:8765 you@workstation`, then open `https://localhost:8765` there.

- **Other devices open it directly, on your LAN or a VPN such as Tailscale:** give that address.

  ```bash
  panescope init --address 192.0.2.10          # an IP address of this machine
  panescope init --address workstation.lan     # or a name that resolves to one
  ```

  `init` then writes the address to listen on, the origin `https://<address>:8765` and a server certificate that
  names it. A port goes after the address (`workstation.lan:8443`) or in a URL (`https://192.0.2.10:8443`). The
  address must belong to this machine: an address behind NAT, a name that does not resolve or resolves to more
  than one address, or one that resolves to a loopback address such as `127.0.1.1` (Debian's entry for the
  machine's own name) makes `init` stop without writing anything and say so; then set the address by hand
  ([`docs/install.md`](docs/install.md#another-address)). If a firewall runs, open the port (for `ufw`: `sudo ufw
  allow 8765/tcp`).

`init` writes, and never overwrites without `--force` (which keeps a `.bak`):

- `~/.config/panescope/panescope.toml`, the commented config, in standalone mode (Panescope does TLS and checks
  client certificates itself);
- `~/.config/panescope/secret` (mode `0600`), used in proxy mode only;
- a certificate authority (CA) of its own and a server certificate, in `~/.config/panescope/ca/`.

Set `PANESCOPE_CONFIG` to keep the config elsewhere; set it the same way for every command (the service unit
carries it). The secret and the CA folder then sit beside that file: with
`PANESCOPE_CONFIG=/srv/panescope/panescope.toml`, the CA is in `/srv/panescope/ca/`
([`docs/install.md`](docs/install.md#the-ca-folder)).

### 5. Run it as a service

```bash
panescope service install
sudo loginctl enable-linger $USER
panescope doctor
```

`service install` checks the config like `serve` does, then writes, enables and starts the user unit
`panescope.service`. Linger keeps your user's services running when you are logged out and starts them at boot;
without it the panel stops when you log out (`service install` reminds you). Your tmux sessions do not survive a
reboot (that is how tmux works); the panel and its service do, and show the sessions you start again. `doctor` checks the config, the TLS
files, the certificates' expiry, the address, the service, linger and the optional dependencies, and prints the
command that fixes each problem; run it whenever something looks wrong.

`panescope service status` and `panescope service uninstall` do what they say. Logs: `journalctl --user -u
panescope -f`.

### 6. A certificate for your browser

The panel admits a browser only with a client certificate from its own CA. Each device gets its own, so you can
revoke one without touching the others.

```bash
panescope cert new laptop                  # name: lowercase letters, digits and dashes
panescope cert ca-cert > panescope-ca.crt  # the CA's public certificate
```

`cert new` prints where it wrote `laptop.p12` (the device's key and certificate) and its password, **once**: the
password is not stored, so note it now. Copy both files to the device over a channel you trust (for example `scp`).
The browser trusts the CA once, then imports the `.p12`:

- **Firefox (any system):** Settings → Privacy & Security → Certificates → View Certificates (newer versions say "Manage
  certificates"; searching the settings for "certificates" finds it): `panescope-ca.crt`
  under Authorities ("Trust this CA to identify websites"), `laptop.p12` under Your Certificates.
- **Chrome or Chromium on Linux:** Settings → Privacy and security → Security → Manage certificates. The `.crt`:
  Local certificates → Installed by you → Trusted Certificates → Import. The `.p12`: Your certificates → View
  imported certificates from Linux → Import. Older versions have two tabs instead: Authorities (trust it for
  websites) and Your certificates.
- **Windows (Chrome, Edge):** double-click `panescope-ca.crt` → Install Certificate → Current User → "Place all
  certificates in the following store" → Browse… → Trusted Root Certification Authorities → Finish, and answer
  Yes to the security warning. Then double-click the `.p12` →
  Current User → the password → "Automatically select the certificate store".
- **Android:** Settings → Security → Encryption & credentials → Install a certificate (the path differs by
  maker; searching Settings for "Install a certificate" finds it): the `.crt` as a "CA
  certificate", the `.p12` as a "VPN & app user certificate".
- **macOS, iPhone and iPad:** not tested yet. The files are the standard kind (a PEM CA certificate, a
  PKCS#12 file): on macOS, Keychain Access imports both and the CA is set to "Always Trust"; on iOS, after
  installing the CA's profile it must also be switched on under Settings → General → About → Certificate
  Trust Settings.

The browser then offers the certificate by its name (`laptop`) when the panel asks; restart the browser if it
does not. `panescope cert list` shows every certificate issued; they last 730 days by
default (`--days`, at most 1100).

### 7. Open it

Open the address you gave `init` (`https://localhost:8765` unless you gave `init --address`) and pick the certificate
when the browser asks. A browser without a usable certificate gets a page that says so and how to install one.

The Sessions view shows your tmux panes. If no tmux server runs yet, start one with **New session** in the
Sessions view, or with `tmux new -s work` in a terminal.

Lost a device? `panescope cert revoke laptop` refuses its next request without a restart, and within about two
seconds its open terminals close and a download or VS Code page still being sent to it is cut off. Remove the
certificate from the device too ([troubleshooting](docs/troubleshooting.md)).

## Optional: system charts with Netdata

The System view's charts (CPU, memory, disks, network, GPUs), its alarms and the disk sparklines come from
[Netdata](https://learn.netdata.cloud/docs/netdata-agent/installation), which Panescope reads at
`http://127.0.0.1:19999`. Install it with its own installer (this needs `sudo`):

```bash
curl -fsSL -o /tmp/netdata-kickstart.sh https://get.netdata.cloud/kickstart.sh && \
  sh /tmp/netdata-kickstart.sh --stable-channel --disable-telemetry
```

The panel picks Netdata up by itself once it answers; until then the System view says that it is missing. Netdata
at another address: `[netdata] url` in `panescope.toml`, then `systemctl --user restart panescope`. Panescope only
reads from Netdata; who else can reach Netdata's own web page is Netdata's setting (`bind to` in the `[web]`
section of `netdata.conf`).

## Optional: VS Code in the browser

"Open in VS Code" on a project opens Microsoft's VS Code in a browser tab, behind the same certificate as the
panel, served by Microsoft's `code serve-web` on a socket only your user can open. Panescope does not ship it; one
command fetches it:

```bash
panescope code install
```

It shows the link to Microsoft's licence and goes on only when you answer `y` or `yes`. Then it downloads
Microsoft's VS Code command-line program for this machine (x64 or arm64) from Microsoft's update service, checks
its SHA-256 checksum, unpacks it into `~/.local/opt/panescope-code`, and writes the user unit
`panescope-code.service`. It needs Python 3.11.4 or newer (the one pipx installed Panescope with). No restart of
the panel is needed: the panel starts the editor when you first open it (that first start downloads the matching
VS Code server from Microsoft) and stops it after two hours without use. The button is shown in a desktop-width
window, not on a phone.

To get a newer VS Code, run the command again; an editor already running keeps its old version until
`systemctl --user restart panescope-code.service`. It replaces only what it wrote itself: a
`panescope-code.service` it did not write is replaced only with `--force`, which keeps the old one as `.bak`.
There is no command to remove it yet; [`docs/install.md`](docs/install.md#vs-code-in-the-browser-optional) lists
the steps.

## Other optional dependencies

| Dependency | What it enables | On Debian or Ubuntu |
|---|---|---|
| tmux ≥ 3.8 (**required** for Sessions) | every tmux pane live, agent status, interactive terminals | [above](#2-tmux-38-or-newer-without-root) |
| Netdata | the System charts, alarms, disk sparklines | above |
| NVIDIA driver (NVML) | GPU memory per process and per pane, the GPU charts | your driver; check with `nvidia-smi` |
| Docker | containers per project, Docker's disk usage in Storage | [Docker Engine](https://docs.docker.com/engine/install/), and your user in the `docker` group |
| git | branch, uncommitted changes and recent commits of each project | `sudo apt install git` |
| bubblewrap | the sandbox every file converter runs in; converters never run without it | `sudo apt install bubblewrap` |
| Poppler | PDFs in the file viewer | `sudo apt install poppler-utils` |
| LibreOffice | old Word (`.doc`) and Excel (`.xls`) files in the file viewer | `sudo apt install libreoffice-writer libreoffice-calc` |
| FFmpeg | videos the browser cannot play (`.mkv`, `.avi`) in the file viewer | `sudo apt install ffmpeg` |
| VS Code | "Open in VS Code" | `panescope code install` (above) |

`panescope doctor` prints the same list for your machine, with the command that fixes each missing item. Google
login, other addresses, the "Clear RAM cache" action (needs a small root helper, off by default) and every config
key: [`docs/install.md`](docs/install.md).

## Keep `ca.key` safe

`~/.config/panescope/ca/ca.key` (or `ca/ca.key` beside `PANESCOPE_CONFIG`) is the key of the CA that `init` made.
Whoever has it can issue a device certificate the panel accepts, and so get a terminal as your user; and since the
same CA signs the server certificate, every device that trusts the CA would accept a certificate for any website
signed with that key. So keep it on this machine only, readable by you alone (mode `0600`, as `init` writes it),
and out of backups that leave your hands. If it may have leaked, make a new CA: move the old `ca` folder away, run
`panescope init --force` (with the same `--address` if you gave one; it also writes a new config and secret and
keeps the old ones as `.bak`), restart the service, issue new device certificates, and remove the old CA and
certificates from every device.

## Upgrade and remove

```bash
pipx upgrade panescope        # from PyPI; or: pipx install --force ./panescope-<version>-py3-none-any.whl
systemctl --user restart panescope
```

To remove: `panescope service uninstall && pipx uninstall panescope`. Your config, CA and state stay in
`~/.config/panescope/` (or the folder of `PANESCOPE_CONFIG`) and `~/.local/state/panescope/` until you delete them.
VS Code, if installed, is removed by hand
([`docs/install.md`](docs/install.md#vs-code-in-the-browser-optional)).

## Ways to run it

| Mode | Who does TLS and login | When |
|---|---|---|
| **standalone** (default) | Panescope itself: TLS and client certificates, Google login optional | one machine; reach it on localhost, your LAN, a VPN such as Tailscale, or an SSH tunnel |
| **proxy** | a reverse proxy in front (nginx, for example) | you already run a proxy, or the machine is not reachable from outside and a server relays to it |

The relay setup (nginx on a small server and a reverse SSH tunnel from your workstation) is described in
[`docs/relay.md`](docs/relay.md).

## The decision page

Any script on the machine can ask you something and wait for your answer:

```bash
panescope decide post question.json     # prints the decision's id
panescope decide list --open            # what is still open
panescope decide show <id>              # the answer, once you gave it
panescope decide withdraw <id>          # take back an unanswered one
```

A question is a small JSON file (2 to 8 options; the recommendation is one of the option keys):

```json
{
  "asked_by": {"phase": "cleanup", "step": "3"},
  "question": "Keep the old export format for one more release?",
  "context": "Two scripts still read it.",
  "options": [
    {"key": "keep", "label": "Keep it", "pluses": ["nothing breaks"], "minuses": ["more code to test"]},
    {"key": "drop", "label": "Drop it", "pluses": ["simpler"], "minuses": ["both scripts need a change"]}
  ],
  "recommendation": "keep",
  "why": "The scripts are not ours to change this week.",
  "why_otherwise": "Drop it if nobody runs those scripts any more."
}
```

You see the question, its context and the options with their pluses and minuses on the Decisions page, pick one
and may add a comment. The answer is recorded with your identity in an audit file; `show` reports it only when
that record matches. Use it from coding agents that need a ruling before they go on.

Each decision is filed under the folder it was posted from, and `list` shows those of the current folder and the
folders around it; folders, and a skill file that teaches your agent to use the page:
[`docs/decision-page.md`](docs/decision-page.md).

## Several machines under one console

> **Experimental.** This is in the source on GitHub but in no PyPI release yet; to try it, build and install
> the same version on every machine ([Build from source](#build-from-source)). Names and behaviour may still
> change. The hub and its members must run the same minor version (`0.1.x` with `0.1.y`).

Every machine runs the normal Panescope. One of them is the **hub**: it shows its own pages as before, and a
picker in the header opens the others, the **members**. A member connects out to the hub with one outbound
connection and opens no new port. Each machine keeps its own data: its terminals, files and history stay on it,
and a page of a member is that member's own data, passed through the hub. What the hub itself stores is its link
key, the list of machines (name, public key, when it was last seen, version), the open invites (a hash of each
code) and, with phone pushes on, what it pushed and which machines are muted. Both roles are off by default.

### Set up a hub

Install Panescope on the hub as above. The invite carries the hub's address, `[server] origin`, so give `init` an
address the members can reach (in proxy mode `origin` is your proxy's public address, `https://…`). Then turn the
role on and restart:

```bash
panescope init --address hub.example.org
panescope service install
```

```toml
# ~/.config/panescope/panescope.toml
[hub]
enabled = true
```

```bash
systemctl --user restart panescope
```

### Invite and join

On the hub, make an invite for a machine and name it (lower case letters, digits and dashes, at most 40; the
names of the panel's own routes and pages, and the hub's own name, are refused):

```bash
panescope hub invite lab
```

It prints one line to run on that machine. The invite is one opaque string, valid 15 minutes and usable once; a
new invite for the same name replaces the open one. Treat it like a password until it is used or has expired:
whoever uses it first becomes that machine.

On the machine, with Panescope installed and running as usual, run that line and nothing else:

```bash
panescope join psi1.…
```

There is nothing to put in `panescope.toml` and no restart: the running panel links to the hub within a second or
two, and a panel started later links when it starts. A machine that is a member already must `panescope leave`
first. `panescope hub list` shows the machines and the open invites, and `panescope doctor` on a member says
which hub it joined, how it checks the hub's TLS certificate and what the link last did.

### What you see

On a hub with at least one machine, a picker in the header lists "this hub" first, then each machine as
"online", "offline, last seen …" or "update needed (runs …)". Only an online machine of the hub's minor version opens.
Picking one loads the page afresh at `/m/<name>/…` (for example `/m/lab/files`): Sessions, System, Storage,
Files and Projects then show that machine, and what a page keeps in your browser is kept per machine. The
machine is in the address bar, so a link or a second tab can point at another machine. A page of an offline or
update-needed machine shows a banner with "Retry now" and "Back to the hub", checks again by itself and carries
on when the machine is back. A member of another minor version stays linked, but the hub passes nothing to it
until both match.

### All machines on one page

A hub has pages of its own for all its machines:

- **Machines**, the first tab: one card per machine, the hub first, with processor, memory, GPUs, the fullest disks,
  active alarms, the number of sessions on its default tmux server and the groups it refuses. Only the alarms need
  Netdata; without it the card says "no alarms source". An offline machine shows when it was last seen and no
  numbers. A member of the same minor version whose build is too old for the card says "Update for details".
- **Decisions**, on a hub with at least one member: "Open everywhere" lists the open decisions, risks and flags of
  all machines, each with the machine that stores it. An answer or objection goes to that machine only and is
  recorded there as given through the hub. A machine that refuses `system-actions` can be read and not answered.
  Machines whose entries are missing are named.

**Phone pushes** (off by default). A hub can send a push through [ntfy](https://ntfy.sh) when a machine has been
in trouble for 5 minutes: it is offline or gives the hub no usable answer, or it reports a critical alarm that is
not muted there (the hub's own alarms count too). The text is always "A machine needs a look", with a link to the
hub's Machines page; it names no machine.

- Not watched: a linked member of another minor version, or one whose build is too old for the card.
- A critical alarm needs the machine's Netdata. An alarm that was critical when Netdata stopped answering keeps
  counting until Netdata reports none, the machine joins again or the hub restarts. A machine whose Netdata has
  not answered since the hub started gets no alarm push.
- A few quick restarts are no trouble (under a minute of trouble in all). A trouble is over after 3 minutes
  without it: a machine that the hub sees in trouble for under 5 minutes and well for over 3, again and again,
  causes no push. (After a network cut a machine may take up to 5 minutes more to link again.)
- One push per trouble, another only after 10 minutes without it.
- None in the first five and a half minutes after the hub starts. After a push that went through, the next one
  waits 5 minutes, and what falls due meanwhile shares it.
- A send that the ntfy server refuses, or that does not reach it, is tried again after a pause that grows from 1 to
  5 minutes, as long as the trouble lasts and the machine is not muted. When the server's answer is lost or late,
  or is 500 or 504, the push may have arrived. Under the same conditions it is sent again at least 1 minute later,
  and if that happens again, at least 10 minutes, 1 hour and 8 hours after the one before. The fifth one counts as
  made, so you may get up to five pushes for one trouble. A push for another trouble waits at most 5
  minutes meanwhile, and one that gets through counts for both. A restart of the hub keeps the count, except for a
  send still waiting for its answer.
- A card's "Mute phone pushes" silences one machine for 1 hour, 8 hours, 1 day or until unmuted. The card still
  shows the trouble.
- Nobody watches the hub: if it is down, no push comes.

The topic is a secret, and whoever runs the ntfy server sees when a push happened and the hub's address.
[Set up pushes](docs/install.md#phone-pushes-from-a-hub-optional-experimental).

### Remove and leave

- **On the hub: `panescope hub remove lab`.** It deletes the machine's key (and any open invite for that name).
  A running hub notices within about a second (the command and the server are two processes, and the server looks
  at the list once a second), and then closes the link and every stream on it: open terminals end and downloads
  stop. The old key is refused from then on. A member that is linked at that moment deletes its own keys; one
  that was off keeps them, is refused when it dials (it retries with a growing pause, up to 5 minutes apart) and needs `panescope leave`;
  `panescope doctor` says the hub may have removed it.
- **On the member: `panescope leave`.** It deletes the member's keys; a running panel closes its link within
  a second or two. The hub keeps listing the machine, offline, until you remove it there.

### The member's options

Both keys are optional and are read when the service starts:

```toml
[member]
refuse = ["sessions", "file-writes"]
hub = "https://hub.example.org:8765"
```

`refuse` switches groups of routes off on this machine, whatever the hub sends; nothing the hub sends over
the link changes it. (A hub allowed `file-writes` can still edit this file when a projects root holds it: see
[What the hub can do to a member](#what-the-hub-can-do-to-a-member).) An unknown value stops the panel from starting. The groups:

| Value | What it switches off |
|---|---|
| `sessions` | every tmux session, pane and window route, reads included (the session list, a pane's screen, the live events) and the terminals |
| `file-writes` | saving a text file, new folder, rename, delete and upload. Reading, listing, downloading and viewing files stay on |
| `system-actions` | muting and unmuting alarms, "Clear RAM cache", starting and cancelling storage scans, the project override, and posting, withdrawing, answering or objecting to decisions on this machine |
| `code` | the VS Code status and stop routes (the editor itself is never passed through) |

Everything else that only reads (the System and Storage views, the process list, projects, files, decisions)
is always served to the hub and cannot be refused; with all four groups refused a member is read-only, not
private.

`hub` pins the one hub this machine may link to, written as the hub's `[server] origin` exactly, port
included, as `panescope join` prints it ("Joined the hub …"). With it set, `panescope join` refuses an invite for any other hub before it sends anything, and a machine that joined
another hub does not link.

### A hub behind a reverse proxy

The project runs one hub behind nginx. Client certificates, a login through oauth2-proxy and member links are
tested there. The lines below are the two open routes written for the certificate-only site of
`docs/relay.md`; in that exact form they are untested.

In proxy mode the proxy must let exactly two requests through without your login, with the secret
(`X-Panescope-Secret`) and with the identity headers overwritten as empty: `POST /hub/join` and the websocket
`/hub/link`. Panescope checks the invite code and the member's key itself. Everything else, `/m/<name>/…`
included, keeps the login. Starting from the nginx site in [`docs/relay.md`](docs/relay.md), make the client
certificate optional, put the check back into the locations that need it, and add the two routes:

```nginx
    ssl_verify_client      optional;      # was "on": a member has no browser certificate

    location = /hub/join {
        proxy_pass http://127.0.0.1:9180;
        include /etc/nginx/snippets/panescope-secret.conf;
        proxy_set_header X-Auth-Cert-Subject "";     # overwrite: no identity on this route
        proxy_set_header X-Auth-Cert         "";
        proxy_set_header X-Auth-Email        "";
        proxy_set_header Host                $host;
        proxy_set_header X-Forwarded-For     $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto   $scheme;
    }

    location = /hub/link {
        proxy_pass http://127.0.0.1:9180;
        include /etc/nginx/snippets/panescope-secret.conf;
        proxy_set_header X-Auth-Cert-Subject "";
        proxy_set_header X-Auth-Cert         "";
        proxy_set_header X-Auth-Email        "";
        proxy_set_header Host                $host;
        proxy_set_header X-Forwarded-For     $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto   $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection $panescope_connection;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_buffering off;
    }

    location / {                                     # and the same line first in `location ^~ /code/`
        if ($ssl_client_verify != SUCCESS) { return 403; }
        # ... the rest of this location as in docs/relay.md
    }
```

With oauth2-proxy instead of certificates, the two new locations carry `auth_request off;` and the others keep
their `auth_request`. The member checks the proxy's certificate against its system's trust, so use one it
trusts, such as Let's Encrypt.

In proxy mode, revoking a certificate closes the terminals it has open on a member, within about two seconds, when
the hub has `[auth] client_ca` and `crl` set and the proxy hands over the certificate
([`docs/relay.md`](docs/relay.md#let-panescope-check-the-certificate-too)). Otherwise (after a logout at the proxy,
or after a revoke without those keys) a terminal open on a member ends only when the proxy drops the browser's
connection (for a revoked certificate, restart nginx). In standalone mode (client certificate or Google login) it
ends within about two seconds, as for the hub's own.

### What is not passed through

VS Code, the working-HTML Run tab and "Open original" for PDFs are not passed through a hub: where they would be,
the page says "open this machine's own panel". A PDF's page view works. The pages themselves are the hub's own.

### What the hub can do to a member

Whoever has full access to the hub can open terminals and files on every member that is online, as that member's
user, unless the member refuses those groups. That is every device certificate that is not limited to decisions,
every Google account on the hub's allow-list, and in proxy mode whoever your proxy lets in. A terminal is a shell
with all of that user's rights. File writes can amount to the same: when a projects root holds the home folder,
a hub allowed `file-writes` can write the member's `panescope.toml` (so `refuse` can be undone at the next start),
its keys and shell or systemd start files, so refusing `sessions` alone does not keep a hub out of a shell. Every change and every terminal opened or closed through the hub is in the member's
audit log, in the service's journal, as `hub:<hub host[:port]>/<identity>`, for example
`hub:hub.example.org:8765/cert:laptop`. Reading a file's text, listing a folder or downloading a file is not logged.
[`SECURITY.md`](SECURITY.md#several-machines-under-one-console) has the model and its limits.

## Security in short

Panescope is a remote shell with the rights of the user who runs it: anyone who gets past its login owns that
account. So:

- There is no "auth off" switch. A fresh install accepts a browser only with a client certificate from its own CA
  (or a Google account you allow, if you turn that on).
- In proxy mode it listens on `127.0.0.1` only and refuses every request without a shared secret header from your
  proxy.
- In standalone mode a revoked certificate is refused at once, and within about two seconds its open terminals
  close and a response still being sent to it (a download, a VS Code page) is cut off. Behind your own proxy it
  does the same when you set `[auth] client_ca` and `crl` (off by default, [`docs/relay.md`](docs/relay.md));
  without them, revoking is the proxy's job.
- Every change it makes on your behalf is written to an audit log with who did it; typed terminal input is not.
- **No telemetry.** Panescope sends nothing to its authors or anyone else. It connects only to what you set up:
  your Netdata, Google when you turn on Google login, the hub you joined (when you join one), the ntfy server (on a
  hub with phone pushes on), and Microsoft's update service when you run `panescope code install`. The VS Code server is Microsoft's own program and makes its own connections.

Details, the threat model and how to report a vulnerability: [`SECURITY.md`](SECURITY.md). Problems with
certificates and browsers: [`docs/troubleshooting.md`](docs/troubleshooting.md).

## Known issues

Apart from the two under "Files someone else made", none of these lets anyone in; each is on the list to fix.

**What was tested.** The install path above was tested on a fresh Debian 13 with tmux 3.8, bash as the login
shell, and standalone mode. Newer tmux versions, the shells fish, csh and zsh, and Ubuntu were not run. The
handling of drives that stop answering (below) was tested against a drive made to hang on purpose, not against a
real network share whose server went away.

**Setup:**

- VS Code has no remove command yet; remove it by hand
  ([`docs/install.md`](docs/install.md#vs-code-in-the-browser-optional)).
- `init --address` accepts the broadcast address of your network (such as `192.168.1.255`) although no browser
  can reach the panel there.

**Drives marked as slow** (`[storage] slow`, for a network share that may stop answering;
[`docs/install.md`](docs/install.md#configuration)):

- Some unusual repository layouts can still let git reach a marked drive while it hangs: a link inside `.git`
  (under `refs`, a loose object, or a nested repository's `.git` file) that leads onto the drive, an alternate's own
  alternates, an included config file outside the repository, a config whose line naming the drive comes after its
  first 64 KiB, or more than 20 000 entries before such a link. Up to four git processes then wait on the drive,
  and the Projects page says "git does not answer" for every project until the drive answers again. Other pages
  are not affected.
- A project whose git config holds the marked drive's path inside a longer text (for example
  `ssh://host/mnt/share-mirror/x.git` with `/mnt/share` marked) shows no git state.
- With two drives marked, while one hangs, listing a folder on the other that holds a link onto the hung one takes
  about 10 seconds and the error names the drive you listed.
- Panescope does not tell Netdata to leave a marked drive alone. Do it by hand
  ([`docs/install.md`](docs/install.md#configuration), "Netdata and a marked drive"); otherwise a hung drive stops
  the disk-space numbers of every disk in the System view.
- On the System page, a healthy marked drive whose scan round runs longer than about 20 minutes shows "no data
  since …" until the round ends.
- If the panel stops right after a marked drive's scan round, that drive's next round starts at once after the
  restart instead of a day later.

**Elsewhere:**

- A disk row whose numbers stopped arriving keeps its last percentage, in grey, beside "no data since …".
- A new session in a folder whose name ends in `;` fails with an error; one ending in `\;` opens in the home
  folder. No command runs.
- A network interface whose name holds `+`, `@` or a non-ASCII letter is never charted.
- Rarely, a file conversion in the file viewer (a PDF page, an old Office file, a video) that reaches its memory
  limit just as its program exits is shown as if it had succeeded, with incomplete output. The memory limit itself
  holds.
- With the nginx example of [`docs/relay.md`](docs/relay.md), the `Referrer-Policy: same-origin` header replaces the
  stricter `no-referrer` that the PDF viewer's "Open original" link asks for. Only the panel itself sees that
  address, so nothing leaves.
- The CA key is a plain file on this machine. There is no offline or hardware-held CA key and no short-lived
  intermediate CA yet: [keep `ca.key` safe](#keep-cakey-safe).
- The System view can clear the RAM cache but cannot move swapped-out memory back into RAM.

**Files someone else made** (both need a hostile file that you open in the file viewer):

- An HTML file you Run gets a tab of its own, with no access to the panel, and its network is blocked until you
  accept the warning, except WebRTC. A hostile HTML file can use WebRTC to send its own content out with no
  warning; after you accept, it can send out whatever it can read. The bar of each Run says so.
- "Open original" shows a PDF in your browser's own PDF viewer, in a tab of the panel's site. The viewer holds
  back the PDF's scripts, forms and links, but a hostile PDF that exploits a flaw in the browser's PDF engine could
  act as the panel. The page view does not hand the file to the browser's PDF engine.

More limits of the design (every process of every user is visible, Google sessions end at a restart, Chrome lists
all your client certificates): [`SECURITY.md`](SECURITY.md#known-limits).

## Build from source

You need Node.js 24 and npm besides Python 3.11 or newer and `pipx`:

```bash
git clone https://github.com/panescope/panescope && cd panescope
bin/build-wheel                                  # about a minute; writes dist/panescope-<version>-py3-none-any.whl
pipx install ./dist/panescope-*.whl
```

`bin/build-wheel` builds the web app (`npm ci`, `npm run build`) and packs it into the wheel; set `PYTHON` to pick
the interpreter it builds with. Then go on with [`panescope init`](#4-configure-panescope-init). Upgrading a source install:
`git pull && bin/build-wheel && pipx install --force ./dist/panescope-*.whl`, then `systemctl --user restart
panescope`.

## Platforms

Linux with systemd. macOS and Windows (through WSL2) are planned, not supported yet.

## Contributing

Bug reports and pull requests are welcome. Contributions need a one-time signed contributor licence agreement;
see [`CONTRIBUTING.md`](CONTRIBUTING.md).

## License

Panescope is licensed under the [GNU Affero General Public License v3.0 only](LICENSE) (AGPL-3.0-only). If you
change it and let people use your changed version over a network, you must offer them its source under the same
licence.

If the AGPL does not fit your use, for example to offer Panescope as a hosted service without publishing your
changes, a separate commercial licence is available from the author: Abbas Aliyev, alievabbas1@gmail.com. A commercial licence
comes in addition to the AGPL, never instead of it: the author has promised that Panescope, with every contribution,
always stays available as open source ([`CLA.md`](CLA.md), section 6).

## Trademark

"Panescope" is the project's name. The licence covers the code, not the name: a fork or a changed version must use
a different name and must not suggest it is the official project or is endorsed by it. Saying truthfully that your
work is based on Panescope is fine.
