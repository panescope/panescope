#!/usr/bin/env bash
# Two machines in two test VMs: a hub and a member, installed from the wheel the way a user would,
# joined with one invite, checked in headless Chrome at the hub's address (README.md, "Two machines").
#   deploy/test-vm/two.sh OUT_DIR [--keep]
# The two guests share a wire of their own (a second network card on each, qemu's socket netdev:
# 192.168.77.1 is the hub, 192.168.77.2 the member, hub.test names the hub in both /etc/hosts); the
# member reaches the hub over that wire only, and the browser reaches the hub through the hub's relay.
# Both VMs are runs of this cache (run.sh list and run.sh stop see them); each has its own name.
set -uo pipefail
c=${PANESCOPE_TEST_VM_CACHE:-$HOME/.cache/panescope-test-vm}
PANESCOPE_TEST_VM_CACHE=$(realpath -ms -- "$c") || { echo "test-vm: the cache path $c cannot be resolved" >&2; exit 1; }
export PANESCOPE_TEST_VM_CACHE
. "$(dirname "$0")/lib.sh"
check_cm_path
TMUX_SRC="$HOME/.local/opt/tmux-3.8"
case "${1:-}" in ""|-*) echo "usage: $0 OUT_DIR [--keep]" >&2; exit 2 ;; esac
need_kvm "$0" "$@"
stop_traps
out=$(mkdir -p "$1" && cd "$1" && pwd); keep=${2:-}
HUB_IP=192.168.77.1 MEM_IP=192.168.77.2 ORIGIN=https://hub.test:8765 MACHINE=lab NEWV=0.2.0
HUB="" MEM="" hub_own="" mem_own="" hub_dom="" mem_dom="" pass=0 fail=0 results=()
ok()  { pass=$((pass+1)); results+=("PASS  $1"); echo "PASS  $1"; }
bad() { fail=$((fail+1)); results+=("FAIL  $1"); echo "FAIL  $1"; }
step() { echo; echo "== $*"; }
# One of the two VMs, as run.sh tears its own down: only a run directory this run made, and the domain
# only when this run created it; the serial log is kept in OUT_DIR first when the run failed.
down() {  # NAME OWNED CREATED ROLE
  [ -n "$1" ] && [ -n "$2" ] || return 0
  use_run "$1"; skip_dom=1; [ -n "$3" ] && skip_dom=""
  [ "$fail" = 0 ] || { [ -e "$run_dir/serial.log" ] && cp "$run_dir/serial.log" "$out/serial-$4.log"; }
  teardown
}
finish() {
  local rc=$?
  hold_signals
  pkill -TERM -P $$ 2>/dev/null
  [ "$rc" = 0 ] && [ "$fail" = 0 ] || fail=$((fail+1))
  [ "$keep" = --keep ] && return 0
  down "$MEM" "$mem_own" "$mem_dom" member; down "$HUB" "$hub_own" "$hub_dom" hub
}
trap finish EXIT
shopt -s nullglob; wheels=("$repo"/dist/panescope-*-py3-none-any.whl); shopt -u nullglob
[ ${#wheels[@]} -eq 1 ] || die "need exactly one dist/panescope-*.whl (run bin/build-wheel)"
wheel=${wheels[0]}; whl=$(basename "$wheel")
for c in virsh qemu-img xorriso curl unzip ssh ssh-keygen flock ss sg sha256sum python3; do
  command -v "$c" >/dev/null || die "needs $c on PATH (deploy/test-vm/README.md, what the host needs)"
done
[ -x "$TMUX_SRC/bin/tmux" ] || die "needs the tmux 3.8 build in $TMUX_SRC"
[ -x /usr/bin/google-chrome ] || die "needs Google Chrome at /usr/bin/google-chrome"
python3 -c 'import playwright' 2>/dev/null || die "needs python3 with Playwright (pip install playwright)"
bh=$(unzip -p "$wheel" panescope/_build.py 2>/dev/null | sed -n "s/^GIT_HASH = '\([0-9a-f]*\)\(+dirty\)\?'$/\1/p")
gh=${bh:0:12}
[ -n "$gh" ] || gh=$(git -C "$repo" rev-parse --short=12 HEAD 2>/dev/null)
[ -n "$gh" ] || gh=$(sha256sum "$wheel" | cut -c1-12)
[[ $gh =~ ^[0-9a-f]{12}$ ]] || die "no 12-hex id for the VM names (got '$gh')"
"$here/prepare.sh" || die "prepare.sh failed"
# The two names: the same build, start times one second apart (the hub's is the earlier).
t=$(date -u +%s)
HUB=$PREFIX$gh-$(date -u -d "@$t" +%Y%m%dT%H%M%SZ); MEM=$PREFIX$gh-$(date -u -d "@$((t+1))" +%Y%m%dT%H%M%SZ)
mkdir -p "$CACHE/runs"; chmod 700 "$CACHE"
claim() {  # NAME FD: refuse a name in use (exit 75), else take its lock on FD and make its run directory
  use_run "$1"
  { dom_exists "$DOM" || [ -e "$run_dir" ]; } && { echo "test-vm: $DOM exists already; not started" >&2; exit 75; }
  eval "exec $2>>\"\$run_lock\""; flock -n "$2" || { echo "test-vm: $DOM is in progress; not started" >&2; exit 75; }
  mkdir "$run_dir" 2>/dev/null || { echo "test-vm: $run_dir exists; not started" >&2; exit 75; }
  mkdir -p "$work"; chmod 700 "$work"
}
claim "$HUB" 9; hub_own=1
claim "$MEM" 7; mem_own=1   # fd 7: the lock lib.sh's virsh and vssh close, like 9 and 8
echo "test-vm: hub $HUB, member $MEM ($whl, commit ${bh:-$gh})"

as() {  # VM USER CMD
  use_run "$1"
  if [ "$2" = root ]; then vssh debian "sudo bash -c $(printf '%q' "$3")"; else vssh "$2" "$3"; fi
}
hub()  { as "$HUB" demo "$1"; }
mem()  { as "$MEM" demo "$1"; }   # its unit allows 5 starts in 120 s: the run's later restarts reset-failed first
hubr() { as "$HUB" root "$1"; }
memr() { as "$MEM" root "$1"; }
# The hub's API inside the hub guest, with its device certificate (curl verifies the server certificate).
CA=/home/demo/.config/panescope/ca
hub_api() {  # PATH [curl args]: the body, then the status on its own line
  local p=$1; shift
  hub "curl -s -w '\n%{http_code}' -m 10 --cacert $CA/ca.crt --cert $CA/devices/laptop/cert.pem --key $CA/devices/laptop/key.pem $* $ORIGIN$p" 2>/dev/null
}
lab_state() {  # online|offline|absent, from the hub's GET /api/machines
  hub_api /api/machines | head -n -1 | python3 -c 'import json,sys
ms=[m for m in json.load(sys.stdin)["machines"] if m["name"]==sys.argv[1] and not m["self"]]
print("absent" if not ms else "online" if ms[0]["online"] else "offline")' "$MACHINE" 2>/dev/null
}
wait_lab() {  # STATE SECONDS
  for _ in $(seq 1 "$2"); do [ "$(lab_state)" = "$1" ] && return 0; sleep 1; done; return 1
}
member_log() {  # on a failure: what the member's service said, and its member state
  memr "journalctl --no-pager --since '-3min' -o short-precise | grep -E 'member|panescope' | tail -25"
  mem 'systemctl --user is-active panescope; ls -l ~/.local/state/panescope/member; cat ~/.local/state/panescope/member/status.json'
}
no_join() {  # true only when the member holds no join: `test -e` said 1. An ssh failure (255) is never "no join".
  local rc; mem 'test -e ~/.local/state/panescope/member/hub.json'; rc=$?
  [ "$rc" = 1 ] && return 0
  [ "$rc" = 0 ] || echo "(the member's join could not be looked at: exit $rc)" >&2
  return 1
}

step "two VMs from fresh overlays of the prepared base, on a wire of their own"
need_libvirtd_kvm
exec 8>>"$PORTS_LOCK"; flock 8 || die "could not take $PORTS_LOCK"
use_run "$HUB"; pick_ports
used=" $(ss -Hltn | awk '{n=split($4,a,":"); print a[n]}' | tr '\n' ' ') $(cat "$CACHE"/runs/*/ports 2>/dev/null | cut -d= -f2 | tr '\n' ' ') "
WIRE=""; for p in $(seq "$PORT_FIRST" "$PORT_LAST"); do [ "$p" != 8765 ] && [[ $used != *" $p "* ]] && { WIRE=$p; break; }; done
[ -n "$WIRE" ] || die "no free port for the wire in $PORT_FIRST-$PORT_LAST"
echo "wire=$WIRE" >> "$run_dir/ports"   # pick_ports of other runs skips every value recorded here
use_run "$MEM"; pick_ports
wire_xml() {  # MODE MAC: the second network card, the hub listening on the host's 127.0.0.1:WIRE, the member connecting
  sed "s|^  </qemu:commandline>|    <qemu:arg value='-netdev'/>\n    <qemu:arg value='socket,id=n1,$1=127.0.0.1:$WIRE'/>\n    <qemu:arg value='-device'/>\n    <qemu:arg value='virtio-net-pci,netdev=n1,mac=$2'/>\n  </qemu:commandline>|"
}
t0=$(date +%s)
for r in hub mem; do
  if [ $r = hub ]; then use_run "$HUB"; mode=listen mac=52:54:00:77:00:01; else use_run "$MEM"; mode=connect mac=52:54:00:77:00:02; fi
  qemu-img create -q -f qcow2 -F qcow2 -b "$BASE" "$run_dir/overlay.qcow2" 9>&- 8>&- 7>&- || die "qemu-img create failed"
  domain_xml "$DOM" "$run_dir/overlay.qcow2" "$run_dir/serial.log" | wire_xml $mode $mac > "$run_dir/domain.xml"
  # The member has more memory and one more processor than the hub: neither card can pass for the other.
  [ $r = hub ] || sed -i "s|>2048</memory>|>2560</memory>|; s|<vcpu>2</vcpu>|<vcpu>3</vcpu>|" "$run_dir/domain.xml"
  grep -q "netdev=n1,mac=$mac" "$run_dir/domain.xml" || die "the wire is not in $run_dir/domain.xml"
  if [ $r = hub ]; then hub_dom=1; else mem_dom=1; fi
  virsh create "$run_dir/domain.xml" >/dev/null || die "virsh create $DOM failed"
  echo "test-vm: $DOM: ssh 127.0.0.1:$SSH_PORT, relay 127.0.0.1:$SOCKS"
done
exec 8>&-
for n in "$HUB" "$MEM"; do use_run "$n"; wait_ssh 180 || die "no ssh from $n within 180 s"; done
# Each guest: its name, hub.test in /etc/hosts (the stand-in for DNS), its address on the wire.
guest_net() {  # VM HOSTNAME IP MAC
  as "$1" root "hostnamectl set-hostname $2 && echo '127.0.1.1 $2' >> /etc/hosts && echo '$HUB_IP hub.test' >> /etc/hosts
    i=\$(ip -o link | grep -i '$4' | cut -d: -f2 | tr -d ' '); [ -n \"\$i\" ] && ip addr add $3/24 dev \$i && ip link set \$i up
    timeout 120 systemctl is-system-running --wait >/dev/null; systemctl is-active -q user@\$(id -u demo).service"
}
guest_net "$HUB" hub-vm "$HUB_IP" 52:54:00:77:00:01 && guest_net "$MEM" lab-vm "$MEM_IP" 52:54:00:77:00:02 \
  && ok "two guests up (ssh after $(( $(date +%s) - t0 )) s): hub-vm $HUB_IP, lab-vm $MEM_IP, demo's user manager on both" \
  || bad "guest setup (name, /etc/hosts, the wire's address, demo's user manager)"
for _ in $(seq 1 20); do memr "ping -c1 -W1 $HUB_IP" >/dev/null 2>&1 && break; sleep 1; done
memr "ping -c1 -W1 $HUB_IP" >/dev/null 2>&1 && ok "the member reaches the hub over the wire (ping hub.test)" || bad "no ping from the member to $HUB_IP"
echo "guest Python: $(hubr 'ls /usr/bin/python3.[0-9]* | xargs -n1 basename | tr "\n" " "')(the base offers no 3.14)"

step "copy in and install on both, as demo: pipx install, panescope init, panescope service install"
newdir="$work/new"; mkdir -p "$newdir"
neww=$(python3 "$here/wheel_version.py" "$wheel" "$newdir" "$NEWV") || die "wheel_version.py failed"
stage="$work/stage"; T="$stage/.local/opt/tmux-3.8"
mkdir -p "$T/bin" "$T/lib" "$T/share" "$stage/.local/bin" "$stage/Projects/webapp"
cp "$TMUX_SRC/bin/tmux" "$T/bin/"; cp -L "$TMUX_SRC"/lib/libtinfow.so.6 "$TMUX_SRC"/lib/libevent_core-2.1.so.7 "$T/lib/"
cp -r "$TMUX_SRC/share/terminfo" "$T/share/"; cp "$wheel" "$stage/"
printf '# webapp\n' > "$stage/Projects/webapp/README.md"
tar -C "$stage" -cf - . | hub 'tar -xf - -C ~' || bad "copy into the hub"
mkdir -p "$stage/Projects/labonly"; cp "$neww" "$stage/"
printf 'only on the member\n' > "$stage/Projects/labonly/only-on-lab.md"
tar -C "$stage" -cf - . | mem 'tar -xf - -C ~' || bad "copy into the member"
rm -rf "$stage"
mem 'truncate -s 4G ~/Projects/labonly/big.bin; fallocate -l 1G ~/filler'   # the filler: another disk number than the hub's
use_run "$HUB"; vssh debian 'sudo install -D -m 644 /dev/stdin /opt/harness/socks5.py' < "$here/socks5.py"
echo "\$ pipx install ./$whl && panescope init --address hub.test && panescope service install    # the hub"
hub "ln -sf ~/.local/opt/tmux-3.8/bin/tmux ~/.local/bin/tmux && pipx install ./$whl && panescope init --address hub.test && panescope service install" \
  && ok "hub: pipx install + panescope init --address hub.test + panescope service install" || bad "hub: the install"
echo "\$ pipx install ./$whl && panescope init && panescope service install    # the member"
mem "ln -sf ~/.local/opt/tmux-3.8/bin/tmux ~/.local/bin/tmux && pipx install ./$whl && panescope init && panescope service install" \
  && ok "member: pipx install + panescope init + panescope service install" || bad "member: the install"
hub 'grep -E "^(bind|origin) =" ~/.config/panescope/panescope.toml'
# The relay takes hub.test:8765 too and connects to the hub's own address (it binds that, not loopback).
hubr "systemd-run -q --unit=harness-socks5 -p StandardOutput=file:/run/socks5.log python3 /opt/harness/socks5.py --name hub.test --target $HUB_IP"

step "the hub: [hub] enabled = true, phone pushes to a stand-in for ntfy in this guest, a restart, a device certificate"
use_run "$HUB"; vssh debian 'sudo install -D -m 644 /dev/stdin /opt/harness/fake_net.py' < "$here/fake_net.py"
hubr "systemd-run -q --unit=fake-ntfy python3 /opt/harness/fake_net.py ntfy 2586 /run/fake-ntfy.log"
hub 'umask 077; echo two-vm-test-topic > ~/.config/panescope/ntfy-topic'
hubadd='\n[hub]\nenabled = true\n\n[notify]\nntfy_server = "http://127.0.0.1:2586"\nntfy_topic_file = "/home/demo/.config/panescope/ntfy-topic"\n'
echo "\$ printf '$hubadd' >> ~/.config/panescope/panescope.toml && systemctl --user restart panescope"
hub "printf '$hubadd' >> ~/.config/panescope/panescope.toml && systemctl --user restart panescope"
newout=$(hub 'panescope cert new laptop'); pw=$(sed -n 's/^ *password: *\([^ ]*\).*/\1/p' <<<"$newout")
use_run "$HUB"
( umask 077; printf '%s\n' "$pw" > "$work/p12pass"
  for f in ca.crt devices/laptop/laptop.p12; do vssh demo "cat $CA/$f" > "$work/$(basename "$f")"; done )
for _ in $(seq 1 30); do [ "$(hub_api /api/health | tail -1)" = 200 ] && break; sleep 1; done
ms=$(hub_api /api/machines)
[ "$(tail -1 <<<"$ms")" = 200 ] && grep -q '"hub":true' <<<"$ms" && [ -s "$work/laptop.p12" ] \
  && ok "hub: $ORIGIN answers with the device certificate, GET /api/machines says hub, no machine yet" \
  || bad "hub: /api/machines [$(tr '\n' ' ' <<<"$ms")]"

step "the join: one invite on the hub, one command on the member, nothing else (no config edit, no restart)"
mem 'tmux new-session -d -s on-lab -c ~/Projects/labonly -x 160 -y 40'
for _ in $(seq 1 30); do mem 'curl -s -o /dev/null -m 2 -k https://localhost:8765/api/health' && break; sleep 1; done
before=$(memr "ss -Hltnu | awk '{print \$1, \$5}' | sort")
mpid() { mem 'systemctl --user show -p MainPID --value panescope'; }
ms_since() { echo $(( ($(date +%s%N) - $1) / 1000000 )); }
toml0=$(mem 'sha256sum < ~/.config/panescope/panescope.toml'); pid0=$(mpid)
echo "\$ panescope hub invite $MACHINE    # on the hub"
iout=$(hub "panescope hub invite $MACHINE"); echo "$iout"
invite=$(sed -n 's/^ *panescope join \(psi1\.[A-Za-z0-9_-]*\)$/\1/p' <<<"$iout")
echo "\$ panescope join <the invite>    # on the member, and nothing else"
jout=$(mem "panescope join $invite" 2>&1); jrc=$?; tj=$(date +%s%N); echo "$jout"
[ -n "$invite" ] && [ "$jrc" = 0 ] && grep -qx "Joined the hub $ORIGIN as $MACHINE." <<<"$jout" && ! grep -q '\[member\]' <<<"$jout" \
  && ok "join: \`panescope hub invite $MACHINE\` gave one string, \`panescope join\` exit 0: \"$(head -1 <<<"$jout")\" (no lines to paste)" \
  || bad "join: invite [${invite:0:20}], join exit $jrc, printed [$jout]"
if wait_lab online 30; then
  dt=$(ms_since "$tj"); pid1=$(mpid); toml1=$(mem 'sha256sum < ~/.config/panescope/panescope.toml')
  [ "$pid1" = "$pid0" ] && [ "$toml1" = "$toml0" ] \
    && ok "the member's link is up $dt ms after the join, with no restart (the service's pid $pid0 unchanged) and panescope.toml untouched" \
    || bad "the link is up, but the service restarted ($pid0 -> $pid1) or panescope.toml changed"
else bad "the hub lists $MACHINE as $(lab_state) 30 s after the join"; member_log; fi
dl=$(mem 'panescope doctor' | grep '] Member of a hub:'); echo "$dl"
[[ $dl == "[ok  ] Member of a hub: $ORIGIN as $MACHINE;"* ]] && ok "doctor on the member: ${dl:0:150}" || bad "doctor on the member: [$dl]"
memr 'cp -a /home/demo/.local/state/panescope/member /root/member-keys'   # for "the old key is refused" below
after=$(memr "ss -Hltnu | awk '{print \$1, \$5}' | sort")
conn=$(memr "ss -Htnp state established '( dst $HUB_IP )'")
echo "member listening before: $(tr '\n' ' ' <<<"$before")"; echo "member listening after:  $(tr '\n' ' ' <<<"$after")"
echo "member connections to the hub: $conn"
[ -n "$before" ] && [ "$before" = "$after" ] && ok "line 2: the member listens on no new port (the same $(wc -l <<<"$after") sockets before the join and with the link up)" \
  || bad "line 2: listening sockets changed: [$(diff <(echo "$before") <(echo "$after") | tr '\n' ' ')]"
[ "$(grep -c . <<<"$conn")" = 1 ] && grep -q "$HUB_IP:8765 " <<<"$conn" && grep -q 'users:((' <<<"$conn" \
  && ok "line 2: its link is one outbound connection, to $HUB_IP:8765 ($(grep -o 'users:(("[^"]*"' <<<"$conn"))" \
  || bad "line 2: connections to the hub: [$conn]"
hub 'panescope hub list'

step "the hub's console in headless Chrome: lines 1, 4, 7 and the removal (line 3)"
use_run "$HUB"
# Preflight: through the relay, hub.test:8765 is the hub (its server certificate verified against its CA; the
# gate refuses a client without a device certificate), never anything on the host.
c=$(curl -s -o /dev/null -w '%{http_code}' -m 5 --socks5-hostname "127.0.0.1:$SOCKS" --cacert "$work/ca.crt" $ORIGIN/api/health)
[ "$c" = 403 ] && ok "relay preflight: $ORIGIN through the hub's relay, server certificate verified, 403 without a device certificate" \
  || bad "relay preflight: $c"
PANESCOPE_TWO_HUB=$HUB PANESCOPE_TWO_MEMBER=$MEM PANESCOPE_TWO_OLD=$whl PANESCOPE_TWO_NEW=$(basename "$neww") \
  python3 "$here/check_two.py" "$out" --socks "$SOCKS" 9>&- 7>&- | tee "$out/two.log"
rc=${PIPESTATUS[0]}; n=0
while IFS= read -r l; do
  case "$l" in "ok  "*) ok "${l#ok   }"; n=$((n+1)) ;; "BAD "*) bad "${l#BAD  }"; n=$((n+1)) ;; esac
done < "$out/two.log"
[ "$n" -gt 0 ] && [ "$rc" = 0 ] || bad "check_two.py exit $rc, $n result lines"

step "after the removal: the keys, invites used, wrong or expired, the old key refused"
no_join && ok "line 3: the member deleted its keys when the hub removed it" \
  || bad "the member still holds its join after the removal, or its folder could not be looked at"
hub 'panescope hub invite other' >/dev/null   # an open invite, so the join route is open for the refusals below
wrong=$(python3 - "$invite" <<'EOF'
import base64, json, secrets, sys
b = sys.argv[1][5:]; d = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))
d["code"] = secrets.token_urlsafe(32)
print("psi1." + base64.urlsafe_b64encode(json.dumps(d, separators=(",", ":")).encode()).rstrip(b"=").decode())
EOF
)
refusal() {  # WHAT INVITE: the join must fail and store nothing
  local o rc; o=$(mem "panescope join $2" 2>&1); rc=$?
  if [ "$rc" = 1 ] && no_join; then ok "line 3: an invite that $1 is refused: ${o:0:150}"
  else bad "line 3: an invite that $1: join exit $rc, [${o:0:150}]"; fi
}
refusal "was used" "$invite"
refusal "is wrong (another code)" "$wrong"
late=$(hub "panescope hub invite late" | sed -n 's/^ *panescope join \(psi1\.[A-Za-z0-9_-]*\)$/\1/p')
# Expired: the hub guest's clock goes 16 minutes ahead (an invite lasts 15), then back; an invite made after the
# jump keeps the join route open, so the expired one meets the code check, not "no open invite".
hubr 'timedatectl set-ntp false; date -s "+16 minutes" >/dev/null'
hub 'panescope hub invite after-jump' >/dev/null
refusal "has expired (the hub's clock 16 minutes ahead)" "$late"
hubr 'date -s "-16 minutes" >/dev/null; timedatectl set-ntp true'
hub 'for n in other late after-jump; do panescope hub remove $n >/dev/null 2>&1; done'   # expired ones are gone already
# The old keys back, as if the member had been off during the removal: refused at every try, and the link
# client's pause grows (1, 2, 4, 8 s ...); five refusals leave it in a pause of 12 to 16 s.
memr 'rm -rf /home/demo/.local/state/panescope/member && cp -a /root/member-keys /home/demo/.local/state/panescope/member'
since=$(hubr 'date "+%Y-%m-%d %H:%M:%S"')
mem 'systemctl --user reset-failed panescope; systemctl --user restart panescope'
for _ in $(seq 1 60); do
  refused=$(hubr "journalctl --no-pager --since '$since' -o cat" | grep -c 'hub: link from .* refused')
  [ "$refused" -ge 5 ] && break; sleep 1
done
st=$(lab_state); kept=$(memr "ss -Htn state established '( dst $HUB_IP )'" | grep -c .)
[ "$refused" -ge 5 ] && [ "$st" = absent ] \
  && ok "line 3: the old key, put back on the member, is refused ($refused 'link from … refused' lines in the hub's journal; $MACHINE absent from the list; $kept connections held now)" \
  || { bad "line 3: the old key: $refused refusals in the hub's journal, $MACHINE $st"; member_log; }

step "leave and join again while the link client waits out its pause: online at once, no restart"
fresh=$(hub "panescope hub invite $MACHINE" | sed -n 's/^ *panescope join \(psi1\.[A-Za-z0-9_-]*\)$/\1/p')
pid0=$(mpid)
echo "\$ panescope leave && panescope join <a new invite>    # on the member"
jout=$(mem "panescope leave >/dev/null && panescope join $fresh" 2>&1); jrc=$?; tj=$(date +%s%N)
if [ "$jrc" = 0 ] && wait_lab online 30; then
  dt=$(ms_since "$tj"); pid1=$(mpid)
  [ "$dt" -lt 6000 ] && [ "$pid1" = "$pid0" ] \
    && ok "a new join cuts the pause short: online $dt ms after \`panescope join\` (the pause it was in: 12 to 16 s), the service's pid $pid0 unchanged" \
    || bad "a new join: online after $dt ms (must be under 6000), service pid $pid0 -> $pid1"
else bad "a new invite: join exit $jrc [$jout], $MACHINE $(lab_state)"; member_log; fi

step "the pin: [member] hub names another hub"
echo "\$ printf '\n[member]\nhub = \"https://other.test:8765\"\n' >> ~/.config/panescope/panescope.toml && systemctl --user restart panescope"
mem "printf '\n[member]\nhub = \"https://other.test:8765\"\n' >> ~/.config/panescope/panescope.toml && systemctl --user reset-failed panescope && systemctl --user restart panescope"
wait_lab offline 30; st=$(lab_state)
for _ in $(seq 1 20); do dl=$(mem 'panescope doctor' | grep '] Member of a hub:'); [[ $dl == "[WARN]"* ]] && break; sleep 1; done
echo "$dl"
# doctor reads the file, the state comes from the restarted service: it writes it a second or so after its start.
for _ in $(seq 1 20); do sj=$(mem 'cat ~/.local/state/panescope/member/status.json'); grep -q '"state": "pinned"' <<<"$sj" && break; sleep 1; done
[ "$st" = offline ] && [[ $dl == "[WARN] Member of a hub: [member] hub in panescope.toml is https://other.test:8765, but this machine joined $ORIGIN: no link runs."* ]] \
  && grep -q '"state": "pinned"' <<<"$sj" \
  && ok "pin: with [member] hub naming another hub the member does not link ($MACHINE offline on the hub, the client's state pinned); doctor: ${dl:0:170}" \
  || bad "pin: $MACHINE $st, doctor [$dl], status [$sj]"
pinv=$(hub "panescope hub invite pin" | sed -n 's/^ *panescope join \(psi1\.[A-Za-z0-9_-]*\)$/\1/p')
pj=$(mem "panescope leave >/dev/null && panescope join $pinv" 2>&1); prc=$?
open=$(hub 'panescope hub list' | grep -c 'pin')
[ "$prc" = 1 ] && grep -q "but \[member\] hub in panescope.toml is https://other.test:8765: nothing was sent and the invite still works" <<<"$pj" \
  && no_join \
  && ok "pin: \`panescope join\` with an invite for another hub than the pin is refused and stores nothing: ${pj:0:170}" \
  || bad "pin: join exit $prc [$pj]"
echo "hub list lines naming the pin invite: $open"
hub 'panescope hub remove pin >/dev/null 2>&1'

if [ "$keep" != --keep ]; then
  step "teardown: both VMs, their overlays and run directories"
  [ "$fail" = 0 ] || { for r in hub:"$HUB" member:"$MEM"; do use_run "${r#*:}"; [ -e "$run_dir/serial.log" ] && cp "$run_dir/serial.log" "$out/serial-${r%%:*}.log"; done; }
  use_run "$HUB"; ports="$SSH_PORT $SOCKS $WIRE"; use_run "$MEM"; ports="$ports $SSH_PORT $SOCKS"
  down "$MEM" "$mem_own" "$mem_dom" member; down "$HUB" "$hub_own" "$hub_dom" hub; hub_own="" mem_own=""
  q=$(pgrep -u "$USER" -af "qemu-system.*guest=($HUB|$MEM)" || true)
  d=$(virsh list --all --name | grep -xE "$HUB|$MEM" || true)
  p=""; for x in $ports; do p="$p$(ss -Hltn "sport = :$x")"; done
  [ -z "$q$d$p" ] && [ ! -e "$CACHE/runs/$HUB" ] && [ ! -e "$CACHE/runs/$MEM" ] \
    && ok "teardown: no qemu process, no session domain, nothing on :${ports// /, :}, run directories gone" \
    || bad "teardown left: qemu=[$q] domain=[$d] ports=[$p]"
fi
echo; echo "== summary two machines: hub $HUB, member $MEM ($whl, $(( $(date +%s) - t0 )) s from boot, screenshots in $out)"
printf '%s\n' "${results[@]}"
echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
