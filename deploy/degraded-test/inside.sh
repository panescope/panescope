#!/usr/bin/env bash
# Runs inside the container as `demo`. $1 = the tmux binary for [tmux] bin.
set -euo pipefail
TMUX_BIN="$1"
mkdir -p ~/.config/panescope ~/.panescope ~/Projects
cp -r /seed/Projects/. ~/Projects/
( umask 077; printf '%s\n' "$SECRET" > ~/.config/panescope/secret )
unset SECRET
cat > ~/.config/panescope/panescope.toml <<TOML
[instance]
name = "degraded"
[server]
origin = "http://127.0.0.1:${PORT}"
secret_file = "~/.config/panescope/secret"
[web]
static_dir = "/dist"
[tmux]
bin = "${TMUX_BIN}"
[projects]
state_file = "~/.panescope/projects.json"
[storage]
dir = "~/.panescope/storage"
[recorder]
db = "~/.panescope/recorder.sqlite"
TOML
if "$TMUX_BIN" -V | grep -q ' 3\.8'; then
  # A session so the wall has something to show.
  "$TMUX_BIN" new-session -d -s demo -c ~/Projects/webapp -x 160 -y 40
  "$TMUX_BIN" send-keys -t demo 'echo hello from the degraded box; ls' Enter
fi
cd /app
# 0.0.0.0 inside the container's own network namespace only: run.sh publishes the port
# on the host's 127.0.0.1. The D8 secret is required on every request.
exec python -m uvicorn panescope.main:app --host 0.0.0.0 --port "$PORT" --workers 1 --log-level info
