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
#   nfs_guest.sh lane      the export marked as slow: partial rounds, a hang inside one, a restart, the release
#   nfs_guest.sh check     what run.sh runs: prove, then queue, nested and lane (only after a real hang), then teardown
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

# --- the export marked as slow: its own lane ---------------------------------------------------------
# $MNT marked in [storage] slow, $FAST an ordinary drive. A round of $MNT with the drive answering equals one
# ordinary pass of the scanner over it. Then a large folder is added, the drive hangs while a part reads it,
# and: the part runs in a scope of its own, $FAST scans on time, the mounts route answers fast, a restart of
# the service is quick and clean, the round goes on after it (its part hangs before it begins a folder: the
# drive does not answer since …, no folder given up). After the release a part reads the folder again, the
# drive hangs a second time while it does (no restart), the folder is given up on silence, and after the
# second release the rest finishes, the folder marked gave up.
LANE_TOML='[storage]
mounts = ["/mnt/fastdrive"]
slow = ["/mnt/slowdrive"]'
STORE=/home/demo/.local/state/panescope/storage
PANEL_PY=/home/demo/.local/share/pipx/venvs/panescope/bin/python
BIG=$EXPORT/big
BIG_FILES=${BIG_FILES:-100000}

ms_now() { date +%s%N | cut -c1-13; }
wait_ok_new() {  # MOUNT OLD SECONDS: prints the drive's new last ok scan id once it differs from OLD
  local now
  for _ in $(seq 1 "$3"); do
    now=$(ok_id_of "$1"); [ -n "$now" ] && [ "$now" != - ] && [ "$now" != "$2" ] && { echo "$now"; return 0; }; sleep 1
  done; return 1
}
same_nodes() {  # TREE_A TREE_B NAME...: "same" when the named children of both roots are equal
  python3 - "$@" <<'EOF'
import gzip, json, sys
a, b = (json.load(gzip.open(p))["root"] for p in sys.argv[1:3])
kids = lambda n: {c["n"]: c for c in n.get("c", ())}
names = sys.argv[3:]
if not names:
    print("same" if a == b else "differ", a["s"], b["s"])
else:
    print("same" if all(kids(a).get(x) == kids(b).get(x) is not None for x in names) else "differ",
          [kids(a).get(x, {}).get("s") for x in names])
EOF
}
round_db() {  # "<the round's token> <the folder its part is reading>" of $MNT, from the database (read only)
  python3 - "$STORE/storage.sqlite" "$MNT" <<'EOF'
import os, sqlite3, sys
c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=5)
r = c.execute("SELECT r.parts, d.path FROM part_rounds r LEFT JOIN part_dirs d ON d.id = r.reading "
              "WHERE r.mount=?", (sys.argv[2],)).fetchone()
print("- -" if r is None else f"{r[0]} {os.fsdecode(r[1]) if r[1] is not None else '-'}")
EOF
}
lane_back() {
  rm -rf "$BIG"
  cp /root/panescope.toml.lane "$TOML"; rm -f /root/panescope.toml.lane
  umount "$FAST" 2>/dev/null
  restart_panel && ok "lane: toml put back, panel restarted" || bad "lane: the panel did not come back with the toml put back"
}

lane() {
  local s0 s1 f0 f1 t0 took path pid cg rc res gave since n hung parts parts0
  mkdir -p "$FAST"; mountpoint -q "$FAST" || mount -t tmpfs -o size=64m panescope-fast "$FAST"
  mkdir -p "$FAST/work"; head -c 131072 /dev/urandom > "$FAST/work/a.bin"; chmod -R a+rX "$FAST"
  cp "$TOML" /root/panescope.toml.lane
  printf '\n%s\n' "$LANE_TOML" >> "$TOML"
  restart_panel || { bad "lane: the panel did not come back with $MNT marked"; lane_back; return; }
  [ "$(row_of "$MNT" 'r["schedule"], r["slow"] is not None')" = "('slow', True)" ] \
    && ok "lane: $MNT is listed as marked (schedule slow, its lane's state)" || bad "lane: $MNT row: $(row_of "$MNT" 'r')"
  # 1. a round with the drive answering (the queue check scanned $MNT before: only a new scan counts)
  s0=$(ok_id_of "$MNT")
  api POST /api/storage/scan "{\"mount\":\"$MNT\"}" >/dev/null
  if s0=$(wait_ok_new "$MNT" "$s0" 120); then ok "lane: a round of $MNT finished (scan $s0, $(row_of "$MNT" 'r["last_ok"]["by"], r["slow"]["state"]'))"
  else bad "lane: no finished round of $MNT in 120 s ($(row_of "$MNT" 'r["slow"]'))"; lane_back; return; fi
  sudo -u demo "$PANEL_PY" -I "$(sudo -u demo "$PANEL_PY" -I -c 'import panescope.storage.scan as s; print(s.__file__)')" \
    --mount "$MNT" --out /tmp/one-pass.json.gz --scan-id 0 >/dev/null
  res=$(same_nodes "$STORE/trees/_mnt_slowdrive/$s0.json.gz" /tmp/one-pass.json.gz)
  [[ $res == same* ]] && ok "lane: the round's tree equals one ordinary pass over the same data ($res bytes)" \
    || bad "lane: the round's tree and one ordinary pass differ ($res)"
  # 2. a large folder, and the drive hangs while a part reads it
  mkdir -p "$BIG"; (cd "$BIG" && seq -f 'f%06g' 1 "$BIG_FILES" | xargs touch); chmod -R a+rX "$BIG"
  for _ in $(seq 1 30); do [ "$(state_of "$MNT")" = idle ] && break; sleep 1; done
  res=$(api POST /api/storage/scan "{\"mount\":\"$MNT\"}" | tail -1)
  [ "$res" = 202 ] || bad "lane: the second round's request answered $res"
  t0=$(date +%s); path=""
  while [ $(( $(date +%s) - t0 )) -lt 120 ]; do
    path=$(row_of "$MNT" 'r["scan"].get("path", "")'); [[ $path == "$MNT/big"* ]] && break; sleep 0.2
  done
  if [[ $path != "$MNT/big"* ]]; then
    bad "lane: no part was seen reading $MNT/big ($BIG_FILES files) within 120 s (last path [$path], $(row_of "$MNT" 'r["slow"]'))"
    lane_back; return
  fi
  hang
  ok "lane: the drive hung while a part read $path"
  pid=$(pgrep -u demo -f -- "--part --db" | head -1); cg=$(cat "/proc/$pid/cgroup" 2>/dev/null)
  [[ -n $pid && $cg == *.scope* && $cg != *panescope.service* ]] \
    && ok "lane: the part (pid $pid) runs outside the service's control group (${cg#0::})" \
    || bad "lane: the part [$pid] has cgroup [$cg]"
  f0=$(ok_id_of "$FAST"); t0=$(ms_now)
  api POST /api/storage/scan "{\"mount\":\"$FAST\"}" >/dev/null
  if f1=$(wait_ok_new "$FAST" "$f0" 30); then ok "lane: while $MNT hangs, $FAST was scanned $(( $(ms_now) - t0 )) ms after its request (scan $f1)"
  else bad "lane: while $MNT hangs, $FAST did not scan in 30 s ($(scan_states | tr '\n' ';'))"; fi
  t0=$(ms_now); res=$(api GET /api/storage/mounts | tail -1); took=$(( $(ms_now) - t0 ))
  [ "$res" = 200 ] && [ "$took" -lt 1500 ] && ok "lane: GET /api/storage/mounts answers $res in $took ms while $MNT hangs" \
    || bad "lane: GET /api/storage/mounts answered $res in $took ms while $MNT hangs"
  # 3. a restart of the service with the hung part (the check restarted the unit often by now: its start
  # limit, 5 starts in 120 s, is reset first so that only this restart is measured)
  systemctl --user --machine=demo@ reset-failed panescope.service 2>/dev/null
  t0=$(ms_now); systemctl --user --machine=demo@ restart panescope.service; rc=$?; took=$(( $(ms_now) - t0 ))
  res=$(systemctl --user --machine=demo@ show panescope.service -p Result -p ActiveState | sort | tr '\n' ' ')
  [ "$rc" = 0 ] && [ "$took" -lt 15000 ] && [ "$res" = "ActiveState=active Result=success " ] \
    && ok "lane: a restart with the hung part took $took ms and was clean ($res)" \
    || bad "lane: a restart with the hung part: exit $rc, $took ms, $res"
  sleep 1; kill -0 "$pid" 2>/dev/null && bad "lane: the part from before the restart (pid $pid) is still alive" \
    || ok "lane: the part from before the restart (pid $pid) has ended (in this guest a wait on the hung mount ends on a signal)"
  for _ in $(seq 1 30); do [ "$(api GET /api/health | tail -1)" = 200 ] && break; sleep 1; done
  # 4. the round goes on: the part started after the restart hangs before it begins a folder (the whole
  # drive is hung), so the drive does not answer from then on and no folder is given up
  t0=$(date +%s); hung=0
  while [ $(( $(date +%s) - t0 )) -lt 150 ]; do
    hung=$(row_of "$MNT" 'r["slow"]["hung_in_row"]'); [ "${hung:-0}" -ge 1 ] 2>/dev/null && break; sleep 2
  done
  since=$(row_of "$MNT" 'r["slow"]["silent_since"], r["slow"]["state"], r["silent_since"], r["slow"]["round"]["gave_up"], r["slow"]["outcome"]')
  [ "$hung" = 1 ] && [[ $since == "("[0-9]*", 'not answering', "[0-9]*", 0, 'a part hung before it began a folder')" ]] \
    && ok "lane: $(( $(date +%s) - t0 )) s after the restart the drive does not answer, no folder given up: (since, state, since, gave up, outcome) $since" \
    || bad "lane: after the restart: hung in a row [$hung], $since ($(row_of "$MNT" 'r["slow"]'))"
  # 5. the release; a part reads big again (more files are added to it on the server side first, so that
  # it reads long enough to be caught inside); the drive hangs a second time while that part is inside
  # big, with no restart: after the patience the lane gives big up
  ( cd "$BIG" && seq -f 'g%06g' 1 "$BIG_FILES" | xargs touch ); chmod -R a+rX "$BIG"
  read -r parts0 _ <<<"$(round_db)"
  release; t0=$(date +%s); path=""
  while [ $(( $(date +%s) - t0 )) -lt 240 ]; do
    read -r parts path <<<"$(round_db)"
    [[ $parts =~ ^[0-9]+$ && $parts0 =~ ^[0-9]+$ ]] && [ "$parts" -gt "$parts0" ] && [ "$path" = "$MNT/big" ] \
      && [ "$(row_of "$MNT" 'r["slow"]["state"]')" = reading ] && break
    path=""; sleep 0.2
  done
  if [ "$path" != "$MNT/big" ]; then
    bad "lane: after the release no new part was seen reading $MNT/big within 240 s (parts $parts0 -> $parts, $(row_of "$MNT" 'r["slow"]'))"
    lane_back; return
  fi
  hang; took=$(( $(date +%s) - t0 )); t0=$(date +%s)
  ok "lane: $took s after the release a new part (the round's token $parts0 -> $parts) read $path; the drive hung again"
  gave=0
  while [ $(( $(date +%s) - t0 )) -lt 150 ]; do
    gave=$(row_of "$MNT" 'r["slow"]["round"]["gave_up"]'); [ "${gave:-0}" -ge 1 ] 2>/dev/null && break; sleep 2
  done
  since=$(row_of "$MNT" 'r["slow"]["silent_since"], r["slow"]["state"], r["slow"]["outcome"]')
  [ "$gave" = 1 ] && [[ $since == "("[0-9]*", 'not answering', 'gave up on $MNT/big')" ]] \
    && ok "lane: $(( $(date +%s) - t0 )) s after the second hang the part was given up: gave up $gave, (since, state, outcome) $since" \
    || bad "lane: after the second hang: gave up [$gave], $since ($(row_of "$MNT" 'r["slow"]'))"
  # 6. the second release: the probe finds the drive again and the rest of the round finishes
  release; t0=$(date +%s)
  if s1=$(wait_ok_new "$MNT" "$s0" 240); then
    res=$(row_of "$MNT" 'r["last_ok"]["reason"], r["slow"]["silent_since"], r["slow"]["state"]')
    [ "$res" = "('gave up on 1 folder', None, 'idle')" ] \
      && ok "lane: $(( $(date +%s) - t0 )) s after the release the round finished (scan $s1, (reason, since, state) $res)" \
      || bad "lane: the round finished as scan $s1 with (reason, since, state) $res"
    n=$(api GET "/api/storage/tree?mount=$MNT" | sed '$d' | python3 -c '
import json, sys
print(sorted((c["name"], c["kind"]) for c in json.load(sys.stdin)["node"].get("children", ())))')
    [ "$n" = "[('archive', 'dir'), ('big', 'gave_up'), ('projects', 'dir')]" ] && ok "lane: the tree of scan $s1 shows big as gave up ($n)" \
      || bad "lane: the tree of scan $s1: $n"
    res=$(same_nodes "$STORE/trees/_mnt_slowdrive/$s1.json.gz" "$STORE/trees/_mnt_slowdrive/$s0.json.gz" projects archive)
    [[ $res == same* ]] && ok "lane: the rest of the drive (projects, archive) equals the first round ($res)" \
      || bad "lane: the rest after the release differs from the first round ($res)"
  else bad "lane: no finished round 240 s after the release ($(row_of "$MNT" 'r["slow"]'))"; fi
  lane_back
}

check() {  # what run.sh runs: the proof, then queue, nested and lane (only on a real hang), then the teardown
  local out; out=$(prove); echo "$out"
  grep -q '^bad ' <<<"$out" || { queue; nested; lane; }
  teardown && ok "nfs: teardown: $MNT unmounted, export removed, server stopped" || bad "nfs: teardown of $MNT"
}

case "${1:-}" in
  setup|hang|release|status|teardown|prove|queue|nested|lane|check) "$1" ;;
  *) echo "usage: $0 setup|hang|release|status|teardown|prove|queue|nested|lane|check" >&2; exit 2 ;;
esac
