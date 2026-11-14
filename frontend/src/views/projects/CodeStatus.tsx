// D83: "VS Code: in use · 1.8 GB" / "idle 25 min · 1.8 GB" in the Projects header,
// with Stop. Desktop only (hidden below md), like the "Open in VS Code" buttons.
import { useCallback, useEffect, useState } from "react";
import { useInstance } from "../../state/instance";
import { Square } from "lucide-react";
import { codeApi, type CodeStatus as Status } from "../../api/code";
import { errorText } from "../../api/client";
import { Modal } from "../../components/Modal";
import { formatBytes } from "../../lib/format";
import { useTicker } from "../../hooks/useTabVisible";

export function CodeStatus() {
  const tick = useTicker(15_000);
  const [st, setSt] = useState<Status | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const load = useCallback(() => {
    codeApi.status().then(setSt, () => setSt(null));
  }, []);
  const inst = useInstance();
  const off = !!inst && !inst.features.vscode.ok;
  useEffect(() => {
    if (!off) load();
  }, [load, tick, off]);
  if (off) {
    return (
      <span className="hidden items-center gap-1 text-xs text-slate-500 md:inline-flex dark:text-slate-400" title={inst?.features.vscode.detail ?? undefined}>
        <span className="inline-block h-2 w-2 rounded-full bg-slate-300 dark:bg-slate-600" /> VS Code: {inst?.features.vscode.enabled === false ? "off" : "not installed"}
      </span>
    );
  }
  if (!st) return null;
  const left = st.idle_s === null ? null : Math.max(0, st.idle_stop_s - st.idle_s);
  const state = !st.running ? "stopped" : st.idle_s === null ? "in use" : `idle ${dur(st.idle_s)}, stops in ${dur(left ?? 0)}`;
  const idleH = Math.round(st.idle_stop_s / 360) / 10;
  const title = st.running
    ? `VS Code server ${st.commit?.slice(0, 7) ?? ""}; stops after ${idleH} h without an open tab` +
      (st.folders.length ? `\nOpen: ${st.folders.join(", ")}` : "")
    : "VS Code server is stopped; it starts when you open a project in VS Code";
  return (
    <span className="hidden items-center gap-1 text-xs text-slate-500 md:inline-flex dark:text-slate-400" title={title}>
      <span className={"inline-block h-2 w-2 rounded-full " + (st.running ? "bg-emerald-500" : "bg-slate-400")} />
      VS Code: {state}
      {st.running && st.rss ? ` · ${formatBytes(st.rss)}` : ""}
      {st.running && (
        <button className="icon-btn h-6 w-6" onClick={() => setConfirm(true)} title="Stop the VS Code server" aria-label="Stop the VS Code server">
          <Square size={12} />
        </button>
      )}
      {confirm && (
        <Modal title="Stop VS Code?" onClose={() => (setConfirm(false), setErr(null))}>
          <p className="text-sm">
            Closes every open editor tab and ends programs running in VS Code terminals. Unsaved
            changes in the browser are kept by VS Code and come back on the next open. tmux sessions are not affected.
          </p>
          {err && <p className="mt-2 text-sm text-red-600 dark:text-red-400">{err}</p>}
          <div className="mt-4 flex justify-end gap-2">
            <button className="btn h-9" onClick={() => (setConfirm(false), setErr(null))}>
              Cancel
            </button>
            <button
              className="btn h-9 border-red-300 text-red-700 dark:border-red-800 dark:text-red-400"
              onClick={() =>
                codeApi.stop().then(
                  () => (setConfirm(false), load()),
                  (e) => setErr(errorText(e)),
                )
              }
            >
              Stop
            </button>
          </div>
        </Modal>
      )}
    </span>
  );
}

function dur(s: number): string {
  if (s < 60) return "<1 min";
  const m = Math.round(s / 60);
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60 ? `${m % 60} min` : ""}`.trim();
}
