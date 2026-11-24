#!/usr/bin/env bash
# P26 degraded-host check: the panel in a container without Netdata, GPU, docker, git
# and VS Code, the SPA served by the backend itself ([web] static_dir, P23).
#   deploy/degraded-test/run.sh [new|old]   new = tmux 3.8 (default), old = distro tmux 3.5a
#   deploy/degraded-test/run.sh stop
# Then: python3 deploy/degraded-test/check.py <out-dir>   (Playwright, reads .work/secret)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); repo=$(cd "$here/../.." && pwd)
NAME=panescope-degraded PORT=8790 work="$here/.work"
case "${1:-new}" in
  stop) docker rm -f "$NAME" >/dev/null 2>&1 || true; rm -rf "$work"; exit 0 ;;
  new) TMUX_BIN=/opt/tmux-3.8/bin/tmux ;;
  old) TMUX_BIN=tmux ;;
  *) echo "usage: $0 [new|old|stop]" >&2; exit 2 ;;
esac
[ -f "$repo/frontend/dist/index.html" ] || { echo "build the frontend first (cd frontend && npm run build)" >&2; exit 1; }
[ -x "$HOME/.local/opt/tmux-3.8/bin/tmux" ] || { echo "needs the tmux 3.8 build in ~/.local/opt/tmux-3.8" >&2; exit 1; }
cp "$repo/backend/requirements.txt" "$here/requirements.txt"
docker build -q -t "$NAME" "$here" >/dev/null
rm -f "$here/requirements.txt"
docker rm -f "$NAME" >/dev/null 2>&1 || true

rm -rf "$work"; mkdir -p "$work/seed/Projects"
P="$work/seed/Projects"
mkdir -p "$P/webapp" "$P/notes" "$P/Teaching/ml" "$P/Teaching/db"
printf '# webapp\n\nA demo project with a compose file and a git repo.\n' > "$P/webapp/README.md"
printf 'services:\n  web:\n    image: nginx\n' > "$P/webapp/compose.yaml"
git -C "$P/webapp" init -q
git -C "$P/webapp" -c user.email=demo@example.test -c user.name=demo commit -q --allow-empty -m init
printf '# ml\n' > "$P/Teaching/ml/README.md"; printf '# db\n' > "$P/Teaching/db/README.md"
chmod -R a+rX "$work/seed"
( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$work/secret" )

docker run -d --name "$NAME" -p "127.0.0.1:$PORT:$PORT" \
  -e PORT="$PORT" -e SECRET="$(cat "$work/secret")" -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$repo/backend:/app:ro" -v "$repo/frontend/dist:/dist:ro" -v "$work/seed:/seed:ro" \
  -v "$here/inside.sh:/inside.sh:ro" -v "$HOME/.local/opt/tmux-3.8:/opt/tmux-3.8:ro" \
  "$NAME" bash /inside.sh "$TMUX_BIN" >/dev/null

for _ in $(seq 1 60); do
  # the secret proves the proxy, an identity header the user: the gate refuses the secret alone
  if printf 'X-Panescope-Secret: %s\nX-Auth-Email: dev@localhost\n' "$(cat "$work/secret")" \
      | curl -sf -H @- "http://127.0.0.1:$PORT/api/health" >/dev/null; then
    echo "panescope-degraded ($1) up on http://127.0.0.1:$PORT"; exit 0
  fi
  sleep 1
done
docker logs --tail 40 "$NAME"; exit 1
