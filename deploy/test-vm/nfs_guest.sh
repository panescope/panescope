#!/usr/bin/env bash
# A drive that really hangs, in the test VM only (run.sh copies this to /opt/harness/nfs_guest.sh;
# it runs as root, which is ours only in the guest). A folder is exported over NFS and mounted hard
# over loopback; stopping the NFS server leaves every call on the mount waiting in the kernel, as on
# a network drive whose server is gone, and starting it again lets the waiting calls finish.
#   nfs_guest.sh setup     export $EXPORT, mount it hard on $MNT (a few folders and files in it)
#   nfs_guest.sh hang      stop the NFS server: calls on $MNT now wait
#   nfs_guest.sh release   start the NFS server again: waiting calls finish
#   nfs_guest.sh status    "answers" (exit 0) or "hangs" (exit 1), from a stat -f killed after 5 s
#   nfs_guest.sh teardown  release, unmount, unexport, stop the server
#   nfs_guest.sh prove     the proof that the hang is real and the release works ("ok"/"bad" lines)
#   nfs_guest.sh queue     the panel's scan queue while the drive hangs (QUEUE_EXPECT below; needs setup)
#   nfs_guest.sh nested    the export mounted again below a scanned drive, hung: that scan and the next finish
#   nfs_guest.sh check     what run.sh runs: prove, then queue and nested (only after a real hang), then teardown
# From the host, in a VM kept with run.sh --keep:
#   deploy/test-vm/ssh.sh [NAME] debian 'sudo bash /opt/harness/nfs_guest.sh hang'
# A probe here is `timeout -s KILL`: a process with a SIGTERM handler would not end on TERM while it waits.
set -uo pipefail
EXPORT=/srv/slow-export
MNT=/mnt/slowdrive
OPTS=vers=4.2,hard,proto=tcp,timeo=10,retrans=2,actimeo=0

ok()  { echo "ok $*"; }
bad() { echo "bad $*"; }
probe() { { timeout -s KILL 5 stat -f -c %T "$MNT" >/dev/null 2>&1; } 2>/dev/null; }   # 0: answers; 137: killed waiting

setup() {
  mkdir -p "$EXPORT/projects/alpha" "$EXPORT/projects/beta" "$EXPORT/archive/2025" "$MNT"
  for i in 1 2 3; do head -c $((i * 65536)) /dev/urandom > "$EXPORT/projects/alpha/data$i.bin"; done
  printf 'beta\n' > "$EXPORT/projects/beta/notes.txt"
  head -c 262144 /dev/urandom > "$EXPORT/archive/2025/old.bin"
  chmod -R a+rX "$EXPORT"
  # A short grace period: after a restart the server refuses new opens for its grace time (90 s by default).
  mkdir -p /etc/nfs.conf.d
  printf '[nfsd]\ngrace-time=10\nlease-time=10\n' > /etc/nfs.conf.d/panescope-test.conf
  mkdir -p /etc/exports.d
  echo "$EXPORT 127.0.0.1(ro,no_subtree_check,insecure,fsid=7)" > /etc/exports.d/panescope-test.exports
  systemctl start nfs-server.service || return 1
  exportfs -ra || return 1
  mountpoint -q "$MNT" || mount -t nfs -o "$OPTS" "127.0.0.1:$EXPORT" "$MNT" || return 1
  probe
}
hang()    { systemctl stop nfs-server.service; }
release() { systemctl start nfs-server.service && exportfs -ra; }
status()  { if probe; then echo answers; else echo hangs; return 1; fi; }
teardown() {
  release
  for _ in $(seq 1 30); do probe && break; sleep 1; done
  umount "$MNT" 2>/dev/null || umount -f "$MNT" 2>/dev/null || umount -l "$MNT"
  rm -f /etc/exports.d/panescope-test.exports; exportfs -ra
  systemctl stop nfs-server.service
  ! mountpoint -q "$MNT"
}

prove() {
  if setup; then ok "nfs: $EXPORT exported and mounted hard on $MNT ($(findmnt -no FSTYPE,OPTIONS "$MNT" | cut -c1-80))"
  else bad "nfs: setup of $MNT failed"; return; fi
  ls -R "$MNT" >/dev/null 2>&1 && ok "nfs: the mount answers before the hang (ls -R)" || bad "nfs: ls -R on $MNT before the hang"
  hang
  local t0 rc st pid p2
  t0=$(date +%s); probe; rc=$?
  [ "$rc" = 137 ] && ok "nfs: with the server stopped, stat -f $MNT waits until killed after 5 s (exit $rc, $(( $(date +%s) - t0 )) s)" \
    || bad "nfs: with the server stopped, stat -f $MNT exit $rc after $(( $(date +%s) - t0 )) s"
  # A reader with no time limit waits in the kernel for as long as the server is down: alive at every
  # look over 8 s, mostly in state D (between the client's retries it may show R or S for a moment).
  stat "$MNT/projects/alpha" >/dev/null 2>&1 & pid=$!
  st=""
  for _ in $(seq 1 16); do sleep 0.5; st="$st$(awk '{print $3}' "/proc/$pid/stat" 2>/dev/null || echo -)"; done
  [[ $st != *-* ]] && [[ $st == *D* ]] && ok "nfs: a stat without a limit still waits in the kernel after 8 s (states $st)" \
    || bad "nfs: a stat without a limit over 8 s: states [$st] (- = gone)"
  # The wait gives way to a signal that ends the process (a killable wait): recorded, not counted.
  stat "$MNT/archive" >/dev/null 2>&1 & p2=$!
  sleep 2; kill -TERM "$p2" 2>/dev/null; sleep 2
  if kill -0 "$p2" 2>/dev/null; then kill -KILL "$p2" 2>/dev/null; sleep 2
    echo "info nfs: a waiting stat outlives SIGTERM; after SIGKILL: $(kill -0 "$p2" 2>/dev/null && echo alive || echo gone)"
  else echo "info nfs: a waiting stat ends on SIGTERM (a killable wait)"; fi
  wait "$p2" 2>/dev/null
  release
  t0=$(date +%s)
  for _ in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  if kill -0 "$pid" 2>/dev/null; then kill -KILL "$pid"; bad "nfs: the waiting stat still waits 60 s after the release"
  else local rc=0; wait "$pid" || rc=$?
    ok "nfs: after the release the waiting stat finished within $(( $(date +%s) - t0 )) s (exit $rc)"; fi
  for _ in $(seq 1 30); do probe && break; sleep 1; done
  probe && ls -R "$MNT" >/dev/null 2>&1 && cat "$MNT/projects/beta/notes.txt" >/dev/null 2>&1 \
    && ok "nfs: after the release the mount answers again (stat -f, ls -R, a file read)" \
    || bad "nfs: the mount does not answer after the release"
}

# --- the scan queue while the drive hangs -----------------------------------------------------
# The panel scans the hung drive and a healthy one (a tmpfs) from the same queue. QUEUE_EXPECT is the
# behaviour this check expects and QUEUE_TOML the [storage] table it runs under:
#   held   the healthy drive's scan waits behind the hung one (releases with one queue for all and no
#          probe before a daily scan: the scanner of the hung drive held the queue for up to 3 hours)
#   moves  the healthy drive's scan finishes within QUEUE_WAIT seconds while the other one hangs
# This release: moves, with the hung drive unmarked. It is a network mount, so its scan is preceded by
# the 10-second probe, which does not answer: the scan is recorded skipped ("unreadable") and the queue
# goes on. QUEUE_SKIP is the reason the hung drive's own record must then carry ("" checks nothing).
# A release that changes that behaviour changes these lines (for example, the hung drive marked in
# QUEUE_TOML); the check reports what it saw either way.
QUEUE_EXPECT=moves
QUEUE_SKIP=unreadable
QUEUE_TOML='[storage]
mounts = ["/mnt/slowdrive", "/mnt/fastdrive"]'
QUEUE_WAIT=60
FAST=/mnt/fastdrive
TOML=/home/demo/.config/panescope/panescope.toml

api() {  # METHOD PATH [JSON]: the body, then " <http code>" on its own line
  local sec; sec=$(cat /home/demo/.config/panescope/secret)
  if [ "$1" = POST ]; then
    printf 'X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n' "$sec" | curl -s -w '\n%{http_code}' -m 20 -H @- \
      -H 'Origin: http://127.0.0.1:8765' -H 'Content-Type: application/json' -d "$3" "http://127.0.0.1:8765$2"
  else
    printf 'X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n' "$sec" | curl -s -w '\n%{http_code}' -m 20 -H @- "http://127.0.0.1:8765$2"
  fi
}
restart_panel() {
  systemctl --user --machine=demo@ restart panescope.service
  for _ in $(seq 1 30); do [ "$(api GET /api/health | tail -1)" = 200 ] && return 0; sleep 1; done; return 1
}
# One line per drive from GET /api/storage/mounts: "<mount> <scan state> <last ok scan id or ->".
scan_states() {
  api GET /api/storage/mounts | sed '$d' | python3 -c '
import json, sys
for r in json.load(sys.stdin)["mounts"]:
    print(r["mount"], r["scan"]["state"], (r["last_ok"] or {}).get("id", "-"))'
}
state_of() { scan_states | awk -v m="$1" '$1 == m {print $2}'; }
# One field of a drive's row in GET /api/storage/mounts: MOUNT CODE (Python code over the row r).
row_of() {
  api GET /api/storage/mounts | sed '$d' | python3 -c '
import json, sys
for r in json.load(sys.stdin)["mounts"]:
    if r["mount"] == sys.argv[1]:
        print(eval(sys.argv[2]))' "$1" "$2"
}
ok_id_of() { scan_states | awk -v m="$1" '$1 == m {print $3}'; }
wait_idle() {  # until neither drive is queued or running, up to $1 s
  for _ in $(seq 1 "$1"); do
    [ "$(state_of "$MNT")" = idle ] && [ "$(state_of "$FAST")" = idle ] && return 0; sleep 1
  done; return 1
}

queue() {
  local fast0 slow0 t0 c1 c2 seen fast1 slow1 pids now
  mkdir -p "$FAST"; mountpoint -q "$FAST" || mount -t tmpfs -o size=64m panescope-fast "$FAST"
  mkdir -p "$FAST/work"; head -c 131072 /dev/urandom > "$FAST/work/a.bin"; chmod -R a+rX "$FAST"
  cp "$TOML" /root/panescope.toml.queue
  printf '\n%s\n' "$QUEUE_TOML" >> "$TOML"
  restart_panel || { bad "queue: the panel did not come back with [storage] for $MNT and $FAST"; cp /root/panescope.toml.queue "$TOML"; return; }
  # With the drive answering, a scan of each finishes.
  api POST /api/storage/scan "{\"mount\":\"$MNT\"}" >/dev/null; api POST /api/storage/scan "{\"mount\":\"$FAST\"}" >/dev/null
  for _ in $(seq 1 120); do [ "$(ok_id_of "$MNT")" != - ] && [ "$(ok_id_of "$FAST")" != - ] && break; sleep 1; done
  if wait_idle 60 && [ "$(ok_id_of "$MNT")" != - ] && [ "$(ok_id_of "$FAST")" != - ]; then
    ok "queue: with the drive answering, both drives scan ($(scan_states | tr '\n' ';'))"
  else bad "queue: the first scans did not finish ($(scan_states | tr '\n' ';'))"; fi
  slow0=$(ok_id_of "$MNT"); fast0=$(ok_id_of "$FAST")
  hang
  c1=$(api POST /api/storage/scan "{\"mount\":\"$MNT\"}" | tail -1); sleep 3
  c2=$(api POST /api/storage/scan "{\"mount\":\"$FAST\"}" | tail -1)
  t0=$(date +%s); seen=""
  while [ $(( $(date +%s) - t0 )) -lt "$QUEUE_WAIT" ]; do
    # "moves" needs a real new scan id: an API that does not answer gives no id and is never "moves".
    now=$(ok_id_of "$FAST")
    [ -n "$now" ] && [ "$now" != - ] && [ "$now" != "$fast0" ] && { seen=moves; break; }; sleep 2
  done
  [ -n "$seen" ] || seen=held
  [ "$c1" = 202 ] && [ "$c2" = 202 ] || bad "queue: a scan request was refused while the drive hung (POSTs $c1 $c2)"
  pids=$(pgrep -u demo -f -- "--mount $MNT" | tr '\n' ' ')
  local rec; rec=$(row_of "$MNT" '(r["last"] or {}).get("status"), (r["last"] or {}).get("reason")')
  local what="hung $MNT: $(state_of "$MNT"), last record $rec; $FAST: $(state_of "$FAST") $(( $(date +%s) - t0 )) s after its POST (POSTs $c1 $c2; scanner pids [${pids% }])"
  if [ "$seen" = "$QUEUE_EXPECT" ]; then ok "queue ($QUEUE_EXPECT, as expected): $what"
  else bad "queue: expected $QUEUE_EXPECT, saw $seen: $what"; fi
  if [ -n "$QUEUE_SKIP" ]; then
    [ "$rec" = "('skipped', '$QUEUE_SKIP')" ] && ok "queue: the hung drive's scan was skipped ($QUEUE_SKIP) after the probe, no scanner started on it" \
      || bad "queue: the hung drive's last record is $rec, expected skipped ($QUEUE_SKIP)"
  fi
  # GET /api/storage/mounts asks statvfs side by side and stores since when a drive does not answer.
  local s1 s2 took
  t0=$(date +%s%N); s1=$(row_of "$MNT" 'r["silent_since"], r["suggest_slow"]'); sleep 2
  s2=$(row_of "$MNT" 'r["silent_since"], r["suggest_slow"]'); took=$(( ($(date +%s%N) - t0) / 1000000 - 2000 ))
  if [[ $s1 == "("[0-9]*", True)" ]] && [ "$s1" = "$s2" ]; then
    ok "queue: the hung drive does not answer since $s1 (silent_since, suggest_slow; the same 2 s later; two GETs in ${took} ms)"
  else bad "queue: silent_since of the hung drive: $s1 then $s2"; fi
  # Clean up: cancel the hung scan (its scanner gives way to SIGKILL), release, let the queue run out.
  # (409 when nothing runs on it: the probe skipped the scan)
  c1=$(api POST /api/storage/scan/cancel "{\"mount\":\"$MNT\"}" | tail -1)
  release
  if wait_idle 120; then
    slow1=$(ok_id_of "$MNT"); fast1=$(ok_id_of "$FAST")
    pids=$(pgrep -u demo -f -- "--mount $MNT" | tr '\n' ' ')
    [ "$fast1" != "$fast0" ] && [ -z "$pids" ] \
      && ok "queue: after cancel ($c1) and release, $FAST scanned (scan $fast1), no scanner left on $MNT (last ok scan $slow0 -> $slow1)" \
      || bad "queue: after cancel ($c1) and release: $FAST scan $fast0 -> $fast1, scanners left [$pids]"
  else bad "queue: still busy 120 s after cancel and release ($(scan_states | tr '\n' ';'))"; fi
  cp /root/panescope.toml.queue "$TOML"; rm -f /root/panescope.toml.queue
  umount "$FAST" || bad "queue: $FAST could not be unmounted"
  restart_panel && ok "queue: toml put back, panel restarted" || bad "queue: the panel did not come back with the toml put back"
}

# --- the export hung below a scanned drive -----------------------------------------------------
# A tmpfs drive with the same export mounted again inside it, at $OUTER/share, and not marked. The
# scanner learns that mount point from the mount table and never stat's it, so with the export hung
# the scan of $OUTER finishes and the scan queued after it starts and finishes too. (A release that
# stat'ed every entry first sat in the kernel on $OUTER/share until the scan's 3-hour limit.)
OUTER=/mnt/outerdrive
NESTED_TOML='[storage]
mounts = ["/mnt/outerdrive", "/mnt/fastdrive"]'
NESTED_WAIT=60

nested() {
  local o0 f0 o1 f1 t0 c1 c2 kind
  mkdir -p "$OUTER" "$FAST"
  mountpoint -q "$OUTER" || mount -t tmpfs -o size=64m panescope-outer "$OUTER"
  mountpoint -q "$FAST" || mount -t tmpfs -o size=64m panescope-fast "$FAST"
  mkdir -p "$OUTER/share" "$OUTER/work" "$FAST/work"
  head -c 131072 /dev/urandom > "$OUTER/work/a.bin"; head -c 131072 /dev/urandom > "$FAST/work/a.bin"
  chmod -R a+rX "$OUTER" "$FAST"
  mountpoint -q "$OUTER/share" || mount -t nfs -o "$OPTS" "127.0.0.1:$EXPORT" "$OUTER/share" \
    || { bad "nested: the export could not be mounted on $OUTER/share"; return; }
  cp "$TOML" /root/panescope.toml.nested
  printf '\n%s\n' "$NESTED_TOML" >> "$TOML"
  restart_panel || { bad "nested: the panel did not come back with [storage] for $OUTER and $FAST"; cp /root/panescope.toml.nested "$TOML"; return; }
  api POST /api/storage/scan "{\"mount\":\"$OUTER\"}" >/dev/null; api POST /api/storage/scan "{\"mount\":\"$FAST\"}" >/dev/null
  for _ in $(seq 1 60); do [ "$(ok_id_of "$OUTER")" != - ] && [ "$(ok_id_of "$FAST")" != - ] && break; sleep 1; done
  o0=$(ok_id_of "$OUTER"); f0=$(ok_id_of "$FAST")
  [ "$o0" != - ] && [ "$f0" != - ] && ok "nested: with the export answering, both drives scan (scans $o0, $f0)" \
    || bad "nested: the first scans did not finish ($(scan_states | tr '\n' ';'))"
  hang
  probe && bad "nested: the export still answers after the hang"
  c1=$(api POST /api/storage/scan "{\"mount\":\"$OUTER\"}" | tail -1)
  c2=$(api POST /api/storage/scan "{\"mount\":\"$FAST\"}" | tail -1)
  t0=$(date +%s); o1=$o0; f1=$f0
  while [ $(( $(date +%s) - t0 )) -lt "$NESTED_WAIT" ]; do
    o1=$(ok_id_of "$OUTER"); f1=$(ok_id_of "$FAST")
    [ -n "$o1" ] && [ "$o1" != - ] && [ "$o1" != "$o0" ] && [ -n "$f1" ] && [ "$f1" != - ] && [ "$f1" != "$f0" ] && break
    sleep 2
  done
  kind=$(api GET "/api/storage/tree?mount=$OUTER" | sed '$d' | python3 -c '
import json, sys
print(*[c["kind"] for c in json.load(sys.stdin)["node"].get("children", ()) if c["name"] == "share"] or ["none"])' 2>/dev/null)
  if [ "$o1" != "$o0" ] && [ "$o1" != - ] && [ "$f1" != "$f0" ] && [ "$f1" != - ]; then
    ok "nested: with the export hung on $OUTER/share (unmarked), the scan of $OUTER finished (scan $o0 -> $o1, share as kind $kind) and the next one, $FAST, too ($f0 -> $f1) within $(( $(date +%s) - t0 )) s (POSTs $c1 $c2)"
  else
    bad "nested: with the export hung on $OUTER/share: $OUTER scan $o0 -> $o1, $FAST $f0 -> $f1 after $(( $(date +%s) - t0 )) s ($(scan_states | tr '\n' ';'); POSTs $c1 $c2)"
  fi
  # Only the tree of the scan made during the hang counts: an older tree would show the same node.
  [ "$kind" = mount ] && [ "$o1" != "$o0" ] && [ -n "$o1" ] && [ "$o1" != - ] \
    && ok "nested: the tree of scan $o1 shows $OUTER/share as a mount node" \
    || bad "nested: $OUTER/share in the tree: $kind (scan $o0 -> $o1)"
  release
  for _ in $(seq 1 30); do probe && break; sleep 1; done
  for _ in $(seq 1 60); do [ "$(state_of "$OUTER")" = idle ] && [ "$(state_of "$FAST")" = idle ] && break; sleep 1; done
  cp /root/panescope.toml.nested "$TOML"; rm -f /root/panescope.toml.nested
  umount "$OUTER/share" 2>/dev/null || umount -f "$OUTER/share" 2>/dev/null || umount -l "$OUTER/share"
  umount "$OUTER" && umount "$FAST" || bad "nested: $OUTER or $FAST could not be unmounted"
  restart_panel && ok "nested: toml put back, panel restarted" || bad "nested: the panel did not come back with the toml put back"
}

check() {  # what run.sh runs: the proof, then the queue and nested (only on a real hang), then the teardown
  local out; out=$(prove); echo "$out"
  grep -q '^bad ' <<<"$out" || { queue; nested; }
  teardown && ok "nfs: teardown: $MNT unmounted, export removed, server stopped" || bad "nfs: teardown of $MNT"
}

case "${1:-}" in
  setup|hang|release|status|teardown|prove|queue|nested|check) "$1" ;;
  *) echo "usage: $0 setup|hang|release|status|teardown|prove|queue|nested|check" >&2; exit 2 ;;
esac
