#!/usr/bin/env bash
# A login shell in a running test VM of this cache (the throwaway key from the cache, the pinned
# host key; debian has sudo, demo has not):
#   deploy/test-vm/ssh.sh [NAME] demo|debian 'command'
# Without NAME it takes the only VM of this cache whose ssh port answers; with more than one up,
# name it (run.sh list). It reads the VM's ports from its run directory.
set -uo pipefail
. "$(dirname "$0")/lib.sh"
name=""
[ $# -ge 1 ] && [[ $1 == "$PREFIX"* ]] && { name=$1; shift; }
[ $# -ge 2 ] || die "usage: $0 [NAME] demo|debian COMMAND"
if [ -z "$name" ]; then
  up=()
  for n in $(run_names); do
    use_run "$n"
    [ -n "$SSH_PORT" ] && ss -Hltn "sport = :$SSH_PORT" | grep -q . && up+=("$n")
  done
  [ ${#up[@]} = 1 ] || die "${#up[@]} test VMs of $CACHE are up${up[*]:+ (${up[*]})}; name one: $0 NAME demo|debian COMMAND"
  name=${up[0]}
fi
check_cm_path
use_run "$name"   # dies on a name that is not a test VM's
[ -d "$run_dir" ] || die "$name has no run directory in $CACHE"
vssh "$@"
