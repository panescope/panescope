# Design decisions cited in the code

Comments in the code cite design decisions by number. `D…` numbers come from the first design of the panel,
`P…` numbers from the design of Panescope as a public project; where they disagree, the `P` decision wins. The
original records are not part of this repository. This page says in one line what each cited number decided.

## D: the panel

| No. | Decision |
|---|---|
| D2 | Stack: Python FastAPI on uvicorn with one worker, psutil, NVIDIA NVML; React on the frontend. |
| D3 | The web app is served from the same origin as the API, so cookies and the Origin check need no cross-site rules. |
| D6 | Optional Google login with an email allow-list; every allowed user has full access (no roles). |
| D7 | Client-certificate login from a small private CA, as an equal alternative to Google. |
| D8 | Defence in depth behind a proxy: loopback bind, a shared secret header on every request, an Origin check on websockets. |
| D12 | The system and process views show all processes on the machine; the Sessions view shows the running user's tmux server only. |
| D17 | tmux's immutable pane id is the key for everything about a pane. |
| D18 | Live updates come from tmux control mode, one control client per tmux server. |
| D19 | A pane's foreground process is its terminal's foreground process group. |
| D20 | Process kind: an AI agent (`claude`, `codex`, `agy`) when the foreground process is one, otherwise a shell or another program. |
| D21 | Status model: agents are working, waiting or idle; other programs are running, idle or exited. |
| D22 | A pane's project is the first folder below a projects root that contains its working directory. |
| D23 | A full terminal on one pane uses its own linked tmux session and control client. |
| D24 | Actions are narrow and audited; changing requests need the configured Origin and a JSON body (cross-site request forgery defence). |
| D25 | Pane previews are real terminal emulators, scaled down. |
| D26 | Frontend stack and layout state: React, Vite, TypeScript, Tailwind; the layout is kept in the browser. |
| D28 | Working directory and I/O of other users' processes are recorded only where the kernel allows reading them. |
| D29 | Process recorder: one sampling thread, a fixed interval, heavy processes kept with longer raw history. |
| D30 | A process is identified by boot id, pid and start time, so a reused pid never merges two processes. |
| D31 | A process's project follows from its working directory, as for panes. |
| D32 | The Netdata proxy is an allow-list of charts and endpoints, never a pass-through. |
| D33 | Alarms: a badge in the header on every view, a banner for critical ones only. |
| D34 | The System view is one page with sticky section chips. |
| D35 | Navigation uses path URLs and a tiny history-API router, no router library. |
| D36 | Code splitting per view, with size budgets that the build checks. |
| D37 | CPU budget: the idle backend stays under 3 % of one core. |
| D38 | Storage uses its own Python scanner rather than an external tool. |
| D40 | Each scan keeps a reduced tree: large folders and the top levels, the rest folded into totals. |
| D41 | Storage scans run on a schedule per mount, plus a "Rescan now" button. |
| D42 | Scan results are stored in SQLite and compressed tree files, with retention. |
| D43 | After a scan of the disk that holds Docker's data, Docker's own usage report is stored with it (containers, images, build cache). |
| D44 | The storage API never touches the filesystem with client input; it reads stored scans only. |
| D45 | Growth and trends: a folder is compared with an earlier scan of the same mount. |
| D46 | The Storage view: a list and a treemap. |
| D47 | Storage CPU and I/O budget: scans run at low priority and keep the idle budget. |
| D48 | Files: named roots, relative paths, every path confined to its root on the server. |
| D49 | Symlinks that live inside a root are followed, for reading and writing, wherever they point. |
| D50 | No roles; every file change is audited with the identity. |
| D51 | Text or binary is detected; text larger than a limit is not opened in the editor. |
| D52 | No silent overwrite: each file has a content version, and a stale save gets 409. |
| D53 | Saves are atomic: a temporary file in the same folder, then a rename. |
| D54 | Uploads are streamed, capped in size, and never replace an existing file. |
| D55 | Create folder, rename and delete; no overwrite, and delete is permanent (no trash). |
| D56 | File bytes are served so that the browser never runs them as part of the app (sandboxing headers, download for active types). |
| D57 | Project classification is shared with the pane logic and can be overridden per project. |
| D58 | Git state comes from bounded, cached subprocesses, on request only. |
| D59 | The project page links panes, processes and containers from data already collected, without recomputing. |
| D60 | Markdown is rendered safely: no raw HTML, sanitised links. |
| D61 | "New tmux session here" starts a session in a project folder. |
| D62 | Frontend routes and lazy chunks for projects, files and the editor. |
| D63 | The projects and files features keep the idle CPU budget. |
| D64 | Client certificates come from a small private CA, one certificate per device; a certificate or a Google login is each enough on its own. |
| D66 | Device names match `[a-z0-9][a-z0-9-]{0,39}`; default validity 730 days, at most 1100; a device can be renewed under the same name. |
| D67 | The CA uses an EC P-256 key; its certificate lasts 10 years; the revocation list lasts 5 years and is rewritten on every revoke. |
| D68 | The `.p12` uses the legacy encryption every platform imports, and holds the device key and certificate only, not the CA. |
| D71 | Identity: `cert:<device>` from the certificate's common name, or the email from Google. |
| D72 | The proxy-side certificate login has its own end-to-end tests. |
| D73 | VS Code in the browser is Microsoft's `code serve-web`. |
| D76 | The VS Code server listens on a Unix socket with a token, never on a TCP port. |
| D77 | VS Code is reached through the backend's own proxy under `/code/`. |
| D78 | Under `/code/` the secret and Origin checks apply; the JSON body rule does not. |
| D79 | The VS Code server starts on demand as a user unit and stops after 2 idle hours. |
| D82 | VS Code audit: one record per editor opened, not per request. |
| D83 | The project page and its row menu get "Open in VS Code". |
| D84 | Tests of the VS Code proxy: forwarding, header stripping, refusals. |

## P: Panescope

| No. | Decision |
|---|---|
| P6 | Topologies: standalone (the default), a local proxy, or a relay through a server; never an open web shell. |
| P8 | Client certificates are the default login; Google is optional. |
| P9 | Everything machine-specific lives in `panescope.toml`; secrets stay out of it. |
| P11 | Optional dependencies are detected; a view whose dependency is missing says what is missing and how to install it. |
| P12 | tmux 3.8 or newer is required; control mode is never attached to an older tmux. |
| P18 | One settings object: defaults, then `panescope.toml`, then the environment; unknown keys and bad values refuse to start. |
| P19 | Several named projects roots. |
| P20 | Storage mounts are detected from the system's mount table, with include and exclude lists. |
| P21 | `GET /api/instance` gives the frontend the machine name, user, home, roots and the missing dependencies. |
| P22 | The tmux version gate is per view, never process-wide: without tmux 3.8 the other views still run. |
| P23 | The backend can serve the web app itself. |
| P24 | One shared "missing dependency" component in the frontend, with a re-check. |
| P25 | The frontend takes the machine name, user and home from the backend, never hard-coded. |
| P26 | A check on a host without Netdata, GPU or Docker: every view works or explains what is missing. |
| P27 | First-load budget: all JavaScript fetched for `/` stays within 1 MB. |
| P28 | Continuous integration from the first packaged release. |
| P29 | The import package is `panescope`; packaging lives in the root `pyproject.toml`. |
| P30 | The wheel carries the built web app. |
| P31 | State lives in XDG directories, never next to the code. |
| P32 | The `panescope` command: `init`, `serve`, `doctor`, `service`, `cert`, `version`; argparse only. |
| P33 | `panescope cert` manages the instance CA, device certificates, the server certificate and revocation in Python. |
| P34 | One CI workflow: backend tests, frontend checks and size budgets, the wheel. |
| P35 | In proxy mode the backend is reachable on loopback with the secret header only. |
| P36 | A fresh-machine check installs the wheel on a throwaway system. |
| P37 | Two auth modes, `proxy` and `standalone`; there is no third, unauthenticated one. |
| P38 | No unauthenticated non-loopback server: `serve` refuses it, and the gate refuses any request that did not arrive over TLS in standalone. |
| P39 | The client certificate reaches the app through uvicorn protocol subclasses. |
| P40 | Revoke is instant in three layers: new handshakes, every request, and open websockets. |
| P41 | The server certificate comes from the instance CA by default; a certificate from elsewhere can be configured. The instance CA's folder is `~/.config/panescope/ca`, or `ca/` beside the config file when `PANESCOPE_CONFIG` is set (amended 2026-12-08). |
| P42 | Identity and sessions in standalone: a device certificate or a Google session. |
| P43 | Built-in Google login in standalone, with an email allow-list. |
| P44 | Security tests per route, in each mode; a route missing from the suite fails the run. |
| P45 | Live checks never change a running instance's auth mode. |
| P47 | Private names stay out of the code; the public tree is an export that a leak scan against a private list of names must pass. |
| P49 | Standalone asks for a client certificate as optional; a browser without a usable one gets a readable refusal page, any other client a plain 403. |
| P50 | Every CA gets its own name (host, date and a short random tag), so a device that holds several can tell them apart. |
| P54 | A service restart never ends the user's tmux sessions. |
| P55 | Standalone sets its own hardening headers on every HTTP response. |
| P56 | The audit log never holds typed or pasted text. |
| P57 | Test fixtures and demo data are invented, never captured from a real machine. |
| P58 | `doctor` checks the address against the certificate, and certificate expiry is announced in the panel. |
| P59 | The leak scan covers file names, text, image metadata, the wheel and the built web app; text a user reads cites no decision number. |
