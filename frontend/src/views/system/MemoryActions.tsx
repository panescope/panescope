// "Memory actions" (under the swap numbers): one button, "Clear RAM cache", which runs the root helper's
// one action (POST /api/system/memory/drop-caches). Three states from GET /api/instance's memory_actions:
// off and missing show the button disabled with what it needs; ready asks for confirmation first, naming
// the cached amount and the cost for everyone on the machine, then shows the result in plain words.
import { useState } from "react";
import { Eraser, RotateCw, ShieldAlert } from "lucide-react";
import { errorText } from "../../api/client";
import type { MemoryActions } from "../../api/instance";
import { systemApi, type DropCachesResult } from "../../api/system";
import { formatBytes } from "../../lib/format";
import { refreshInstance, useInstance } from "../../state/instance";

const CARD = "rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-800 dark:bg-slate-900";
const BTN = "inline-flex items-center gap-1.5 rounded-md border px-3 py-1.5 text-sm font-medium disabled:cursor-not-allowed";

type Outcome = { tone: "ok" | "warn" | "bad"; text: string; result: string };

/** The answer in plain words: how much was freed, or the refusal. */
export function outcomeText(r: DropCachesResult): Outcome {
  const cap = (s: string) => (s ? s[0]!.toUpperCase() + s.slice(1) : s);
  if (r.result === "done") {
    if (r.cached_before !== null && r.cached_after !== null) {
      const freed = Math.max(0, r.cached_before - r.cached_after);
      return { tone: "ok", result: r.result, text: `Freed ${formatBytes(freed)}: ${formatBytes(r.cached_before)} cached before, ${formatBytes(r.cached_after)} after.` };
    }
    return { tone: "ok", result: r.result, text: "RAM cache cleared." };
  }
  if (r.result === "too_soon" || r.result === "busy") return { tone: "warn", result: r.result, text: cap(r.detail) + (r.detail.endsWith(".") ? "" : ".") };
  if (r.result === "timed_out") return { tone: "bad", result: r.result, text: cap(r.detail) + "." };
  return { tone: "bad", result: r.result, text: `Not cleared: ${r.detail}` };
}

const TONE = {
  ok: "border-emerald-300 bg-emerald-50 text-emerald-900 dark:border-emerald-900/70 dark:bg-emerald-950/30 dark:text-emerald-100",
  warn: "border-amber-300 bg-amber-50 text-amber-950 dark:border-amber-900/70 dark:bg-amber-950/30 dark:text-amber-100",
  bad: "border-red-300 bg-red-50 text-red-900 dark:border-red-900/70 dark:bg-red-950/30 dark:text-red-100",
};

export function MemoryActionsCard({ pageCache }: { pageCache: number | null | undefined }) {
  const ma = useInstance()?.memory_actions;
  if (!ma) return null; // an older backend
  return (
    <div className={CARD} data-memory-state={ma.state}>
      <h3 className="mb-1.5 text-sm font-semibold">Memory actions</h3>
      {ma.state === "ready" ? <Ready pageCache={pageCache} /> : <NotReady ma={ma} />}
    </div>
  );
}

function NotReady({ ma }: { ma: MemoryActions }) {
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const recheck = async () => {
    setBusy(true);
    setMsg(null);
    try {
      const v = await refreshInstance(true);
      setMsg(v.memory_actions?.state === "ready" ? null : "Still not ready.");
    } catch (e) {
      setMsg(errorText(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <button className={BTN + " border-slate-200 text-slate-400 dark:border-slate-700 dark:text-slate-500"} disabled title="Needs root access: see below">
        <Eraser size={14} /> Clear RAM cache
      </button>
      <div className={"mt-2 rounded-md border px-3 py-2 text-xs " + TONE.warn} role="note">
        <p className="flex items-start gap-1.5 font-medium">
          <ShieldAlert size={14} className="mt-px shrink-0" />
          This action needs root access: a small helper and one sudoers line.
        </p>
        {ma.state === "off" ? (
          <p className="mt-1">
            It is off. To turn it on, run <code className="font-mono">{ma.command}</code> on the server and run the root commands it prints, then
            set <code className="font-mono">[system] memory_actions = true</code> in panescope.toml and restart the panel.
          </p>
        ) : (
          <>
            <p className="mt-1">It is turned on, but the helper is not ready:</p>
            <p className="mt-0.5 font-mono break-words">{ma.detail}</p>
            {!ma.detail.includes(ma.command) && (
              <p className="mt-1">
                <code className="font-mono">{ma.command}</code> on the server prints the root commands that install it.
              </p>
            )}
            <button className="mt-1.5 inline-flex items-center gap-1 rounded border border-amber-400/70 px-2 py-0.5 hover:bg-amber-100 dark:border-amber-800 dark:hover:bg-amber-900/40" onClick={recheck} disabled={busy}>
              <RotateCw size={12} className={busy ? "animate-spin" : ""} /> Check again
            </button>
            {msg && <p className="mt-1 font-medium">{msg}</p>}
          </>
        )}
      </div>
    </>
  );
}

function Ready({ pageCache }: { pageCache: number | null | undefined }) {
  const [asking, setAsking] = useState(false);
  const [running, setRunning] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const run = async () => {
    setAsking(false);
    setRunning(true);
    setOutcome(null);
    try {
      setOutcome(outcomeText(await systemApi.dropCaches()));
    } catch (e) {
      setOutcome({ tone: "bad", result: "request", text: `Not cleared: ${errorText(e)}` });
    } finally {
      setRunning(false);
    }
  };
  const cached = pageCache != null ? formatBytes(pageCache) : null;
  return (
    <>
      <p className="mb-2 text-xs text-slate-500 dark:text-slate-400">
        Drops the kernel's page cache: copies of files kept in RAM to speed up reads. Programs keep their own memory.
      </p>
      {!asking && (
        <button
          className={BTN + " border-slate-300 hover:bg-slate-50 dark:border-slate-700 dark:hover:bg-slate-800"}
          onClick={() => (setAsking(true), setOutcome(null))}
          disabled={running}
        >
          {running ? <RotateCw size={14} className="animate-spin" /> : <Eraser size={14} />} {running ? "Clearing…" : "Clear RAM cache"}
        </button>
      )}
      {asking && (
        <div className={"rounded-md border px-3 py-2 text-sm " + TONE.warn} role="alertdialog" aria-label="Clear the RAM cache?" data-memory-confirm>
          <p className="font-medium">Clear the RAM cache now?</p>
          <p className="mt-1 text-xs">
            {cached ? <><span className="font-semibold">{cached}</span> is cached right now. </> : "How much is cached is not known yet. "}
            Afterwards, disk reads are slower for a while for everyone on this machine, running jobs included. It can be done at most once every 10 minutes.
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <button className={BTN + " border-amber-500 bg-amber-500 text-white hover:bg-amber-600 dark:border-amber-600 dark:bg-amber-600"} onClick={run} autoFocus>
              <Eraser size={14} /> Clear RAM cache
            </button>
            <button className={BTN + " border-slate-300 bg-white text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"} onClick={() => setAsking(false)}>
              Cancel
            </button>
          </div>
        </div>
      )}
      {outcome && (
        <p className={"mt-2 rounded-md border px-3 py-2 text-xs " + TONE[outcome.tone]} role="status" data-memory-result={outcome.result}>
          {outcome.text}
        </p>
      )}
    </>
  );
}
