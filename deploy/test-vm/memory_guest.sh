#!/usr/bin/env bash
# The memory helper in the test VM (run.sh copies this in and runs it as root; root is ours only here).
# Prints one "ok ..." or "bad ..." line per check, beside the evidence: the state the panel reports
# (off, on but the helper is missing, ready), the helper installed the documented way (the output of
# `panescope memory-helper`, run as root), `sudo -l`, the owner and mode of the installed files, the
# refusals by sudo (as demo) and by the helper (as root, called directly), the cache cleared (`Cached`
# down) under a 40-byte file-size limit with the time stamp still whole, busy while root holds the
# helper's lock, too soon inside the interval (directly and through the panel's route), a clear through
# the route once the interval has passed (its answer, `Cached` before and after, its audit line), the
# route with the switch off (no sudo), and the removal.
set -uo pipefail
H=/usr/local/libexec/panescope-memory
S=/etc/sudoers.d/panescope-memory
LOCKF=/run/panescope-memory.lock
STAMP=/run/panescope-memory.last
TOML=/home/demo/.config/panescope/panescope.toml
PS=/home/demo/.local/bin/panescope
MB=1048576

ok()  { echo "ok $*"; }
bad() { echo "bad $*"; }
as_demo() { runuser -u demo -- "$@"; }
restart_panel() {
  systemctl --user --machine=demo@ restart panescope.service
  for _ in $(seq 1 30); do [ "$(api_code)" = 200 ] && return 0; sleep 1; done; return 1
}
api_code() {
  printf 'X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n' "$(cat /home/demo/.config/panescope/secret)" \
    | curl -s -o /dev/null -w '%{http_code}' -m 5 -H @- http://127.0.0.1:8765/api/health
}
state() {  # the memory_actions object of GET /api/instance?recheck=1, as "state: detail"
  sleep 6  # a recheck probes again at most every 5 s (instance.RECHECK_MIN)
  printf 'X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n' "$(cat /home/demo/.config/panescope/secret)" \
    | curl -s -m 20 -H @- 'http://127.0.0.1:8765/api/instance?recheck=1' \
    | python3 -c 'import json,sys; m=json.load(sys.stdin)["memory_actions"]; print(m["state"] + ": " + m["detail"])'
}
cached() { awk '/^Cached:/ {print $2}' /proc/meminfo; }
helper() {  # as demo, through sudo, as the panel will call it: prints the JSON line, returns its exit status
  as_demo sudo -n "$H" "$@"
}
field() {  # NAME: that field of the JSON line on stdin
  python3 -c 'import json,sys; d=json.loads(sys.stdin.read().strip().splitlines()[-1]); print(d.get(sys.argv[1]))' "$1"
}
result_of() { python3 -c 'import json,sys; d=json.loads(sys.stdin.read().strip().splitlines()[-1]); print(d["result"] + " | " + d["detail"])'; }
sudo_calls() { journalctl -q --no-pager -o cat _COMM=sudo | grep -c '^ *demo :' || true; }
route() {  # "Clear RAM cache" through the installed panel (POST, demo's secret): prints the JSON answer
  printf 'X-Panescope-Secret: %s\nX-Auth-Email: vm-check@example.test\n' "$(cat /home/demo/.config/panescope/secret)" \
    | curl -s -m 150 -H @- -H 'Origin: http://127.0.0.1:8765' -H 'X-Auth-Email: vm-check@example.test' \
        -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8765/api/system/memory/drop-caches
}
route_audit() { journalctl -q --no-pager -o cat | grep 'vm-check@example.test system.drop_caches' | tail -1; }

echo "== the switch off (the default)"
s=$(state); echo "    $s"
n=$(sudo_calls)
[ "${s%%:*}" = off ] && [ "$n" = 0 ] && ok "switch off: the panel reports off, and the journal holds no sudo call by demo" \
  || bad "switch off: [$s], sudo lines by demo $n"
out=$(route); a=$(route_audit); n=$(sudo_calls)
echo "    $out"
[ "$(field result <<<"$out")" = off ] && [ "$n" = 0 ] && grep -q '"result": "off"' <<<"$a" \
  && ok "switch off: the route answers off, runs no sudo, and is audited" || bad "switch off, the route: [$out], sudo lines $n, audit [$a]"

echo "== the switch on, no helper yet"
printf '\n[system]\nmemory_actions = true\n' >> "$TOML"
restart_panel || bad "restart after the switch: no health"
s=$(state); echo "    $s"
[ "${s%%:*}" = missing ] && ok "switch on without the helper: the panel reports [$s]" || bad "switch on without the helper: [$s]"
d=$(as_demo "$PS" doctor | grep -A3 'Memory actions'); echo "$d" | sed 's/^/    /'
grep -q '^\[WARN\] Memory actions: on, but the helper is missing' <<<"$d" && ok "doctor: on, but the helper is missing" \
  || bad "doctor without the helper: [$(head -1 <<<"$d")]"

echo "== the documented install: the output of \`panescope memory-helper\`, run as root"
as_demo "$PS" memory-helper > /root/memory-helper.sh; rc=$?
sed 's/^/    | /' /root/memory-helper.sh
sh /root/memory-helper.sh; irc=$?
[ "$rc" = 0 ] && [ "$irc" = 0 ] && ok "panescope memory-helper printed the commands, and they ran as root (exit 0)" \
  || bad "install: memory-helper exit $rc, commands exit $irc"
st=$(stat -c '%U:%G %a %n' "$H" "$S" /usr/local/libexec /usr/local /usr /etc/sudoers.d); echo "$st" | sed 's/^/    /'
[ "$(stat -c '%U:%G %a' "$H")" = "root:root 755" ] && [ "$(stat -c '%U:%G %a' "$S")" = "root:root 440" ] \
  && ok "installed files: $H root:root 0755, $S root:root 0440" || bad "installed files: [$st]"
src=$(sed -n "s|^sudo install -D -o root -g root -m 0755 \(.*\) $H\$|\1|p" /root/memory-helper.sh)
[ -n "$src" ] && cmp -s "$H" "$src" && ok "the installed helper is the package's copy byte for byte ($src)" \
  || bad "the installed helper differs from the package's copy [$src]"
[ "$(head -1 "$H")" = "#!/usr/bin/python3 -IS" ] && ok "the helper's first line: #!/usr/bin/python3 -IS (isolated, no site)" \
  || bad "the helper's first line: [$(head -1 "$H")]"
echo "    sudoers file: $(cat "$S")"
visudo -c | sed 's/^/    /'
l=$(sudo -l -U demo); echo "$l" | sed 's/^/    /'
mine=$(grep -F "$H" <<<"$l" | sed 's/^ *//')
[ "$mine" = "(root) NOPASSWD: $H drop-caches" ] \
  && ok "sudo -l -U demo: the helper with drop-caches, nothing else of it [$mine]" || bad "sudo -l -U demo: [$mine]"
sw=$(grep -il swap "$H" "$S" /root/memory-helper.sh)
[ -z "$sw" ] && ! grep -qi swap <<<"$l" && ok "no word about swap in the helper, the sudoers file, sudo -l or the printed commands" \
  || bad "swap is named in: [$sw]"
as_demo sudo -n -l | sed 's/^/    demo$ sudo -n -l: /'

echo "== the refusals by sudo (as demo)"
refused="" ran=""
for args in "$H" "$H swap-in" "$H drop-caches now" "$H drop-caches --x" "$H drop-caches drop-caches" "$H -h" \
            "/bin/sh" "$H swap-in;id" "/usr/bin/python3 -IS $H drop-caches"; do
  # shellcheck disable=SC2086
  o=$(as_demo sudo -n $args </dev/null 2>&1); r=$?
  if [ "$r" = 0 ] || grep -q '"result"' <<<"$o"; then ran="$ran [ran: $args]"; else refused="$refused [$args]"; fi
  echo "    demo\$ sudo -n $args -> exit $r: $(head -1 <<<"$o")"
done
[ -z "$ran" ] && ok "sudo refuses demo (the helper never started):$refused" || bad "sudo let demo run:$ran"
[ ! -e "$STAMP" ] && [ ! -e "$LOCKF" ] && ok "after the refusals no lock and no time stamp exist" \
  || bad "a refusal left $(ls -l "$STAMP" "$LOCKF" 2>&1 | tr '\n' ' ')"

echo "== the refusals by the helper (as root, called directly)"
hbad=""
for args in "" "swap-in" "drop-caches now" "drop-caches --x" "drop-caches drop-caches" "-h" "DROP-CACHES" " drop-caches"; do
  if [ -z "$args" ]; then o=$("$H" 2>&1); r=$?
  elif [ "$args" = " drop-caches" ]; then o=$("$H" " drop-caches" 2>&1); r=$?
  else
    # shellcheck disable=SC2086
    o=$("$H" $args 2>&1); r=$?
  fi
  echo "    root# $H $args -> exit $r: $o"
  [ "$r" = 2 ] && [ "$(field result <<<"$o")" = usage ] || hbad="$hbad [$args: exit $r]"
done
[ -z "$hbad" ] && [ ! -e "$STAMP" ] && ok "the helper refuses every other call as root (exit 2, usage; no time stamp written)" \
  || bad "the helper as root:$hbad $( [ -e "$STAMP" ] && echo '(a time stamp was written)')"

sleep 6
s=$(state); echo "    $s"
[ "${s%%:*}" = ready ] && ok "after the install the panel reports [$s]" || bad "after the install: [$s]"
d=$(as_demo "$PS" doctor | grep 'Memory actions'); echo "    $d"
grep -q '^\[ok  \] Memory actions: ready' <<<"$d" && ok "doctor: ready" || bad "doctor after the install: [$d]"
chmod 0775 "$H"
d=$(as_demo "$PS" doctor | grep 'Memory actions'); echo "    $d"
chmod 0755 "$H"
grep -q '^\[WARN\] Memory actions: .*can be changed by someone other than root' <<<"$d" \
  && ok "doctor warns about a helper the group can write" || bad "doctor with a group-writable helper: [$d]"
calls=$(sudo_calls)
before_probe=$calls

echo "== the action: the cache cleared (demo's file-size limit of 40 bytes, which sudo passes on)"
head -c $((400 * MB)) /dev/urandom > /root/cachefill && cat /root/cachefill > /dev/null
c1=$(cached)
out=$(as_demo prlimit --fsize=40 sudo -n "$H" drop-caches); rc=$?
c2=$(cached)
echo "    $out"
[ "$rc" = 0 ] && [ "$c2" -lt "$c1" ] && [ "$(field result <<<"$out")" = done ] \
  && ok "drop-caches as demo through sudo under prlimit --fsize=40: exit 0, Cached $((c1 / 1024)) MB -> $((c2 / 1024)) MB ($(result_of <<<"$out"))" \
  || bad "drop-caches: exit $rc, Cached $c1 -> $c2 KiB"
python3 -c 'import json,sys; v=json.load(open(sys.argv[1])); assert v["finished"] >= v["started"] > 0' "$STAMP" 2>/dev/null \
  && ok "the time stamp is whole after a run under a 40-byte file-size limit ($(stat -c %s "$STAMP") bytes)" \
  || bad "the time stamp after a run under a file-size limit: [$(cat "$STAMP" 2>&1)]"
fs=$(stat -c '%U:%G %a %n' "$LOCKF" "$STAMP" /run 2>&1); echo "$fs" | sed 's/^/    /'
[ "$(stat -c '%U:%G %a' "$LOCKF")" = "root:root 600" ] && [ "$(stat -c '%U:%G %a' "$STAMP")" = "root:root 600" ] \
  && [ "$(stat -c '%U %a' /run)" = "root 755" ] && ok "the lock and the time stamp: root:root 0600 in /run (root 0755)" \
  || bad "the lock and the time stamp: [$fs]"
echo "    time stamp: $(cat "$STAMP")"
as_demo cat "$STAMP" >/dev/null 2>&1 && bad "demo can read the time stamp" || ok "demo can neither read nor write the time stamp"

echo "== too soon: a second clear inside the interval"
cat /root/cachefill > /dev/null
c1=$(cached)
out=$(helper drop-caches); rc=$?
c2=$(cached)
echo "    $out"
ra=$(field retry_after_s <<<"$out")
[ "$rc" = 4 ] && [ "$(field result <<<"$out")" = "too soon" ] && [ "$ra" -gt 0 ] && [ "$ra" -le 600 ] \
  && [ "$c2" -ge $((c1 * 9 / 10)) ] \
  && ok "too soon (exit 4, retry after $ra s), Cached kept ($((c1 / 1024)) MB -> $((c2 / 1024)) MB): $(result_of <<<"$out")" \
  || bad "too soon: exit $rc, retry_after_s $ra, Cached $c1 -> $c2"

echo "== the route inside the interval: POST /api/system/memory/drop-caches to the installed service"
out=$(route); a=$(route_audit)
echo "    $out"; echo "    audit: $a"
[ "$(field result <<<"$out")" = too_soon ] && [ "$(field retry_after_s <<<"$out")" -gt 0 ] && grep -q '"result": "too_soon"' <<<"$a" \
  && ok "the route inside the interval: too soon, audited [$a]" || bad "the route inside the interval: [$out] audit [$a]"

echo "== busy: root holds the helper's lock"
exec 8<>"$LOCKF"; flock -x 8  # this shell holds it; the helper below runs without fd 8 (runuser, sudo)
out=$(helper drop-caches 8>&-); rc=$?
echo "    $out"
exec 8>&-
flock -n "$LOCKF" true && echo "    the lock is free again" || bad "the lock is still held after the busy check"
[ "$rc" = 3 ] && [ "$(field result <<<"$out")" = busy ] && ok "busy while the lock is held (exit 3): $(result_of <<<"$out")" \
  || bad "busy: exit $rc [$out]"

set_stamp() {  # SECONDS: root sets the stamp's start and end that far back on the boot clock
  python3 - "$STAMP" "$1" <<'PY'
import json, sys, time
p, back = sys.argv[1], float(sys.argv[2])
with open(p) as f:
    v = json.load(f)
t = time.clock_gettime(time.CLOCK_BOOTTIME) - back
v["started"], v["finished"] = t, t
with open(p, "w") as f:
    json.dump(v, f)
PY
}
boot_s() { awk '{print int($1)}' /proc/uptime; }

echo "== a stamp the helper did not write (a start before the boot) fails closed"
cp -p "$STAMP" /root/stamp.keep
set_stamp $(( $(boot_s) + 100 ))
out=$(helper drop-caches); rc=$?
echo "    $out"
[ "$rc" = 1 ] && grep -q 'nothing was cleared' <<<"$out" && ok "a planted stamp: refused (exit 1): $(result_of <<<"$out")" \
  || bad "a planted stamp: exit $rc [$out]"
cp -p /root/stamp.keep "$STAMP"

echo "== once the interval has passed, through the route (the stamp's start set 601 s back; the VM waits until it is that old)"
while [ "$(boot_s)" -lt 620 ]; do sleep 5; done
set_stamp 601
cat /root/cachefill > /dev/null
c1=$(cached)
out=$(route)
c2=$(cached)
a=$(route_audit)
echo "    $out"; echo "    audit: $a"
cb=$(field cached_before <<<"$out"); ca=$(field cached_after <<<"$out")
[ "$(field result <<<"$out")" = done ] && [ "$c2" -lt "$c1" ] && [ "$ca" -lt "$cb" ] && grep -q '"result": "done"' <<<"$a" \
  && ok "the route after the interval: done, Cached $((c1 / 1024)) MB -> $((c2 / 1024)) MB in /proc/meminfo, the answer $((cb / MB)) MB -> $((ca / MB)) MB, audited [$a]" \
  || bad "the route after the interval: [$out], Cached $c1 -> $c2 KiB, audit [$a]"
rm -f /root/cachefill
calls=$(sudo_calls)
echo "    sudo calls by demo in the journal: $calls (before the actions: $before_probe)"

echo "== removal: the output of \`panescope memory-helper --remove\`, run as root"
as_demo "$PS" memory-helper --remove > /root/memory-helper-remove.sh
sed 's/^/    | /' /root/memory-helper-remove.sh
sh /root/memory-helper-remove.sh
s=$(state); echo "    $s"
o=$(as_demo sudo -n "$H" drop-caches 2>&1); r=$?
echo "    demo\$ sudo -n $H drop-caches -> exit $r: $o"
[ ! -e "$H" ] && [ ! -e "$S" ] && [ "${s%%:*}" = missing ] && [ "$r" != 0 ] \
  && ok "removed: no helper, no sudoers file, sudo refuses; the panel reports [$s]" \
  || bad "removal: helper $( [ -e "$H" ] && echo left), sudoers $( [ -e "$S" ] && echo left), sudo exit $r, state [$s]"
sed -i '/^\[system\]$/,$d' "$TOML"; restart_panel >/dev/null
exit 0
