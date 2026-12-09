# Shared by prepare.sh, run.sh and ssh.sh (sourced, not run). See README.md.
# Everything runs under the user's own libvirt (qemu:///session), never qemu:///system.
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd); repo=$(cd "$here/../.." && pwd)
CACHE=${PANESCOPE_TEST_VM_CACHE:-$HOME/.cache/panescope-test-vm}
export LIBVIRT_DEFAULT_URI=qemu:///session
die() { echo "test-vm: $*" >&2; exit 1; }

# A run's VM is panescope-test-<commit12 of the wheel>-<UTC second> (run.sh sets it with use_run).
# Runs with different names may run side by side; only a second start under the same name is
# refused. A run's files live in runs/<name>/ of this cache only, and a run or a stop destroys
# only a domain whose run directory is in its own cache. Every name, wherever it comes from (an
# argument, a directory listing, virsh), must match NAME_RE before it is used in a path or a
# virsh call.
PREFIX=panescope-test-
NAME_RE='^panescope-test-[0-9a-f]{12}-[0-9]{8}T[0-9]{6}Z$'
valid_name() { [[ $1 =~ $NAME_RE ]]; }
# The base preparation's guest: one per cache (not under PREFIX), forwards no port.
PREP_DOM=panescope-vmprep-$(printf '%s' "$CACHE" | sha256sum | cut -c1-8)
# Each run takes two free ports in this range on 127.0.0.1 (never 8765, the default port) under one lock
# for the whole host user, held from the pick until qemu listens on them, so two runs starting
# together never get the same port. They are recorded in runs/<name>/ports.
PORTS_LOCK=$HOME/.cache/panescope-test-vm-ports.lock
PORT_FIRST=8793 PORT_LAST=8892
SSH_PORT="" SOCKS="" DOM=""
# The pinned Debian 13 cloud image (cloud.debian.org/images/cloud/trixie/20261103-2651/SHA512SUMS).
IMG_NAME=debian-13-genericcloud-amd64-20261103-2651.qcow2
IMG_URL=https://cloud.debian.org/images/cloud/trixie/20261103-2651/$IMG_NAME
IMG_SHA512=d25999de0770d4cde1be72c299ba3ad94eac7ea8fd4d18f8cc86c69df69337e2e8a91d64465a9bfd8f2a78c566fcbcb0842eacc91c09efdef72d719d9f13b535
BASE="$CACHE/base.qcow2"
STOCK_BASE="$CACHE/base-stock.qcow2"   # prepare.sh --stock, for run.sh clean: no package added, no linger

use_run() {  # use_run NAME: the run's directory (overlay, domain XML, serial log, ports, .work/) and lock
  valid_name "$1" || die "not a test VM name: '$1'"
  DOM=$1; run_dir="$CACHE/runs/$1"; work="$run_dir/.work"; run_lock="$CACHE/runs/$1.lock"
  SSH_PORT="" SOCKS=""
  [ -r "$run_dir/ports" ] && read_ports
  true
}
read_ports() {  # ssh=PORT and relay=PORT lines, digits only (the file is never sourced)
  local k v
  while IFS='=' read -r k v; do
    [[ $v =~ ^[0-9]{4,5}$ ]] || continue
    case $k in ssh) SSH_PORT=$v ;; relay) SOCKS=$v ;; esac
  done < "$run_dir/ports"
}
run_names() {  # the runs of this cache, by their directories; a directory with another name is skipped
  local d n
  for d in "$CACHE"/runs/*/; do
    [ -d "$d" ] || continue
    n=$(basename "$d")
    if valid_name "$n"; then echo "$n"; else echo "test-vm: skipping $d (not a test VM name)" >&2; fi
  done
}
in_progress() {  # the run holds its lock (it is booting or checking, not kept)
  [ -e "$run_lock" ] && ! flock -n "$run_lock" true 9>&- 8>&- 7>&-
}

# Every script runs as a supervised child: under `sg kvm` before the next login (/dev/kvm needs
# the kvm group; no password: the user is a member in /etc/group), else directly. sg forks and dies
# on TERM, so the supervisor forwards TERM, INT and HUP as TERM to the tree below sg (or to the
# script and its tree without sg) and waits until the script's own EXIT trap has torn down what
# it made. A background child of a script ignores SIGINT, so a Ctrl-C reaches the run as TERM.
need_kvm() {
  if [ -n "${PANESCOPE_TEST_VM_INNER:-}" ]; then
    [ -w /dev/kvm ] || die "/dev/kvm is not writable even under sg kvm"
    return 0
  fi
  local child rc; via_sg=""
  if [ -w /dev/kvm ]; then
    PANESCOPE_TEST_VM_INNER=1 "$@" &
  else
    id -nG "$USER" | tr ' ' '\n' | grep -qx kvm || grep -q "^kvm:.*\b$USER\b" /etc/group \
      || die "$USER is not in the kvm group"
    sg kvm -c "PANESCOPE_TEST_VM_INNER=1 exec $(printf '%q ' "$@")" &
    via_sg=1
  fi
  child=$!
  trap 'kill -TERM $(below "$child") 2>/dev/null' TERM INT HUP
  below() { if [ -n "$via_sg" ]; then local c; for c in $(pgrep -P "$1"); do tree_pids "$c"; done; else tree_pids "$1"; fi; }
  while :; do wait "$child"; rc=$?; kill -0 "$child" 2>/dev/null || exit "$rc"; done
}
tree_pids() { local c; echo "$1"; for c in $(pgrep -P "$1"); do tree_pids "$c"; done; }

# Commands that may leave a daemon behind (virsh starts the session libvirtd, ssh its control
# master) must not inherit a lock's descriptor (9 the run, 8 the ports, 7 the base preparation).
virsh() { command virsh "$@" 9>&- 8>&- 7>&-; }
stop_traps() { trap 'exit 143' TERM; trap 'exit 130' INT; trap 'exit 129' HUP; }
# First thing in every EXIT handler: a second signal must not cut the teardown short. Children
# started afterwards (virsh destroy, rm, ssh -O exit) inherit the ignored signals.
hold_signals() { trap '' TERM INT HUP; }

# The base preparation's lock: prepare.sh holds it while it checks or rebuilds base.qcow2; a run
# that finds it held waits for it.
prep_lock() {
  mkdir -p "$CACHE"; chmod 700 "$CACHE"
  exec 7>>"$CACHE/prep.lock"
  flock -n 7 && return 0
  echo "test-vm: the base is being prepared by another run; waiting for it ($CACHE/prep.lock)"
  flock 7 || die "could not take $CACHE/prep.lock"
}

# The session libvirtd's qemu inherits its groups. One started earlier without kvm (virsh
# auto-starts it, --timeout=120) cannot run a KVM guest: wait for it to leave on its own.
need_libvirtd_kvm() {
  local kvm_gid pid i
  kvm_gid=$(getent group kvm | cut -d: -f3)
  for i in $(seq 1 75); do
    pid=$(pgrep -u "$USER" -x libvirtd | head -1)
    [ -z "$pid" ] && return 0
    grep '^Groups:' "/proc/$pid/status" | tr '\t ' '\n\n' | grep -qx "$kvm_gid" && return 0
    [ "$i" = 1 ] && echo "test-vm: the session libvirtd ($pid) lacks the kvm group; waiting for its idle exit (up to 150 s)"
    sleep 2
  done
  die "the session libvirtd ($pid) still runs without the kvm group; stop what uses qemu:///session and retry"
}

# pick_ports (under the ports lock): the first two ports of the range that nothing on this host
# listens on (any address) and no run directory of this cache records; written to runs/<name>/ports.
pick_ports() {
  local used p got=()
  used=" $(ss -Hltn | awk '{n=split($4,a,":"); print a[n]}' | tr '\n' ' ') $(cat "$CACHE"/runs/*/ports 2>/dev/null | cut -d= -f2 | tr '\n' ' ') "
  for p in $(seq "$PORT_FIRST" "$PORT_LAST"); do
    [ "$p" = 8765 ] && continue
    [[ $used == *" $p "* ]] && continue
    got+=("$p"); [ ${#got[@]} = 2 ] && break
  done
  [ ${#got[@]} = 2 ] || die "no two free ports in $PORT_FIRST-$PORT_LAST on this host"
  SSH_PORT=${got[0]} SOCKS=${got[1]}
  printf 'ssh=%s\nrelay=%s\n' "$SSH_PORT" "$SOCKS" > "$run_dir/ports"
}

# domain_xml NAME DISK SERIAL_LOG [SEED_ISO]: a transient KVM guest, user-mode network; with
# SSH_PORT and SOCKS set, the guest's ssh (22) and harness relay (1080) forwarded to those ports
# on the host's 127.0.0.1 only (the prep guest forwards nothing).
domain_xml() {
  local seed="" net="user,id=n0"
  [ -n "${4:-}" ] && seed="<disk type='file' device='cdrom'><driver name='qemu' type='raw'/>
      <source file='$4'/><target dev='hdc' bus='ide'/><readonly/></disk>"
  [ -n "$SSH_PORT" ] && [ -n "$SOCKS" ] && net="$net,hostfwd=tcp:127.0.0.1:$SSH_PORT-:22,hostfwd=tcp:127.0.0.1:$SOCKS-:1080"
  cat <<EOF
<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>
  <name>$1</name>
  <memory unit='MiB'>2048</memory>
  <vcpu>2</vcpu>
  <os><type arch='x86_64' machine='pc'>hvm</type><boot dev='hd'/></os>
  <features><acpi/><apic/></features>
  <cpu mode='host-passthrough'/>
  <clock offset='utc'/>
  <on_reboot>restart</on_reboot>
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
    <disk type='file' device='disk'><driver name='qemu' type='qcow2'/>
      <source file='$2'/><target dev='vda' bus='virtio'/></disk>
    $seed
    <serial type='file'><source path='$3'/><target port='0'/></serial>
    <video><model type='vga'/></video>  <!-- no display, but without a VGA the BIOS boot loops -->
    <rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>
    <memballoon model='none'/>
  </devices>
  <qemu:commandline>
    <qemu:arg value='-netdev'/>
    <qemu:arg value='$net'/>
    <qemu:arg value='-device'/>
    <qemu:arg value='virtio-net-pci,netdev=n0'/>
  </qemu:commandline>
</domain>
EOF
}

dom_exists() { virsh domstate "$1" >/dev/null 2>&1; }
dom_running() { virsh domstate "$1" 2>/dev/null | grep -q running; }
dom_destroy() { virsh destroy "$1" >/dev/null 2>&1 || true; }
# dom_ours: the domain $DOM runs on this cache's overlay of it (domain names are shared by every
# cache in qemu:///session, so a run directory of the same name elsewhere is not enough).
dom_ours() { virsh dumpxml "$DOM" 2>/dev/null | grep -qF "file='$run_dir/overlay.qcow2'"; }

# vssh USER CMD: a login shell in the run's guest with the throwaway key, host key pinned. The
# control socket is per forwarded port (short: a socket path has a 108-byte limit).
vssh() {
  local user=$1; shift
  [ -n "$SSH_PORT" ] || die "no ports recorded for $DOM ($run_dir/ports)"
  [ -s "$work/known_hosts" ] || { mkdir -p "$work"; echo "[127.0.0.1]:$SSH_PORT $(cut -d' ' -f1,2 "$CACHE/host_ed25519.pub")" > "$work/known_hosts"; }
  ssh -q -i "$CACHE/id_ed25519" -p "$SSH_PORT" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o UserKnownHostsFile="$work/known_hosts" -o StrictHostKeyChecking=yes -o ConnectTimeout=5 \
    -o ControlMaster=auto -o ControlPath="$CACHE/cm-$SSH_PORT-%r" -o ControlPersist=120 \
    "$user@127.0.0.1" "bash -lc $(printf '%q' "$*")" 9>&- 8>&- 7>&-
}
ssh_close() {  # the run's control masters (one per guest user), then their sockets
  [ -n "$SSH_PORT" ] || return 0
  local u; for u in demo debian; do
    ssh -q -p "$SSH_PORT" -o ControlPath="$CACHE/cm-$SSH_PORT-%r" -O exit "$u@127.0.0.1" 2>/dev/null 9>&- 8>&- 7>&-
    rm -f "$CACHE/cm-$SSH_PORT-$u"
  done; true
}
# check_cm_path: the control socket's longest path must fit before the VM starts (else every ssh
# fails with "ControlPath too long" and the run reports no ssh from the guest). A Unix socket path
# holds 107 bytes, and the master first binds <path>.<16 random characters>.
check_cm_path() {
  local LC_ALL=C p="$CACHE/cm-$PORT_LAST-debian"
  [ $(( ${#p} + 17 )) -le 107 ] || die "the cache path $CACHE is too long for ssh's control socket (${#CACHE} bytes, at most $(( 107 - 17 - ${#p} + ${#CACHE} ))); set PANESCOPE_TEST_VM_CACHE to a shorter directory"
}
wait_ssh() {  # until the guest answers as debian, up to $1 seconds
  for _ in $(seq 1 "$1"); do vssh debian true 2>/dev/null && return 0; sleep 1; done; return 1
}
# teardown: the VM named $DOM (only when this cache has its run directory and the VM runs on its
# overlay) and its files, nothing
# else. The caller holds the run's lock (fd 9) or made the run itself; run.sh sets skip_dom until
# it creates the domain, so a domain it did not create is never destroyed.
teardown() {
  ssh_close
  destroyed=""
  [ -d "$run_dir" ] && [ -z "${skip_dom:-}" ] && dom_ours && dom_destroy "$DOM" && destroyed=1
  rm -rf "$run_dir"; rm -f "$run_lock"; true
}
