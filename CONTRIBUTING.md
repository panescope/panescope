# Contributing

Thank you for helping. Bug reports, fixes and small features are welcome. For anything larger, open an issue first so
we can agree on the shape before you write it.

Security problems go privately, not into an issue: [`SECURITY.md`](SECURITY.md).

## The contributor licence agreement

Panescope is offered under the AGPL-3.0-only and, separately, under commercial licences (see the README). Offering both
needs the author to hold the right to license all of the code. So every contributor signs the
[Contributor Licence Agreement](CLA.md) once, before their first pull request is merged. You keep the copyright in
your contribution; the agreement gives the author a licence to it, including the right to license it under other
terms. A sign-off line (DCO) alone is not enough, because it grants no right to relicense. In return the author promises
that Panescope, with your contribution, always stays available under the AGPL or another open source licence: it
can be sold under a commercial licence as well, but never only that way.

Signing is one click: the CLA Assistant bot comments on your first pull request with a link. It records your GitHub
account and the version of the agreement you signed.

## Setting up

You need Python 3.11 or newer, Node.js 24, and tmux 3.8 or newer on `PATH` for the tmux tests.

```bash
python3 -m venv backend/.venv && backend/.venv/bin/pip install -r backend/requirements.txt
(cd backend && .venv/bin/python -m pytest -q)                    # backend tests
(cd frontend && npm ci && npm run typecheck && npm test)         # frontend type check and tests
(cd frontend && npm run build && npm run size)                   # build, and the bundle size budgets
bin/build-wheel                                                  # the wheel with the web app inside
```

`bin/dev-backend [PORT]` runs a development backend on a private tmux server, and prints how to start the Vite
dev server beside it (`bin/dev-backend --env`). The frontend also runs on invented demo data with no backend at all:
`cd frontend && npm run dev:mock`. `.github/workflows/ci.yml` shows the full set of checks CI runs.

`deploy/test-vm/run.sh <out-dir>` installs a built wheel on a fresh Debian virtual machine (KVM, your user's own
`qemu:///session`) and checks the install, the standalone login and the proxy mode end to end. See
`deploy/test-vm/README.md`.

## Rules that keep it safe

- **Tests never touch your own tmux server.** They start tmux on private sockets (`tmux -L <name>`). Never point a
  test or a dev server at the default socket.
- **Every route is in the security suite.** A new HTTP or websocket route must get an entry in the per-route security
  tests, or the run fails. It must be refused without credentials in both modes.
- **No new way in without a login.** Do not add a setting, route or mode that serves anything without
  authentication, binds a non-loopback address without TLS, or skips the origin check on a changing request.
- **Fixtures and demo data are invented.** No capture of a real machine, account, host name or path goes into
  `backend/tests/fixtures` or `frontend/src/mock`.
- **Size budgets hold.** `npm run size` fails when a bundle grows past its budget; split the code rather than raise
  the budget.

Comments in the code cite design decisions by number (`D…`, `P…`); [`docs/decisions.md`](docs/decisions.md) says in
one line what each one is.

## Pull requests

- One topic per pull request, with tests for the logic it changes.
- All the checks above pass.
- Explain in the description what changes for a user, if anything (config keys, commands, behaviour).
