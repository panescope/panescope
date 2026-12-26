// "Missing dependency" states (P24): what is missing, what it enables, how to
// install it, and a Re-check (GET /api/instance?recheck=1). `compact` is a one-line
// notice with the details behind a toggle; `quiet` is that line in grey, for a part most of the page does without.
import { useState } from "react";
import { ExternalLink, PackageX, RotateCw } from "lucide-react";
import type { FeatureName } from "../api/instance";
import { errorText } from "../api/client";
import { DEPS } from "../lib/deps";
import { refreshInstance, useInstance } from "../state/instance";

// `title`: the part that is missing when it is narrower than the feature (LibreOffice's Calc).
export function MissingDep({ feature, compact = false, quiet = false, detail, extra, title }: { feature: FeatureName; compact?: boolean; quiet?: boolean; detail?: string | null; extra?: React.ReactNode; title?: string }) {
  const inst = useInstance();
  const info = DEPS[feature];
  const why = detail ?? inst?.features[feature]?.detail ?? null;
  const [open, setOpen] = useState(!compact && !quiet);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const recheck = async () => {
    setBusy(true);
    setMsg(null);
    try {
      const v = await refreshInstance(true);
      const f = v.features[feature];
      setMsg(!f?.ok ? "Still missing." : feature === "tmux" && !v.features.tmux.active
        ? "tmux is fine now — restart the panel service to start sessions."
        : "Found it — reload the page to use it.");
    } catch (e) {
      setMsg(errorText(e));
    } finally {
      setBusy(false);
    }
  };
  const tone = quiet
    ? "border-slate-200 bg-white text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300"
    : "border-amber-300 bg-amber-50 text-amber-950 dark:border-amber-900/70 dark:bg-amber-950/30 dark:text-amber-100";
  const soft = quiet ? "text-slate-500 dark:text-slate-400" : "text-amber-800 dark:text-amber-300";
  return (
    <div className={"rounded-lg border px-3 py-2 text-sm " + tone} role="status" data-missing={feature}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <PackageX size={16} className="shrink-0" />
        <span className={quiet ? "font-medium" : "font-semibold"}>{title ?? info.title} not available</span>
        {(open || !quiet) && <span className={soft}>— needed for {info.enables}.</span>}
        <span className="ml-auto flex items-center gap-1">
          {(compact || quiet) && (
            <button className="rounded px-1.5 py-0.5 text-xs underline-offset-2 hover:underline" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
              {open ? "Hide" : "How to fix"}
            </button>
          )}
          <button className={"inline-flex items-center gap-1 rounded border px-2 py-0.5 text-xs " + (quiet ? "border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800" : "border-amber-400/70 hover:bg-amber-100 dark:border-amber-800 dark:hover:bg-amber-900/40")} onClick={recheck} disabled={busy}>
            <RotateCw size={12} className={busy ? "animate-spin" : ""} /> Re-check
          </button>
        </span>
      </div>
      {why && (open || !quiet) && <p className={"mt-1 font-mono text-xs " + soft}>{why}</p>}
      {msg && <p className="mt-1 text-xs font-medium">{msg}</p>}
      {open && (
        <ol className="mt-2 space-y-1.5 text-xs">
          {info.steps.map((s, i) => (
            <li key={i}>
              {s.href ? (
                <a href={s.href} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 underline underline-offset-2">
                  {s.text} <ExternalLink size={11} />
                </a>
              ) : (
                <span>{s.text}</span>
              )}
              {s.cmd && <pre className={"mt-0.5 overflow-x-auto whitespace-pre rounded px-2 py-1 font-mono text-[11px] dark:bg-black/30 " + (quiet ? "bg-slate-100" : "bg-amber-100/80 text-amber-950 dark:text-amber-100")}>{s.cmd}</pre>}
            </li>
          ))}
          {extra}
        </ol>
      )}
    </div>
  );
}

/** True when the instance says ``feature`` is unavailable (unknown instance = assume fine). */
export function useMissing(feature: FeatureName): boolean {
  const inst = useInstance();
  return inst ? !inst.features[feature]?.ok : false;
}
