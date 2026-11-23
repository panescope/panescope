#!/usr/bin/env bash
# The file viewer's headless check: invented samples, a dev backend on a private tmux socket that
# serves the built SPA (frontend/dist), check.py at desktop and phone width, then everything stopped.
#
#   deploy/viewer-check/run.sh OUT_DIR [PORT] [CHECK]   (build first: cd frontend && npm run build)
#
# CHECK: "check" (the default: images, video, audio, "cannot show"), "table" (CSV and TSV),
# "functions" (the table's filters, search, statistics and large files; about 400 MB of samples),
# "sheet" (Excel workbooks), "docx" (Word documents, a hostile one included),
# "raster" (TIFF and HEIC, and hostile files of both), "convert" (old .doc and .xls through
# LibreOffice in the sandbox; needs LibreOffice and bwrap here), "pdf" (PDFs drawn by poppler in
# the sandbox, hostile ones included; needs poppler and bwrap here), "html" (HTML files drawn with
# scripts off, and Run: the API refused from the run tab, no network before Accept) or "video" (mkv, avi and codecs
# the browser lacks, streamed through ffmpeg in the sandbox; needs ffmpeg and bwrap here, and Google
# Chrome for H.264; it waits once for a paused stream's 60 s, so it takes several minutes).
#
# Env: PYTHON, a Python with Playwright (default python3; with Pillow for "raster"); Chromium from
# ~/.cache/ms-playwright unless PANESCOPE_CHROME names one. Needs ffmpeg for the samples, and
# ImageMagick with HEIC for "raster".
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$(mkdir -p "$1" && cd "$1" && pwd)"
PORT="${2:-8791}"
PY="${PYTHON:-python3}"
CHECK="$ROOT/deploy/viewer-check/${3:-check}.py"
[[ -f "$CHECK" ]] || { echo "no check named ${3:-check}" >&2; exit 2; }
# "html" puts its own proxy (nginx's part: the secret on every request) on PORT+1, the browser's origin
ORIGIN_PORT="$PORT"; [[ "${3:-check}" == html ]] && ORIGIN_PORT=$((PORT + 1))
[[ -f "$ROOT/frontend/dist/index.html" ]] || { echo "no frontend/dist: run npm run build first" >&2; exit 2; }
WORK="$(mktemp -d)"
SOCK="panescope-viewercheck-$PORT"
cleanup() {
  [[ -n "${PID:-}" ]] && kill "$PID" 2>/dev/null && wait "$PID" 2>/dev/null || true
  PANESCOPE_TMUX_SOCKET="$SOCK" "$ROOT/bin/dev-backend" --stop >/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

"$PY" "$CHECK" samples "$WORK/roots"
mkdir -p "$WORK/state"
cat > "$WORK/panescope.toml" <<EOF
[projects]
roots = [{ name = "Projects", path = "$WORK/roots/projects" }, { name = "other", path = "$WORK/roots/other" }]
[paths]
state_dir = "$WORK/state"
[web]
static_dir = "$ROOT/frontend/dist"
[storage]
enabled = false
[recorder]
enabled = false
[vscode]
enabled = false
EOF
PANESCOPE_CONFIG="$WORK/panescope.toml" PANESCOPE_TMUX_SOCKET="$SOCK" XDG_STATE_HOME="$WORK/state" \
  PANESCOPE_ALLOWED_ORIGIN="http://127.0.0.1:$ORIGIN_PORT" "$ROOT/bin/dev-backend" "$PORT" >"$OUT/backend.log" 2>&1 &
PID=$!
for _ in $(seq 60); do curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break; sleep 0.5; done
"$PY" "$CHECK" run "http://127.0.0.1:$PORT" "$ROOT/data/dev.env" "$OUT" "$WORK/roots"
