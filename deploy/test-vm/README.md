# Fresh-machine check in a KVM test VM (P36, P45)

Proves the install, proxy mode and standalone mode on a machine that has never seen this source tree: a
real Debian 13 virtual machine that starts from a snapshot. Every run boots a fresh copy-on-write
overlay of a prepared base disk, so a run never sees the last one. Everything is the user's own:
`qemu:///session` (never `qemu:///system`, which is shared with other users), user-mode
networking, no sudo.

```bash
bin/build-wheel                              # dist/panescope-<version>-py3-none-any.whl
deploy/test-vm/run.sh <out-dir> [--keep]     # about 11 min; prepares the base on first use; screenshots go to <out-dir>
deploy/test-vm/two.sh <out-dir> [--keep]     # two machines: a hub and a member, joined and checked (below, "Two machines")
deploy/test-vm/run.sh clean                  # a clean VM for a tester, left up (below, "The clean VM"); under a minute once its base exists
deploy/test-vm/run.sh list                   # the VMs of this cache: name, ssh and relay port, state
deploy/test-vm/run.sh stop [NAME]            # stop that kept VM and drop its run directory; no name: every kept VM of this cache
deploy/test-vm/ssh.sh [NAME] demo|debian 'command'  # a shell in a kept VM (NAME when more than one is up; debian has sudo, demo has not)
deploy/test-vm/prepare.sh --force            # rebuild the base disk
# in a VM kept with --keep: hang the NFS drive, test it, release it (setup first; teardown unmounts)
deploy/test-vm/ssh.sh [NAME] debian 'sudo bash /opt/harness/nfs_guest.sh setup|hang|status|release|teardown'
```

**What the host needs** (`run.sh` checks the commands, Chrome, Playwright, tmux and the wheel first, and names what is missing):

- Linux with KVM, and your user in the `kvm` group (see "kvm group" below).
- qemu and libvirt with the session daemon: on Debian or Ubuntu `sudo apt install qemu-system-x86 qemu-utils
  libvirt-daemon libvirt-clients`; plus `xorriso`, `curl`, `unzip`, `openssh-client`, `util-linux` (`flock`) and
  `iproute2` (`ss`).
- Python 3 with Playwright: `pip install playwright` (no `playwright install`: the checks drive the browser below).
- Google Chrome at `/usr/bin/google-chrome`: the stable `.deb` from <https://www.google.com/chrome/>.
- tmux 3.8, relocatable, at `~/.local/opt/tmux-3.8` with its own `lib/` (`libtinfow.so.6`,
  `libevent_core-2.1.so.7`) and `share/terminfo`, because Debian 13's tmux is older and the guest gets a copy.
  conda-forge's package is built that way: `conda create -p ~/.local/opt/tmux-3.8 -c conda-forge tmux=3.8`
  (or the same with `micromamba` or `mamba`).
- A built wheel: `bin/build-wheel` leaves exactly one `dist/panescope-*.whl`.

**The base** (`prepare.sh`, cache `~/.cache/panescope-test-vm/`, override with `PANESCOPE_TEST_VM_CACHE`):
the Debian 13 generic cloud image pinned in `lib.sh` (dated release, SHA-512 from Debian's
`SHA512SUMS`), downloaded once and verified before use; copied to `base.qcow2`, grown to 8 GB and
booted once with a cloud-init seed (`xorriso`): `python3`, `pipx`, `curl`, `dbus-user-session`,
`nfs-kernel-server` (disabled at boot; only the hung-drive case below starts it), the
login user `demo` with linger and no sudo, the cloud user `debian` with sudo for the harness, a
throwaway client key and host key generated in the cache (never the user's keys), then
cloud-init disabled and the guest powered off. `base.qcow2` is then read-only. `base.stamp`
holds the image checksum and the hash of `prepare.sh`; a change to either rebuilds the base (and
`base-stock.qcow2`, with its own `base-stock.stamp`, at the next `run.sh clean`). An
interrupted preparation destroys its own guest (`panescope-vmprep-<hash of the cache path>`, no
forwarded port). The preparation holds `prep.lock` in the cache; a run that finds it held waits
for it with a message, and the new base replaces the old one by a rename.

What `run.sh` does, each line counted as PASS or FAIL in the final summary:

1. Boots a new overlay of the base as a transient domain (2 vCPU, 2 GB, KVM), the guest's ssh and the harness relay forwarded to
   two ports of the run's own on the host's `127.0.0.1` only (never `0.0.0.0`, never 8765; see
   "Side by side"). Checks systemd as
   PID 1 and `running`, demo's linger and user manager, and that the overlay is fresh (no
   panescope config, state, pipx, unit, `Projects` or tmux in `~demo`; an ssh failure fails it).
2. Copies in over ssh (`tar`) the wheel, the tmux 3.8 build from `~/.local/opt/tmux-3.8` (to
   `~demo/.local/opt/tmux-3.8`, linked from `~demo/.local/bin/tmux`), a seed `~/Projects`, and
   `socks5.py` (run as root in a transient system unit).
3. As `demo`: `pipx install ./panescope-*.whl && panescope init && panescope service install`.
   `init` writes `[auth] mode = "standalone"` (P37), so the unit first runs standalone.
4. Standalone (P45 a): `doctor` exits 0; with `bind = "0.0.0.0"` planted beside init's `localhost` origin it
   exits 1 and names the address mismatch with the three edits (P58), and the toml is put back;
   `panescope cert new laptop` gives a `.p12` and its password, `panescope cert new soon --days 20` a device
   certificate ending within 30 days; `curl` inside the guest verifies the server certificate against the CA and gets
   200 with the device certificate, 403 without one, nothing over plain HTTP; a browser navigation without
   one gets the refusal page naming the CA (P49), whose name has the host, the day and 4 hex digits (P50).
   The P55 headers on a 200 and on a 403, no HSTS; a marker pasted through `/api/panes/<n>/keys`
   reaches the pane, and the guest's journal holds its audit line (`text_len`) but not the text (P56).
   The decision page from the package: `panescope decide post` writes a question, the device
   certificate answers it through `POST /api/decisions/<id>/answer`, and `panescope decide show` reads the answer
   by `cert:laptop` back with exit 0; `decide list --open` lists it before the answer and not after.
   VS Code from the package: `panescope code install` answered `no` on standard input exits 1 and leaves
   nothing; answered `yes`, it downloads the CLI from Microsoft's update service (the guest's own network),
   links `current` to `code-<commit>` (a regular `code`, mode 755) and writes the marked, not enabled unit.
5. `check_standalone.py`: headless Chrome holding the `.p12` (Playwright `client_certificates`)
   loads every view at desktop and phone width and `/api/whoami` says `cert:laptop`; the expiry banner
   names `soon` and its renewal command (P58); without a
   certificate it gets the refusal page (403, no script); `/code/?folder=<webapp>` shows VS Code's workbench
   with the project's `README.md` (the first start downloads the server, up to 5 min) and `/api/code/status`
   says running with the commit and the folder; with `/sessions` open, `panescope cert revoke laptop`
   (over `ssh.sh`) gets the next fetch refused and every open websocket closed within 2 s, a
   download in flight (a 4 GiB sparse file the page reads slowly) fails within 2.5 s without
   completing, and a new context with the same `.p12` is refused.
6. Switch to proxy: `mode = "proxy"` and `origin = "http://127.0.0.1:8765"` in the toml, restart.
7. `curl /api/health` inside the guest: 200 with `X-Panescope-Secret` and an identity header
   (`X-Auth-Email`; the gate refuses the secret alone), 401 without the secret (P35).
8. `check.py`: the view pass (`deploy/degraded-test/check.py`) over every view, desktop and phone.
9. `panescope doctor`; then a drive that really hangs (`nfs_guest.sh check`, as root in the guest, its output
   kept in `<out-dir>/nfs.log`): a folder exported over NFS and mounted hard over loopback on
   `/mnt/slowdrive`; with its server stopped, `stat -f` waits until killed after 5 s, and a `stat` with no
   limit still waits in the kernel (state D) 8 s later; started again, the waiting `stat` finishes and the
   mount answers. Only when the hang was real: the scan queue while it hangs, with `[storage] mounts` set to
   the hung drive and a healthy tmpfs (`/mnt/fastdrive`): both scan while the drive answers; with it hung, a
   scan of each is asked for, and the check expects what `QUEUE_EXPECT` in `nfs_guest.sh` says (`held`: the
   healthy drive's scan still waits after 60 s behind the hung one, which is how one queue for every drive
   behaves; `moves`: it finishes meanwhile). Today it expects `moves` with the hung drive unmarked: as a
   network mount it gets the 10-second probe before its scan, and its record must read skipped
   (`unreadable`, `QUEUE_SKIP`); `GET /api/storage/mounts` must give the same `silent_since` twice, 2 s
   apart, with `suggest_slow`. Then any hung scan is cancelled, the server started, the healthy scan done,
   the toml put back. A release that changes the queue changes `QUEUE_EXPECT` (and `QUEUE_TOML`, the
   `[storage]` table the check runs under). Then the export below a scanned drive (`nested`): the same
   export mounted again at `/mnt/outerdrive/share` inside a tmpfs drive, `[storage] mounts` set to
   `/mnt/outerdrive` and `/mnt/fastdrive`, nothing marked; with the export hung, a scan of each is asked
   for and both must finish within 60 s, the tree showing `share` as a mount node; then the release, the
   toml put back, the mounts removed. Then the export marked as slow (`lane`): `[storage] slow` set to
   `/mnt/slowdrive`, `mounts` to `/mnt/fastdrive`; a round with the drive answering must equal one ordinary
   pass of the scanner over it; then a folder of `BIG_FILES` (100 000) empty files is added and the drive
   hangs while a part reads it: the part runs outside the service's control group, the healthy drive scans
   within 30 s, the mounts route answers within 1.5 s, a restart of the service takes under 15 s and ends
   `Result=success`, the round goes on after it (its next part hangs before it begins a folder: the drive
   "not answering" with a time, no folder given up). Then the release (with as many files again added to
   `big` on the server side, so that a part reads it long enough to be caught inside); once the database
   shows a new part reading `big`, the drive hangs a second time, with no restart: after the patience the
   lane gives `big` up (one folder, the drive "not answering"). After the second release the round finishes
   with the reason "gave up on 1 folder", `big` as a `gave_up` node and the rest equal to the first round;
   then the toml put back and the drive unmounted.
   Then the memory helper (`memory_guest.sh`, as root in the guest, its output kept in
   `<out-dir>/memory.log`): the state the panel reports with the switch off, on without the helper, and ready;
   the helper installed by running the output of `panescope memory-helper` as root; the owner and mode of the
   installed files, `sudo -l -U demo` (`drop-caches` only); sudo refusing demo every other call, and the helper
   refusing every other call as root; `doctor` for each state and for a helper the group can write; the route
   `POST /api/system/memory/drop-caches` with the switch off (answers off, no sudo); the cache cleared
   (`Cached` down) under a 40-byte file-size limit with the time stamp still whole, too soon inside the
   interval (directly and through the route, audited), busy while root holds the lock, a planted time stamp
   refused, done again through the route once the interval has passed on the boot clock (its answer, `Cached`
   before and after, its audit line; the run waits until the VM is 620 s old); then the removal from `panescope memory-helper --remove`. Then the restart check (P54): demo's tmux server is ended with `kill-server` on demo's
   own socket, `POST /api/sessions` makes the panel start a new one, its `/proc/<pid>/cgroup` must lie outside
   the unit's cgroup (the backend's own `systemd-run --user --scope`), and after `systemctl --user restart
   panescope` the session must still exist. Then a VM reboot (a new boot id; the unit comes back through
   linger), and `panescope service uninstall` leaves no unit.
10. Without `--keep`: the VM is destroyed, the overlay and `.work/` deleted, and one more line
    checks that no qemu process, no session domain and nothing on the run's two ports is left.

**Two machines** (`two.sh OUT_DIR [--keep]`, about 20 min, 11 of them waiting; a hub and a member). It boots two overlays of the same
base side by side, each a run of this cache with its own name (the same build, start times one second apart, the
hub's first), so `run.sh list` and `run.sh stop` see both. The guests share a wire of their own: a second network
card on each, qemu's socket netdev (the hub listens on a third port of its run, recorded as `wire=` in its `ports`,
on the host's `127.0.0.1`; the member connects to it). The hub is `hub-vm` at 192.168.77.1, the member `lab-vm`
at 192.168.77.2, and `hub.test` names the hub in both guests' `/etc/hosts` (the stand-in for DNS). The member
reaches the hub over that wire only; the browser reaches it through the hub's relay, started with `--name
hub.test --target 192.168.77.1`. On a fresh copy of the base, as `demo` on each, the steps a user takes:

```bash
# the hub
pipx install ./panescope-*.whl && panescope init --address hub.test && panescope service install
printf '\n[hub]\nenabled = true\n' >> ~/.config/panescope/panescope.toml && systemctl --user restart panescope
panescope cert new laptop                    # the browser's device certificate
panescope hub invite lab                     # prints: panescope join psi1.…
# the member
pipx install ./panescope-*.whl && panescope init && panescope service install
panescope join psi1.…                        # the running service links within a second or two
```

Then, each line counted in the summary like `run.sh`'s: the join prints no lines to paste; the hub lists `lab`
online within 30 s (the run prints how many ms), with the member's service not restarted (the same pid) and its
`panescope.toml` unchanged; `panescope doctor` on the member reports the hub. The member's listening sockets
(`ss -ltnu`) are the same before the join and with the link up, and its link is one established connection to
the hub's port 8765.
`check_two.py`, in headless Chrome with the hub's `.p12` at `https://hub.test:8765`: the picker lists the hub
and `lab`; `lab`'s Sessions, System, Storage, Files and Projects pages come from `lab` (its own session, files
and host name; no answer carries the hub's refusal header); a terminal on `lab` takes typing and shows the
output, which is in `lab`'s pane too; a file of `lab` is listed, viewed, downloaded and uploaded. `lab`'s
service stopped: offline with a last-seen time in the picker and a banner on its page; started: online; the hub
restarted: `lab` reconnects by itself. `lab` on a wheel of another minor version (`wheel_version.py` writes a copy
of the built wheel that reports 0.2.0): "update needed" in the picker, no link, its page refused (409); back on
the hub's version: online. Then the page of all machines (next paragraph). With a terminal on `lab` open and a slow download of a sparse 4 GiB file in flight,
`panescope hub remove lab`: the terminal's socket closes, the download fails and the link is gone, each within
3 s. Back in `two.sh`: the member deleted its keys; invites that were used, are wrong (another code) or have
expired (the hub guest's clock moved 16 minutes ahead, then back) are refused and store nothing; its old keys,
put back, are refused five times (the hub's journal), which leaves its link client in a pause of 12 to 16 s;
`panescope leave && panescope join` with a new invite then links in under 6 s, with no restart. Last, the pin:
`[member] hub` set to another hub and a restart: the member does not link (offline on the hub, `pinned` in its
`status.json`) and `doctor` says why; `panescope join` with an invite for another hub than the pin is refused and
stores nothing. The base's Python is 3.13, so the run prints the guest's Pythons and runs nothing
under 3.14. Raw output: `OUT_DIR/two.log` and the screenshots; a failed run keeps `serial-hub.log` and
`serial-member.log`. The run needs no VS Code download and no NFS or memory helper parts.

`check_overview.py` (part of the same run) checks the hub's Machines page, its list of everyone's decisions and its
phone pushes. The member's guest has 2560 MiB and three processors against the hub's 2048 MiB and two, and 1 GiB
more on its disk, so neither card can pass for the other. Each card, at 1280 and 390 px, is compared with `free`, `df`, `nproc`, `/proc/loadavg` and tmux in
its own guest; the guests have no GPU and no Netdata, and the cards say so. The member's service gets SIGSTOP for
25 s: the hub's card stays fresh and the page as fast. With `refuse = ["sessions"]` the member's card says so and
the hub has no count. A decision posted on each machine with `panescope decide post` is answered on the hub's page,
and `panescope decide show` on its machine reads who answered; with the member stopped, the list names it.
The pushes go to `fake_net.py`, a stand-in for ntfy on the hub guest's loopback (`[notify] ntfy_server`), which writes
down every request. No clock is moved and the product has no switch for this: the hub measures with the monotonic
clock, which a change of the date does not move, so the run waits the real times. No push comes for a restart of the hub, restarts of the
member, its hang, or a third machine that is muted and never there; one comes 5 minutes after the member stopped,
holding the fixed text and the link only; none again after the hub restarts with the member still off; one comes for a critical
alarm on the hub, from an alarms source that `fake_net.py` makes up. `[hub]` and `[notify]` are the only settings.

The panel binds the guest's `127.0.0.1:8765` and checks `Origin`, so the browser has to load
`https://localhost:8765` (standalone) or `http://127.0.0.1:8765` (proxy) from inside the guest:
both checks start Chrome with the relay (stdlib, test harness only, connects to nothing but the
guest's `127.0.0.1:8765`) as the proxy, loopback included. A preflight through the relay must get
200 (the CA's device certificate, or the guest's secret) before Chrome runs, so the host's own port
8765 is never contacted. Playwright's TLS hop for the client certificate trusts the instance CA
through `NODE_EXTRA_CA_CERTS`. The CA, `.p12`, device key and secret copied to the run's `.work/` are
deleted with the VM.

**The clean VM** (`run.sh clean`, for an install test by a person or an agent). It boots a fresh overlay of a
second base, `base-stock.qcow2` (`prepare.sh --stock`): the same pinned image grown to 8 GB, where cloud-init sets
only the cloud user `debian` (passwordless sudo, like a machine's owner) and the ssh keys, then disables itself. No
package is added (no `pipx`, `dbus-user-session` or tmux; `python3` and `curl` come with the image), no linger, no
`demo`. Into it go the wheel (`/home/debian/panescope-*.whl`) and the harness relay (`/opt/harness/socks5.py`, an
enabled system unit `harness-socks5`, so it comes back after a guest reboot); nothing is installed or seeded. The
run then refuses the guest unless `pipx`, tmux, `dbus-user-session`, any linger and `~/.config/panescope` are absent
and the wheel's SHA-256 matches, prints how to reach it, and exits 0 with the VM up. Tmux, Chrome and Playwright
are not needed on the host for this mode. `run.sh list` marks it `(clean)`; `run.sh stop NAME` tears it down like
any kept VM (no qemu process, no overlay, no run directory left).

```bash
deploy/test-vm/run.sh clean                                   # prints NAME, the ssh line and the relay port
deploy/test-vm/ssh.sh NAME debian 'COMMAND'                   # a command in the guest as debian
deploy/test-vm/run.sh stop NAME                               # tear it down
```

What it prints for a shell: `ssh.sh` for single commands, and a plain `ssh -t -i <cache>/id_ed25519 -p <ssh port>
… debian@127.0.0.1` with the run's pinned `known_hosts` for an interactive one. For a browser on the host: the relay
`socks5://127.0.0.1:<relay port>` reaches the guest's `localhost:8765` (as `localhost` or `127.0.0.1`) and nothing
else, so the panel in the guest must listen on its loopback (an address of `localhost`; a panel bound to the
guest's LAN address is not reachable this way). Chromium takes `--proxy-server=socks5://127.0.0.1:<relay port>
--proxy-bypass-list='<-loopback>'` (Chromium never proxies loopback without the second flag); Playwright takes
`proxy={"server": "socks5://127.0.0.1:<relay port>"}` on the context. Until something listens on the guest's 8765 a
load fails with `ERR_SOCKS_CONNECTION_FAILED`; the host's own port 8765 is never contacted.

A device certificate, as `check_standalone.py` presents one: copy the `.p12` that `panescope cert new <name>`
made, and the instance CA, out of the guest (`ssh.sh NAME debian 'cat <path it printed>' > device.p12`, the same
for `ca.crt`), then give Playwright the `.p12` with its one-time password on the context,
`client_certificates=[{"origin": "https://localhost:8765", "pfxPath": "device.p12", "passphrase": "<password>"}]`,
beside the proxy, and set `NODE_EXTRA_CA_CERTS=<ca.crt>` before Playwright starts, so the server certificate is
verified (or `ignore_https_errors=True` to skip that). The `origin` there must equal the URL the page opens,
`https://localhost:8765` (not `127.0.0.1`, not another port), or no certificate is offered. A plain command-line
Chromium has no flag that takes a `.p12`, so a client certificate needs Playwright (or a real browser profile with
the `.p12` imported). Keep the copies in a private directory and delete them with the VM.

**Names.** Each run's VM is `panescope-test-<commit>-<UTC start>`, e.g.
`panescope-test-0123456789ab-20260101T120000Z`: the first 12 characters of the commit the wheel
reports (`GIT_HASH`, written by `backend/hatch_build.py`; for a wheel without one, `git rev-parse HEAD`,
and outside a git checkout the first 12 hex digits of the wheel's SHA-256), so a result is tied to a build. The name is printed in the run's first line and in
the summary. The run's overlay, domain XML, serial log and `.work/` (CA, `.p12`, secret, logs) live
in `~/.cache/panescope-test-vm/runs/<name>/`, and a run tears down only that VM and that directory.
A run, `run.sh stop` and `ssh.sh` only ever act on a VM whose run directory is in their own cache
(`PANESCOPE_TEST_VM_CACHE`), and destroy a domain only when it runs on that directory's overlay; a name from an argument, a directory or virsh is used only when it matches
`panescope-test-<12 hex>-<YYYYMMDD>T<HHMMSS>Z`.

**Side by side.** Runs with different names run at the same time (two take about 4 GB of RAM and
4 vCPUs). Only a start under a name whose VM or run directory exists is refused (exit 75), before it
touches anything; the name is claimed by creating its run directory. Each run takes the first two
ports in 8793-8892 that nothing on the host listens on and no run directory of the cache records,
under `~/.cache/panescope-test-vm-ports.lock`, held from the pick until qemu listens on them, and writes
them to `runs/<name>/ports` (`ssh=`, `relay=`); `ssh.sh`, `check.py`, `check_standalone.py`, the
relay preflight, the teardown check and the ssh control socket (`cm-<ssh port>-<user>`) read them
from there. A run holds `runs/<name>.lock` while it boots and checks; `run.sh stop` without a name
stops every kept VM of the cache and skips a run in progress, and with a name it refuses one.
`PANESCOPE_TEST_VM_TIME=YYYYMMDDTHHMMSSZ` replaces the start time in the name, only to test the refusal.

A failed run copies the guest's serial log to `<out-dir>/serial.log` first. A run stopped with
SIGTERM or Ctrl-C (the scripts supervise their own child, which runs under `sg kvm` until the next
login) stops its checks and tears down like a finished one; the exit handler ignores further
signals, so a second one cannot cut the teardown short.

**kvm group:** `/dev/kvm` needs it. Until the next login the scripts re-run themselves under
`sg kvm`. The session `libvirtd` (started on demand, leaves after 120 s idle) passes its groups to
qemu, so a run waits up to 150 s for one started without `kvm` to leave.

