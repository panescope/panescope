#!/usr/bin/env bash
# P36 / P45 fresh-machine check in a KVM test VM (README.md lists the numbered checks),
# against a Debian 13 guest that boots from a fresh copy-on-write overlay of the prepared base
# (prepare.sh), under the user's own qemu:///session.
#   deploy/test-vm/run.sh OUT_DIR [--keep]   OUT_DIR gets the screenshots; --keep leaves the VM up
#   deploy/test-vm/run.sh clean               a clean VM for a tester: a fresh overlay of the stock base
#                                             (prepare.sh --stock), only the wheel copied into ~debian and
#                                             the relay started; no install, no check; left up for `stop`
#   deploy/test-vm/run.sh list                the VMs of this cache: name, ssh and relay port, state
#   deploy/test-vm/run.sh stop [NAME]         stop that kept VM and drop its run directory; without
#                                             a name, every kept VM with a run directory in this cache
# Runs with different names (panescope-test-<commit12>-<UTC second>) run side by side, each on two
# free ports of its own (lib.sh pick_ports); only a start under a name whose VM or run directory
# exists is refused (exit 75). PANESCOPE_TEST_VM_TIME=YYYYMMDDTHHMMSSZ replaces the start time in the
# name (for testing that refusal only).
# Needs: bin/build-wheel run first, the tmux 3.8 build in ~/.local/opt/tmux-3.8, qemu-kvm +
# libvirt + xorriso, python3 with Playwright and /usr/bin/google-chrome.
set -uo pipefail
# The cache path as ssh, qemu and prepare.sh see it: absolute (they run from other directories), checked against
# ssh's control-socket limit before anything else runs, the image download included.
c=${PANESCOPE_TEST_VM_CACHE:-$HOME/.cache/panescope-test-vm}
PANESCOPE_TEST_VM_CACHE=$(realpath -ms -- "$c") || { echo "test-vm: the cache path $c cannot be resolved" >&2; exit 1; }
export PANESCOPE_TEST_VM_CACHE
. "$(dirname "$0")/lib.sh"
check_cm_path
TMUX_SRC="$HOME/.local/opt/tmux-3.8"

stop_one() {  # NAME: a kept VM whose run directory is in this cache; never a run in progress
  use_run "$1"
  [ -d "$run_dir" ] || { echo "test-vm: $1 has no run directory in $CACHE; not touched" >&2; return 1; }
  exec 9>>"$run_lock"
  if ! flock -n 9; then
    exec 9>&-; echo "test-vm: $1 is a run in progress; not touched (stop that run with Ctrl-C)" >&2; return 1
  fi
  teardown; exec 9>&-
  if [ -n "$destroyed" ]; then echo "test-vm: stopped $1 and removed its run directory"
  else echo "test-vm: removed only the run directory of $1 (no VM of that name runs on this cache's overlay; nothing destroyed)"; fi
}
stop_cmd() {
  hold_signals   # a stop runs to the end
  if [ -n "${1:-}" ]; then stop_one "$1"; exit; fi
  local n; for n in $(run_names); do stop_one "$n" 2>&1 | sed 's/^test-vm: \(.*\) is a run in progress.*/test-vm: skipping \1 (a run in progress)/'; done
  if dom_running "$PREP_DOM" && flock -n "$CACHE/prep.lock" true 9>&- 8>&- 7>&-; then
    echo "test-vm: stopping this cache's leftover prep guest $PREP_DOM"; dom_destroy "$PREP_DOM"
  fi
  exit 0
}
list_cmd() {
  local n st
  printf '%-46s %-5s %-5s %s\n' NAME SSH RELAY STATE
  for n in $(run_names); do
    use_run "$n"
    st=$(virsh domstate "$n" 2>/dev/null) || st="no domain"
    if in_progress; then st="$st, run in progress"
    elif [ "$st" != "no domain" ] && ! dom_ours; then st="leftover directory of this cache, not running here (a domain of that name belongs to another cache)"
    else st="$st, kept"; fi
    [ -e "$run_dir/clean" ] && st="$st (clean)"
    printf '%-46s %-5s %-5s %s\n' "$n" "${SSH_PORT:--}" "${SOCKS:--}" "$st"
  done
  exit 0
}
case "${1:-}" in
  stop) need_kvm "$0" "$@"; [ $# -le 2 ] || die "usage: $0 stop [NAME]"; stop_cmd "${2:-}" ;;
  list) need_kvm "$0" "$@"; list_cmd ;;
  clean) [ $# = 1 ] || { echo "usage: $0 clean" >&2; exit 2; } ;;
  ""|-*) echo "usage: $0 OUT_DIR [--keep] | clean | list | stop [NAME]" >&2; exit 2 ;;
esac
need_kvm "$0" "$@"
stop_traps
clean="" out="" keep=""
if [ "$1" = clean ]; then clean=1   # kept only once it is up (keep is set just before its exit 0)
else out=$(mkdir -p "$1" && cd "$1" && pwd); keep=${2:-}; fi
owned="" fail=0 skip_dom=1
# A failed run keeps the guest's serial log in OUT_DIR before its run directory goes (clean: its tail on stderr).
save_serial() {
  [ -e "$run_dir/serial.log" ] || return 0
  if [ -n "$out" ]; then cp "$run_dir/serial.log" "$out/serial.log" && echo "test-vm: serial log kept in $out/serial.log" >&2
  else echo "test-vm: the guest's serial log ends:" >&2; tail -n 20 "$run_dir/serial.log" >&2; fi
  true
}
finish() {  # EXIT: no further signal cuts this short; stop a check still running, then tear down only what this run made
  local rc=$?
  hold_signals
  pkill -TERM -P $$ 2>/dev/null
  [ -n "$owned" ] || return 0
  [ "$rc" = 0 ] && [ "$fail" = 0 ] || save_serial
  [ "$keep" = --keep ] || teardown
}
trap finish EXIT
shopt -s nullglob; wheels=("$repo"/dist/panescope-*-py3-none-any.whl); shopt -u nullglob
[ ${#wheels[@]} -eq 1 ] || die "need exactly one dist/panescope-*.whl (run bin/build-wheel)"
wheel=${wheels[0]}
for c in virsh qemu-img xorriso curl unzip ssh ssh-keygen flock ss sg sha256sum python3; do
  command -v "$c" >/dev/null || die "needs $c on PATH (deploy/test-vm/README.md, what the host needs)"
done
if [ -z "$clean" ]; then   # the clean VM runs no check: no tmux copy, no browser
  [ -x "$TMUX_SRC/bin/tmux" ] || die "needs the tmux 3.8 build in $TMUX_SRC"
  [ -x /usr/bin/google-chrome ] || die "needs Google Chrome at /usr/bin/google-chrome"
  python3 -c 'import playwright' 2>/dev/null || die "needs python3 with Playwright (pip install playwright)"
fi
# The VM's name ties the result to the build: panescope-test-<commit12>-<UTC start>, the commit
# being the one the wheel reports (hatch_build.py's GIT_HASH); HEAD only if the wheel has none.
bh=$(unzip -p "$wheel" panescope/_build.py 2>/dev/null | sed -n "s/^GIT_HASH = '\([0-9a-f]*\)\(+dirty\)\?'$/\1\2/p")
gh=${bh:0:12}; src="the wheel's build ${bh:-?}"
[ -n "$gh" ] || { gh=$(git -C "$repo" rev-parse --short=12 HEAD 2>/dev/null) && src="HEAD (the wheel reports none)"; }
# Outside a git checkout: the wheel's own hash, so the name still names this build.
[ -n "$gh" ] || { gh=$(sha256sum "$wheel" | cut -c1-12) && src="the wheel's SHA-256 (no commit known)"; }
[[ $gh =~ ^[0-9a-f]{12}$ ]] || die "no 12-hex id for the VM name (got '$gh')"
use_run "$PREFIX$gh-${PANESCOPE_TEST_VM_TIME:-$(date -u +%Y%m%dT%H%M%SZ)}"
# Only a second start under the same name is refused: a domain of that name in qemu:///session,
# a run of that name holding its lock, or its run directory. mkdir is the atomic claim.
refuse() { echo "test-vm: $DOM exists already ($*); not started" >&2; exit 75; }
mkdir -p "$CACHE/runs"; chmod 700 "$CACHE"
dom_exists "$DOM" && refuse "a domain in qemu:///session"
[ -e "$run_dir" ] && refuse "its run directory $run_dir"
exec 9>>"$run_lock"
flock -n 9 || refuse "a run of that name is in progress"
mkdir "$run_dir" 2>/dev/null || refuse "its run directory $run_dir"
owned=1   # the run directory is ours; the domain becomes ours when we create it (skip_dom)
dom_exists "$DOM" && refuse "a domain in qemu:///session"
mkdir -p "$work"; chmod 700 "$work"
echo "test-vm: $DOM ($(basename "$wheel"), commit from $src)"

if [ -n "$clean" ]; then  # the clean VM: boot, copy the wheel, start the relay, check it is stock, print, keep
  "$here/prepare.sh" --stock || die "prepare.sh --stock failed"
  need_libvirtd_kvm
  exec 8>>"$PORTS_LOCK"; flock 8 || die "could not take $PORTS_LOCK"
  pick_ports
  : > "$run_dir/clean"   # run.sh list marks it
  qemu-img create -q -f qcow2 -F qcow2 -b "$STOCK_BASE" "$run_dir/overlay.qcow2" 9>&- 8>&- || die "qemu-img create failed"
  domain_xml "$DOM" "$run_dir/overlay.qcow2" "$run_dir/serial.log" > "$run_dir/domain.xml"
  skip_dom=""
  virsh create "$run_dir/domain.xml" >/dev/null || die "virsh create failed"
  exec 8>&-
  wait_ssh 180 || die "no ssh from the guest within 180 s"
  vssh debian 'timeout 120 systemctl is-system-running --wait' >/dev/null 2>&1   # running or degraded: ssh answers either way
  whl=$(basename "$wheel")
  vssh debian "cat > ~/$whl" < "$wheel" || die "copying the wheel into ~debian failed"
  # The harness relay (socks5.py, as in the full run) as an enabled system unit: it comes back after a reboot.
  vssh debian 'sudo install -D -m 644 /dev/stdin /opt/harness/socks5.py' < "$here/socks5.py" || die "copying the relay failed"
  printf '%s\n' '[Unit]' 'Description=Test harness only: SOCKS5 relay to 127.0.0.1:8765' 'After=network.target' \
    '[Service]' 'ExecStart=/usr/bin/python3 /opt/harness/socks5.py' 'StandardOutput=file:/run/socks5.log' \
    '[Install]' 'WantedBy=multi-user.target' \
    | vssh debian 'sudo install -m 644 /dev/stdin /etc/systemd/system/harness-socks5.service && sudo systemctl daemon-reload && sudo systemctl enable -q --now harness-socks5.service' \
    || die "starting the relay failed"
  # The guest as the tester gets it: none of what the install needs, and the wheel unchanged.
  extra=$(vssh debian 'command -v pipx tmux; dpkg-query -W -f="\${Status}" dbus-user-session 2>/dev/null | grep -q "ok installed" && echo dbus-user-session; ls /var/lib/systemd/linger 2>/dev/null; ls -d ~/.config/panescope ~/.local/share/pipx 2>/dev/null; true')
  [ -z "$extra" ] || die "the guest is not stock: [$(tr '\n' ' ' <<<"$extra")]"
  sum=$(vssh debian "sha256sum ~/$whl" | cut -d' ' -f1)
  [ "$sum" = "$(sha256sum "$wheel" | cut -d' ' -f1)" ] || die "the wheel in the guest differs from $wheel"
  vssh debian 'systemctl is-active -q harness-socks5.service' || die "the relay is not active in the guest"
  cat <<EOF

test-vm: $DOM is up (clean): stock Debian 13, nothing installed, no linger; /home/debian/$whl
  shell (debian, passwordless sudo):  deploy/test-vm/ssh.sh $DOM debian 'COMMAND'
  interactive:  ssh -t -i $CACHE/id_ed25519 -p $SSH_PORT -o IdentitiesOnly=yes -o UserKnownHostsFile=$work/known_hosts debian@127.0.0.1
  browser:      SOCKS5 proxy socks5://127.0.0.1:$SOCKS reaches the guest's localhost:8765 and nothing else
                (Chromium: --proxy-server=socks5://127.0.0.1:$SOCKS --proxy-bypass-list='<-loopback>')
  stop:         deploy/test-vm/run.sh stop $DOM
EOF
  keep=--keep; exit 0
fi
"$here/prepare.sh" || die "prepare.sh failed"

pass=0 fail=0; results=()
ok()  { pass=$((pass+1)); results+=("PASS  $1"); echo "PASS  $1"; }
bad() { fail=$((fail+1)); results+=("FAIL  $1"); echo "FAIL  $1"; }
step() { echo; echo "== $*"; }
as_demo() { vssh demo "$1"; }
as_root() { vssh debian "sudo bash -c $(printf '%q' "$1")"; }
# HTTP status of /api/health inside the guest; the secret goes through stdin, never argv.
health() {  # $1 = with|without
  local h='printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)"'
  [ "$1" = without ] && h='printf "X-Nothing: 1\n"'
  as_demo "$h | curl -s -o /dev/null -w '%{http_code}' -m 5 -H @- http://127.0.0.1:8765/api/health" 2>/dev/null
}
wait_health() {  # until 200, up to $1 seconds
  for _ in $(seq 1 "$1"); do [ "$(health with)" = 200 ] && return 0; sleep 1; done; return 1
}
boot() {  # after ssh answers: the system state and demo's user manager
  local s; s=$(as_root 'timeout 120 systemctl is-system-running --wait' 2>/dev/null)
  for _ in $(seq 1 30); do as_root 'systemctl is-active -q user@$(id -u demo).service' && break; sleep 1; done
  echo "$s"
}

step "VM from a fresh overlay of the prepared base (qemu:///session, KVM)"
need_libvirtd_kvm
# The ports lock is held from the pick until qemu listens on them (virsh create returns then).
exec 8>>"$PORTS_LOCK"; flock 8 || die "could not take $PORTS_LOCK"
pick_ports
echo "test-vm: $DOM: ssh on 127.0.0.1:$SSH_PORT, relay on 127.0.0.1:$SOCKS ($run_dir/ports)"
qemu-img create -q -f qcow2 -F qcow2 -b "$BASE" "$run_dir/overlay.qcow2" 9>&- 8>&- || die "qemu-img create failed"
domain_xml "$DOM" "$run_dir/overlay.qcow2" "$run_dir/serial.log" > "$run_dir/domain.xml"
t0=$(date +%s)
skip_dom=""   # from here a domain of this name is ours (refused above when one existed)
virsh create "$run_dir/domain.xml" >/dev/null || die "virsh create failed"
exec 8>&-
wait_ssh 180 || die "no ssh from the guest within 180 s (serial log: $out/serial.log)"
state=$(boot)
pid1=$(as_root 'ps -o comm= -p 1')
[ "$pid1" = systemd ] && [ "$state" = running ] && ok "systemd is PID 1, system $state (ssh after $(( $(date +%s) - t0 )) s)" \
  || bad "PID 1 = $pid1, system $state ($(as_root 'systemctl --failed --no-legend' | tr '\n' ' '))"
linger=$(as_root 'loginctl show-user demo --property=Linger --value' 2>/dev/null)
[ "$linger" = yes ] && as_root 'systemctl is-active -q user@$(id -u demo).service' \
  && ok "demo has linger, user manager running" || bad "demo linger=$linger"
boot1=$(as_root 'cat /proc/sys/kernel/random/boot_id')
left=$(as_demo 'ls -d ~/.config/panescope ~/.local/state/panescope ~/.local/share/pipx ~/Projects ~/*.whl 2>/dev/null; ls ~/.config/systemd/user 2>/dev/null; tmux -V 2>/dev/null; true'); rc=$?
[ "$rc" = 0 ] && [ -z "$left" ] && ok "fresh overlay: no panescope config, state, pipx, unit, Projects or tmux in ~demo (boot $boot1)" \
  || bad "fresh overlay: ssh as demo exit $rc, found [$(tr '\n' ' ' <<<"$left")]"
echo "$(as_root '. /etc/os-release; echo "$PRETTY_NAME"'), kernel $(as_root 'uname -r'), $(as_root 'python3 -V'), pipx $(as_root 'pipx --version'), overlay $(du -h "$run_dir/overlay.qcow2" | cut -f1) on $(basename "$BASE")"

step "copy in: the wheel, the tmux 3.8 build, a seed ~/Projects, the harness relay"
stage="$work/stage"; mkdir -p "$stage/.local/opt/tmux-3.8/bin" "$stage/.local/opt/tmux-3.8/lib" "$stage/.local/opt/tmux-3.8/share" "$stage/.local/bin" "$stage/Projects"
T="$stage/.local/opt/tmux-3.8"
cp "$TMUX_SRC/bin/tmux" "$T/bin/"
cp -L "$TMUX_SRC"/lib/libtinfow.so.6 "$TMUX_SRC"/lib/libevent_core-2.1.so.7 "$T/lib/"
cp -r "$TMUX_SRC/share/terminfo" "$T/share/"
cp "$wheel" "$stage/"
P="$stage/Projects"
mkdir -p "$P/webapp" "$P/notes" "$P/Teaching/ml" "$P/Teaching/db"
printf '# webapp\n\nA demo project with a compose file and a git repo.\n' > "$P/webapp/README.md"
printf 'services:\n  web:\n    image: nginx\n' > "$P/webapp/compose.yaml"
git -C "$P/webapp" init -q
git -C "$P/webapp" -c user.email=demo@example.test -c user.name=demo commit -q --allow-empty -m init
printf '# ml\n' > "$P/Teaching/ml/README.md"; printf '# db\n' > "$P/Teaching/db/README.md"
tar -C "$stage" -cf - . | as_demo 'tar -xf - -C ~' || bad "copy into ~demo"
vssh debian 'sudo install -D -m 644 /dev/stdin /opt/harness/socks5.py' < "$here/socks5.py"
rm -rf "$stage"
as_demo 'ln -sf ~/.local/opt/tmux-3.8/bin/tmux ~/.local/bin/tmux && tmux -V' \
  && ok "tmux 3.8 in ~demo/.local/bin" || bad "tmux in ~demo/.local/bin"

step "the install commands, as demo"
whl=$(basename "$wheel")
echo "\$ pipx install ./$whl && panescope init && panescope service install"
if as_demo "pipx install ./$whl && panescope init && panescope service install"; then
  ok "pipx install + panescope init + panescope service install"
else
  bad "pipx install + panescope init + panescope service install"
fi
as_demo 'systemctl --user is-active -q panescope.service' && ok "panescope.service active" \
  || bad "panescope.service not active"

step "standalone (P37-P45): the mode init writes"
as_demo 'grep -q "^mode = \"standalone\"" ~/.config/panescope/panescope.toml' \
  && ok "init wrote [auth] mode = \"standalone\"" || bad "init did not write mode = standalone"
as_demo 'panescope doctor'; rc=$?
[ "$rc" = 0 ] && ok "panescope doctor (standalone): exit 0" || bad "panescope doctor (standalone): exit $rc"
# P58: a planted address mismatch (a network bind beside init's localhost origin) that doctor names with its
# edits; the toml is put back before anything restarts the unit.
TOML=/home/demo/.config/panescope/panescope.toml
as_demo "cp $TOML ~/.p58.toml && sed -i 's/^bind = .*/bind = \"0.0.0.0\"/' $TOML"
dout=$(as_demo 'panescope doctor'); rc=$?
as_demo "mv ~/.p58.toml $TOML"
grep -E '^\[FAIL\] Address' <<<"$dout"; grep -A7 '^\[FAIL\] Address' <<<"$dout" | grep -E '^ +(bind|origin|panescope cert server)'
[ "$rc" = 1 ] && grep -q '^\[FAIL\] Address: bind 0.0.0.0 is reachable from the network, but the origin names this machine only (localhost)' <<<"$dout" \
  && grep -qF 'origin = "https://<host-or-ip>:8765"' <<<"$dout" && grep -qF 'panescope cert server --name <host-or-ip>' <<<"$dout" \
  && as_demo "grep -qx 'bind = \"127.0.0.1\"' $TOML" \
  && ok "planted address mismatch (P58): doctor exits 1, names it and prints the edits; toml put back" \
  || bad "planted address mismatch (P58): doctor exit $rc, Address line [$(grep -m1 'Address' <<<"$dout")]"
# init --address with the guest's own LAN address, into a second config folder (PANESCOPE_CONFIG): bind, origin
# and the server certificate agree for doctor, and the CA is made beside that config (the running unit's CA in
# ~/.config/panescope/ca is left as it is).
gip=$(as_demo "hostname -I | awk '{print \$1}'")
echo "\$ PANESCOPE_CONFIG=~/alt/panescope.toml panescope init --address $gip"
aout=$(as_demo "PANESCOPE_CONFIG=~/alt/panescope.toml panescope init --address $gip >/dev/null && PANESCOPE_CONFIG=~/alt/panescope.toml panescope doctor; stat -c '%a %n' ~/alt/ca ~/alt/ca/ca.key ~/alt/ca/server/key.pem")
grep -E '^\[.{4}\] Address' <<<"$aout"; grep -E '^[0-7]{3} ' <<<"$aout"
[ -n "$gip" ] && grep -qx "\[ok  \] Address: bind $gip, origin host $gip, named by the server certificate" <<<"$aout" \
  && grep -qx '700 /home/demo/alt/ca' <<<"$aout" && grep -qx '600 /home/demo/alt/ca/ca.key' <<<"$aout" \
  && grep -qx '600 /home/demo/alt/ca/server/key.pem' <<<"$aout" \
  && ok "init --address $gip: doctor's Address agrees; the CA beside PANESCOPE_CONFIG (0700, ca.key 0600)" \
  || bad "init --address ${gip:-<no address>}: Address line [$(grep -m1 'Address' <<<"$aout")]"
echo "\$ panescope cert new laptop"
newout=$(as_demo 'panescope cert new laptop'); rc=$?
grep -v 'password:' <<<"$newout"
pw=$(sed -n 's/^ *password: *\([^ ]*\).*/\1/p' <<<"$newout")
CA=/home/demo/.config/panescope/ca
( umask 077
  printf '%s\n' "$pw" > "$work/p12pass"
  for f in ca.crt devices/laptop/laptop.p12 devices/laptop/cert.pem devices/laptop/key.pem; do
    as_demo "cat $CA/$f" > "$work/$(basename "$f")"
  done )
[ "$rc" = 0 ] && [ -n "$pw" ] && [ -s "$work/laptop.p12" ] && ok "cert new laptop: .p12 + one-time password" \
  || bad "cert new laptop: exit $rc"
# P58: a device certificate ending within 30 days; check_standalone.py looks for its banner.
as_demo 'panescope cert new soon --days 20 >/dev/null' && ok "cert new soon --days 20 (for the expiry banner)" \
  || bad "cert new soon --days 20"
# curl inside the guest verifies the server certificate against the instance CA (no -k).
tls_health() {  # $1 = with|without the device certificate
  local c="--cacert $CA/ca.crt"
  [ "$1" = with ] && c="$c --cert $CA/devices/laptop/cert.pem --key $CA/devices/laptop/key.pem"
  as_demo "curl -s -o /dev/null -w '%{http_code}' -m 5 $c https://localhost:8765/api/health" 2>/dev/null
}
for _ in $(seq 1 30); do [ "$(tls_health with)" = 200 ] && break; sleep 1; done
c=$(tls_health with); [ "$c" = 200 ] && ok "https /api/health with the device certificate: 200 (server cert verified)" \
  || bad "https /api/health with the device certificate: $c"
c=$(tls_health without); [ "$c" = 403 ] && ok "https /api/health without a certificate: 403 from the gate (P49)" \
  || bad "https /api/health without a certificate: $c"
# P49: a browser navigation without a certificate gets the readable refusal page, naming the CA;
# P50: that CA's name carries the host, the day and 4 hex digits.
cacn=$(openssl x509 -noout -subject -nameopt multiline -in "$work/ca.crt" | sed -n 's/^ *commonName *= *//p')
rp=$(as_demo "curl -s -D - -m 5 --cacert $CA/ca.crt -H 'Accept: text/html' https://localhost:8765/sessions" 2>/dev/null | tr -d '\r')
grep -q '^HTTP/1.1 403' <<<"$rp" && grep -qi '^content-type: text/html' <<<"$rp" \
  && grep -qF 'A device certificate is required.' <<<"$rp" && grep -qF "<b>$cacn</b>" <<<"$rp" \
  && grep -qF 'Remove a revoked certificate' <<<"$rp" && ! grep -qi '<script' <<<"$rp" \
  && ok "refusal page (P49): a browser without a certificate gets 403 text/html naming the CA [$cacn], no script" \
  || bad "refusal page (P49): [$(head -1 <<<"$rp")], CA [$cacn]"
[[ "$cacn" =~ ^Panescope\ Device\ CA\ \([^\ ]+\ [0-9]{4}-[0-9]{2}-[0-9]{2}\ [0-9a-f]{4}\)$ ]] \
  && ok "CA name (P50): $cacn" || bad "CA name (P50): [$cacn]"
c=$(as_demo "curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8765/api/health" 2>/dev/null)
[ "$c" != 200 ] && ok "plain http /api/health: not served ($c)" || bad "plain http /api/health: $c"
# P55: the hardening headers on an answer (GET /api/health) and on a refusal (a POST without Origin: 403); no HSTS.
dev="--cacert $CA/ca.crt --cert $CA/devices/laptop/cert.pem --key $CA/devices/laptop/key.pem"
h1=$(as_demo "curl -s -o /dev/null -D - -m 5 $dev https://localhost:8765/api/health" 2>/dev/null | tr -d '\r' | tr 'A-Z' 'a-z')
h2=$(as_demo "curl -s -o /dev/null -D - -m 5 $dev -X POST -H 'Content-Type: application/json' -d '{}' https://localhost:8765/api/sessions" 2>/dev/null | tr -d '\r' | tr 'A-Z' 'a-z')
miss=""
for h in "x-content-type-options: nosniff" "referrer-policy: same-origin" "x-frame-options: deny" "content-security-policy: frame-ancestors 'none'"; do
  grep -qxF "$h" <<<"$h1" || miss="$miss [200: $h]"; grep -qxF "$h" <<<"$h2" || miss="$miss [403: $h]"
done
grep -q '^strict-transport-security' <<<"$h1$h2" && miss="$miss [HSTS sent]"
[ -z "$miss" ] && grep -q '^http/1.1 200' <<<"$h1" && grep -q '^http/1.1 403' <<<"$h2" \
  && ok "standalone headers (P55): nosniff, same-origin, DENY, frame-ancestors on a 200 and a 403; no HSTS" \
  || bad "standalone headers (P55):${miss:- status [$(head -1 <<<"$h1")] [$(head -1 <<<"$h2")]}"
# P56: a marker pasted through POST /api/panes/<n>/keys reaches the pane and appears nowhere in the guest's journal
# (read whole, as root, and searched on the host, so no logged command line carries the marker).
marker="P56-PASTE-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
as_demo 'tmux new-session -d -s p56 -x 120 -y 30'
pn=$(as_demo 'tmux display-message -p -t p56 "#{pane_id}"' 2>/dev/null); pn=${pn#%}
c=$(as_demo "curl -s -o /dev/null -w '%{http_code}' -m 10 $dev -H 'Origin: https://localhost:8765' -H 'Content-Type: application/json' -d '{\"text\":\"# $marker\",\"enter\":true}' https://localhost:8765/api/panes/$pn/keys" 2>/dev/null)
sleep 1
seen=$(as_demo 'tmux capture-pane -p -t p56' 2>/dev/null | grep -cF "$marker")
as_demo 'tmux kill-session -t p56'
jr=$(as_root 'journalctl --no-pager -o cat' 2>/dev/null)
inj=$(grep -cF "$marker" <<<"$jr"); aud=$(grep -c "cert:laptop tmux.keys .*\"pane\": \"%$pn\".*\"text_len\": $(( ${#marker} + 2 ))" <<<"$jr")
[ "$c" = 200 ] && [ "$seen" -ge 1 ] && [ "$aud" = 1 ] && [ "$inj" = 0 ] \
  && ok "pasted marker (P56): in the pane, its tmux.keys audit line in the journal with text_len only, the text in no journal line" \
  || bad "pasted marker (P56): POST $c, in the pane $seen, audit lines $aud, journal lines with the marker $inj"

# The decision page from the package. `panescope decide post` writes a question, the device
# certificate answers it through the API, `panescope decide show` reads the answer back (exit 0, verified).
q='{"asked_by":{"phase":"test-vm","step":"decide"},"question":"Keep the demo session?","context":"A check of the test VM.","options":[{"key":"keep","label":"Keep it","pluses":[],"minuses":[]},{"key":"drop","label":"Drop it","pluses":[],"minuses":[]}],"recommendation":"keep","why":"it is used","why_otherwise":"if nobody uses it"}'
did=$(printf '%s' "$q" | as_demo 'panescope decide post -'); prc=$?
open1=$(as_demo 'panescope decide list --open' 2>/dev/null | grep -c "^$did ")
c=$(as_demo "curl -s -o /dev/null -w '%{http_code}' -m 10 $dev -H 'Origin: https://localhost:8765' -H 'Content-Type: application/json' -d '{\"option\":\"drop\",\"comment\":\"from the vm\"}' https://localhost:8765/api/decisions/$did/answer" 2>/dev/null)
sout=$(as_demo "panescope decide show $did"); src=$?
echo "$sout"
open2=$(as_demo 'panescope decide list --open' 2>/dev/null | grep -c "^$did ")
[ "$prc" = 0 ] && [[ "$did" =~ ^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$ ]] && [ "$open1" = 1 ] && [ "$c" = 200 ] && [ "$src" = 0 ] \
  && grep -q '^answer: drop (Drop it) by cert:laptop at ' <<<"$sout" && grep -qx 'comment: from the vm' <<<"$sout" && [ "$open2" = 0 ] \
  && ok "decision page: panescope decide post $did, answered through the API as cert:laptop, decide show exit 0 with the answer" \
  || bad "decision page: post exit $prc id [$did], open before $open1, answer POST $c, show exit $src, open after $open2"

step "VS Code from the package: panescope code install, the licence answered on standard input"
# A "no" first: it stops before any download and leaves nothing; then a "yes" installs from Microsoft's update
# service (the guest's own network). check_standalone.py opens /code/ on a project afterwards.
nout=$(as_demo 'printf "no\n" | panescope code install; echo "exit $?"; ls -A ~/.local/opt/panescope-code ~/.config/systemd/user/panescope-code.service 2>&1')
grep -qx 'exit 1' <<<"$nout" && grep -qF 'Not accepted' <<<"$nout" && [ "$(grep -c 'No such file or directory$' <<<"$nout")" = 2 ] \
  && ok "code install, licence answered no: exit 1, nothing downloaded or written" \
  || bad "code install, licence answered no: [$(tr '\n' ' ' <<<"$nout")]"
echo '$ printf "yes\n" | panescope code install'
cout=$(as_demo 'printf "yes\n" | panescope code install'); rc=$?
echo "$cout"
cu=$(as_demo 'readlink ~/.local/opt/panescope-code/current; stat -c "%F %a" ~/.local/opt/panescope-code/current/code; head -1 ~/.config/systemd/user/panescope-code.service; grep -c "^RuntimeDirectoryMode=0700$" ~/.config/systemd/user/panescope-code.service; systemctl --user is-enabled panescope-code.service' 2>&1)
echo "$cu"
[ "$rc" = 0 ] && grep -Eqx 'code-[0-9a-f]{40}' <<<"$cu" && grep -qx 'regular file 755' <<<"$cu" \
  && grep -qxF '# Written by `panescope code install`; running it again replaces this file.' <<<"$cu" \
  && grep -qx 1 <<<"$cu" && ! grep -qx enabled <<<"$cu" \
  && ok "code install: exit 0, current -> $(grep -Eo 'code-[0-9a-f]{12}' <<<"$cu" | head -1)…, the marked unit (0700 runtime folder), not enabled" \
  || bad "code install: exit $rc [$(tr '\n' ' ' <<<"$cu")]"

step "standalone in headless Chrome with the device .p12 (via the guest's SOCKS relay)"
as_demo 'tmux new-session -d -s demo -c ~/Projects/webapp -x 160 -y 40 && tmux send-keys -t demo "echo hello from the test vm; ls" Enter'
as_root 'systemd-run -q --unit=harness-socks5 -p StandardOutput=file:/run/socks5.log python3 /opt/harness/socks5.py'
sleep 1
# Preflight: through the relay, https://localhost:8765 answers 200 to this CA's device
# certificate (the host's port 8765 would fail the handshake), so Chrome reaches the guest.
c=$(curl -s -o /dev/null -w '%{http_code}' -m 5 --socks5-hostname "127.0.0.1:$SOCKS" --cacert "$work/ca.crt" \
    --cert "$work/cert.pem" --key "$work/key.pem" https://localhost:8765/api/health)
if [ "$c" = 200 ]; then
  ok "relay preflight (standalone): 200 from the guest's panel"
  PANESCOPE_TEST_VM_WORK="$work" python3 "$here/check_standalone.py" "$out" 9>&- | tee "$work/standalone.log"
  rc=${PIPESTATUS[0]}
  for l in "views with" "whoami" "expiry banner" "without a certificate" "VS Code from the package" "new-session dialog" "before revoke" "after revoke: next" "after revoke: websockets" "GiB download in flight" "the download failed" "revoked .p12"; do
    m=$(grep -m1 -F "$l" "$work/standalone.log" | cut -c6-)
    case "$(grep -m1 -F "$l" "$work/standalone.log" | cut -c1-2)" in
      ok) ok "standalone: $m" ;; *) bad "standalone: ${m:-$l (no line)}" ;;
    esac
  done
  [ "$rc" = 0 ] || bad "check_standalone.py exit $rc"
else
  bad "relay preflight (standalone): $c (check_standalone.py not run)"
fi

step "switch to proxy mode (P37: mode = \"proxy\", http origin) for the proxy run"
as_demo "sed -i -e 's/^mode = \"standalone\"/mode = \"proxy\"/' -e 's|^origin = .*|origin = \"http://127.0.0.1:8765\"|' ~/.config/panescope/panescope.toml && systemctl --user restart panescope"
as_demo 'grep -E "^(mode|origin) =" ~/.config/panescope/panescope.toml'

step "health on loopback with and without the secret"
if wait_health 30; then ok "/api/health with X-Panescope-Secret: 200"; else bad "/api/health with the secret: $(health with)"; fi
c=$(health without); [ "$c" = 401 ] && ok "/api/health without the secret: 401" || bad "/api/health without the secret: $c"

step "the Playwright view pass over every view (via the guest's SOCKS relay)"
( umask 077; as_demo 'cat ~/.config/panescope/secret' > "$work/secret" )
# Preflight: through the relay, the guest's panel answers 200 to the guest's secret (the
# host's panel would answer 401), so Chrome is pointed at the right machine.
c=$(printf 'X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n' "$(cat "$work/secret")" | curl -s -o /dev/null -w '%{http_code}' -m 5 \
    --socks5 "127.0.0.1:$SOCKS" -H @- http://127.0.0.1:8765/api/health)
if [ "$c" = 200 ]; then
  ok "relay preflight: 200 from the guest's panel"
  PANESCOPE_TEST_VM_WORK="$work" python3 "$here/check.py" "$out" 9>&- | tee "$work/check.log"
  rc=${PIPESTATUS[0]}
  n=$(as_root 'cat /run/socks5.log' | grep -c '^relay ')
  [ "$rc" = 0 ] && ok "check.py over $(grep -c . "$work/check.log") view loads, no overflow or page error ($n relayed connections in both runs)" \
    || bad "check.py exit $rc"
else
  bad "relay preflight: $c (check.py not run)"
fi

step "panescope doctor (proxy)"
as_demo 'panescope doctor'; rc=$?
[ "$rc" = 0 ] && ok "panescope doctor (proxy): exit 0" || bad "panescope doctor (proxy): exit $rc"

step "an old Word file without the converters' sandbox or LibreOffice: \"missing\", never a plain run"
# The base has neither bubblewrap nor LibreOffice: the route must name what is missing and run nothing.
as_demo 'printf "\320\317\021\340 not really a document" > ~/Projects/old.doc'
cv=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -w " %{http_code}" -m 20 -H @- "http://127.0.0.1:8765/api/files/convert?path=old.doc"' 2>/dev/null)
inst=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -m 20 -H @- "http://127.0.0.1:8765/api/instance?recheck=1"' 2>/dev/null)
na=$(python3 -c 'import json,sys; f=json.loads(sys.argv[1])["features"]; print(f["bwrap"]["ok"], f["libreoffice"]["ok"])' "$inst" 2>/dev/null)
case "$cv" in
  *'"why":"missing"'*' 503') ok "convert without the sandbox: 503 missing (${cv:0:120}); instance bwrap/libreoffice ok: $na" ;;
  *) bad "convert without the sandbox: $cv (instance: $na)" ;;
esac
# -x matches the whole process name (soffice is a shell script; soffice.bin is LibreOffice itself), so
# the shell that runs pgrep can never match itself.
as_demo 'pgrep -u demo -x "soffice|soffice\.bin|oosplash|bwrap|systemd-run" >/dev/null' && bad "a converter process runs in the guest" || ok "no converter process in the guest"
as_demo 'rm -f ~/Projects/old.doc'

step "a PDF without the sandbox: \"missing\", never a plain run of poppler"
# The base has no bubblewrap (poppler may or may not be there): both PDF routes name what is missing.
as_demo 'printf "%%PDF-1.7 not really a document" > ~/Projects/paper.pdf'
pi=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -w " %{http_code}" -m 20 -H @- "http://127.0.0.1:8765/api/files/pdf?path=paper.pdf"' 2>/dev/null)
pp=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -w " %{http_code}" -m 20 -H @- "http://127.0.0.1:8765/api/files/pdf/page?path=paper.pdf&page=1&size=800"' 2>/dev/null)
inst=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -m 20 -H @- "http://127.0.0.1:8765/api/instance?recheck=1"' 2>/dev/null)
np=$(python3 -c 'import json,sys; f=json.loads(sys.argv[1])["features"]; print(f["bwrap"]["ok"], f["poppler"]["ok"], f["poppler"].get("detail", ""))' "$inst" 2>/dev/null)
case "$pi|$pp" in
  *'"why":"missing"'*' 503|'*'"why":"missing"'*' 503') ok "PDF without the sandbox: 503 missing on both routes (${pi:0:110}); instance bwrap/poppler: $np" ;;
  *) bad "PDF without the sandbox: $pi | $pp (instance: $np)" ;;
esac
as_demo 'pgrep -u demo -x "pdftoppm|pdfinfo|bwrap|systemd-run" >/dev/null' && bad "a poppler process runs in the guest" || ok "no poppler process in the guest"
as_demo 'rm -f ~/Projects/paper.pdf'

step "a video the browser cannot play, without the sandbox: \"missing\", never a plain run of ffmpeg"
# The base has no bubblewrap (ffmpeg may or may not be there): both video routes name what is missing.
# The stream belongs to a signed-in user (it refuses an unnamed caller first), so it names one.
as_demo 'printf "not really a film" > ~/Projects/film.mkv'
vi_=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -w " %{http_code}" -m 20 -H @- "http://127.0.0.1:8765/api/files/video?path=film.mkv&start=0&can=h264,aac"' 2>/dev/null)
vs=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -w " %{http_code}" -m 20 -H @- -H "X-Auth-Email: demo@example.test" "http://127.0.0.1:8765/api/files/video/stream?path=film.mkv&id=vmcheck01&start=0&can=h264,aac"' 2>/dev/null)
inst=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -m 20 -H @- "http://127.0.0.1:8765/api/instance?recheck=1"' 2>/dev/null)
nv=$(python3 -c 'import json,sys; f=json.loads(sys.argv[1])["features"]; print(f["bwrap"]["ok"], f["ffmpeg"]["ok"], f["ffmpeg"].get("detail") or f["ffmpeg"].get("note", ""))' "$inst" 2>/dev/null)
case "$vi_|$vs" in
  *'"why":"missing"'*' 503|'*'"why":"missing"'*' 503') ok "video without the sandbox: 503 missing on both routes (${vi_:0:110}); instance bwrap/ffmpeg: $nv" ;;
  *) bad "video without the sandbox: $vi_ | $vs (instance: $nv)" ;;
esac
as_demo 'pgrep -u demo -x "ffmpeg|ffprobe|bwrap|systemd-run" >/dev/null' && bad "an ffmpeg process runs in the guest" || ok "no ffmpeg process in the guest"
as_demo 'rm -f ~/Projects/film.mkv'

step "a drive that really hangs: a hard NFS mount over loopback, its server stopped and started again; the scan queue and the slow-drive lane meanwhile"
# nfs_guest.sh runs as root in the guest; its full output is kept in OUT_DIR. The queue part runs only
# when the hang proved real, and the drive is unmounted again before the reboot below.
vssh debian 'sudo install -D -m 755 /dev/stdin /opt/harness/nfs_guest.sh' < "$here/nfs_guest.sh"
as_root 'timeout -s KILL 2400 bash /opt/harness/nfs_guest.sh check' 2>&1 | tee "$out/nfs.log"
n=0
while IFS= read -r l; do
  case "$l" in "ok "*) ok "${l#ok }"; n=$((n+1)) ;; "bad "*) bad "${l#bad }"; n=$((n+1)) ;; esac
done < "$out/nfs.log"
[ "$n" -gt 0 ] || bad "nfs: nfs_guest.sh printed no result"

step "the memory helper: installed the documented way, the cache cleared, busy, too soon, the refusals, the removal"
# memory_guest.sh runs as root in the guest (root is ours only here); its full output is kept in OUT_DIR.
vssh debian 'sudo install -D -m 755 /dev/stdin /opt/harness/memory_guest.sh' < "$here/memory_guest.sh"
as_root 'bash /opt/harness/memory_guest.sh' 2>&1 | tee "$out/memory.log"
n=0
while IFS= read -r l; do
  case "$l" in "ok "*) ok "memory: ${l#ok }"; n=$((n+1)) ;; "bad "*) bad "memory: ${l#bad }"; n=$((n+1)) ;; esac
done < "$out/memory.log"
[ "$n" -gt 0 ] || bad "memory: memory_guest.sh printed no result"

step "systemctl --user restart panescope keeps a tmux server the panel started (P54)"
# demo's server came from ssh (the session above), which would hide the fault: end it on demo's own socket,
# let the panel start a new one through POST /api/sessions, then restart the unit.
as_demo 'tmux kill-server 2>/dev/null; tmux has-session 2>/dev/null' && bad "tmux kill-server: a server still answers"
c=$(as_demo 'printf "X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n" "$(cat ~/.config/panescope/secret)" | curl -s -o ~/.restart-check.json -w "%{http_code}" -m 10 -H @- -H "Origin: http://127.0.0.1:8765" -H "X-Auth-Email: demo@example.test" -H "Content-Type: application/json" -d "{\"name\":\"restart-check\"}" http://127.0.0.1:8765/api/sessions' 2>/dev/null)
spid=$(as_demo 'tmux display-message -p -t restart-check "#{pid}"' 2>/dev/null)
cg1=$(as_demo "cat /proc/$spid/cgroup" 2>/dev/null)
ucg=$(as_demo 'systemctl --user show -p ControlGroup --value panescope.service')
[ "$c" = 201 ] || echo "POST body: $(as_demo 'cat ~/.restart-check.json')"
echo "POST /api/sessions: $c; tmux server pid ${spid:-none}; /proc/$spid/cgroup before: $cg1; unit cgroup: $ucg"
# Outside means not the unit's cgroup and not below it (a sub-cgroup of the unit dies with it too).
inside=yes
[ -n "$ucg" ] && [ -n "$cg1" ] && case "${cg1#0::}/" in "${ucg%/}"/*) ;; *) inside=no ;; esac
[ "$c" = 201 ] && [ -n "$spid" ] && [ "$inside" = no ] \
  && ok "the panel started the tmux server (pid $spid) outside the unit's cgroup: ${cg1#0::}" \
  || bad "panel-started tmux server: POST $c, pid ${spid:-none}, cgroup [${cg1:-none}], unit $ucg"
before=$(as_demo 'systemctl --user show -p MainPID --value panescope.service')
as_demo 'systemctl --user restart panescope'
after=$(as_demo 'systemctl --user show -p MainPID --value panescope.service')
if [ "$before" != "$after" ] && wait_health 30; then ok "restart: MainPID $before -> $after, health 200"
else bad "restart: MainPID $before -> $after, health $(health with)"; fi
cg2=$(as_demo "cat /proc/$spid/cgroup" 2>/dev/null)
echo "/proc/$spid/cgroup after: ${cg2:-gone}"
# The same server: the session answers, from the same pid, in the same cgroup as before the restart.
spid2=$(as_demo 'tmux display-message -p -t restart-check "#{pid}"' 2>/dev/null)
[ -n "$spid" ] && [ "$spid2" = "$spid" ] && [ -n "$cg2" ] && [ "$cg2" = "$cg1" ] \
  && ok "after the restart: session restart-check on the same server (pid $spid), same cgroup ${cg2#0::}" \
  || bad "after the restart: session restart-check on server pid ${spid2:-none} (before $spid), cgroup [${cg2:-gone}] (before [$cg1])"

step "VM reboot (the unit comes back through linger)"
as_root 'systemctl reboot' >/dev/null 2>&1; ssh_close
sleep 5
boot2=""
for _ in $(seq 1 120); do
  boot2=$(vssh debian 'cat /proc/sys/kernel/random/boot_id' 2>/dev/null) && [ -n "$boot2" ] && [ "$boot2" != "$boot1" ] && break
  sleep 1
done
state=$(boot)
if [ -n "$boot2" ] && [ "$boot2" != "$boot1" ] && wait_health 60; then
  ok "after VM reboot (boot $boot2): system $state, $(as_demo 'systemctl --user is-enabled panescope') + $(as_demo 'systemctl --user is-active panescope'), health 200"
else bad "after VM reboot: boot ${boot2:-none}, system $state, health $(health with)"; fi

step "panescope service uninstall"
as_demo 'panescope service uninstall'
left=$(as_demo 'ls ~/.config/systemd/user/panescope.service 2>/dev/null; systemctl --user list-unit-files panescope.service --no-legend')
c=$(health with)
[ -z "$left" ] && [ "$c" = 000 ] && ok "uninstall: no unit file, no unit, nothing on :8765" \
  || bad "uninstall: left=[$left] health=$c"
as_demo 'panescope service status'

if [ "$keep" != --keep ]; then
  step "teardown: the VM, its overlay and .work/"
  [ "$fail" = 0 ] || save_serial
  teardown; trap - EXIT
  q=$(pgrep -u "$USER" -af "qemu-system.*guest=$DOM" || true)
  d=$(virsh list --all --name | grep -x "$DOM" || true)
  p=$(ss -Hltn "( sport = :$SSH_PORT or sport = :$SOCKS )" || true)
  [ -z "$q$d$p" ] && [ ! -e "$run_dir" ] && ok "teardown of $DOM: no qemu process, no session domain, nothing on :$SSH_PORT or :$SOCKS, overlay gone" \
    || bad "teardown left: qemu=[$q] domain=[$d] ports=[$p]"
fi

echo; echo "== summary $DOM ($(basename "$wheel"), screenshots in $out, $(( $(date +%s) - t0 )) s from boot)"
printf '%s\n' "${results[@]}"
echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
