# Panescope

A self-hosted web cockpit for one Linux workstation: every tmux pane live on one screen, with the status of the AI
coding agents running in them (Claude Code, Codex, `agy`), interactive terminals, system metrics with per-process
history, a storage tree and a projects view. You install it on your own machine and open it in your browser.
Nothing is hosted by anyone else.

> Status: early. It works on the machine it was built for; expect rough edges elsewhere. Linux only for now.

## What you get

- **Sessions.** Every pane of your tmux server as a live, scaled terminal preview. Agent panes show whether the
  agent is working, waiting for you or idle. Open any pane as a full interactive terminal, or start a new session
  in a folder.
- **System.** CPU, memory, disks, network and GPUs (from Netdata and NVIDIA's NVML), alarms, and a history of the
  heavy processes, so you can see what ran yesterday and what it used.
- **Storage.** A size tree of each disk, scanned on a schedule, with growth over time and the space Docker uses.
- **Projects.** Each folder under your projects roots with its git state, its tmux panes, its processes and its
  containers; a file browser and editor confined to those roots.
- **Decisions.** A page where scripts and agents post a question with options, and you answer from any device
  (`panescope decide`, below).
- **Phone.** The same views work in a phone browser.

A view whose optional dependency is missing stays visible and says what is missing and how to install it.

## Quick start

You need Linux with systemd, Python 3.11 or newer with `pipx`, Node.js (to build the web app) and **tmux 3.8 or
newer** (distribution packages are often older; see [install](docs/install.md#tmux)).

```bash
git clone https://github.com/panescope/panescope && cd panescope
bin/build-wheel                                  # builds dist/panescope-<version>-py3-none-any.whl
pipx install ./dist/panescope-*.whl
panescope init && panescope service install      # config, certificates, the user service
panescope cert new laptop                        # a client certificate for your browser
```

Then import the CA and the `.p12` into the browser and open `https://localhost:8765`. The full walk-through, other
addresses and Google login: [`docs/install.md`](docs/install.md). Run `panescope doctor` whenever something looks
wrong.

## Optional dependencies (highly recommended)

| Dependency | What it enables |
|---|---|
| tmux ≥ 3.8 (**required** for Sessions) | every tmux pane live, agent status, interactive terminals |
| Netdata | the System charts (CPU, memory, disks, network, GPUs), alarms, disk sparklines |
| NVIDIA driver (NVML) | GPU memory per process and per pane, the GPU charts |
| Docker | containers per project, Docker's disk usage in Storage |
| git | branch, uncommitted changes and recent commits of each project |
| VS Code CLI | "Open in VS Code" in the browser (not yet installable from the package) |

`panescope doctor` prints the same table for your machine, with the command that fixes each missing item.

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

## Security in short

Panescope is a remote shell with the rights of the user who runs it: anyone who gets past its login owns that
account. So:

- There is no "auth off" switch. A fresh install accepts a browser only with a client certificate from its own CA
  (or a Google account you allow, if you turn that on).
- In proxy mode it listens on `127.0.0.1` only and refuses every request without a shared secret header from your
  proxy.
- In standalone mode a revoked certificate is refused at once, and its open terminals close within seconds.
- Every change it makes on your behalf is written to an audit log with who did it; typed terminal input is not.
- **No telemetry.** Panescope sends nothing anywhere.

Details, the threat model and how to report a vulnerability: [`SECURITY.md`](SECURITY.md). Problems with
certificates and browsers: [`docs/troubleshooting.md`](docs/troubleshooting.md).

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
