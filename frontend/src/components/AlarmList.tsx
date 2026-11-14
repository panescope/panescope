// Alarm list (D33): active alarms, then the last 24 h of transitions. Lazy chunk.
import { createPortal } from "react-dom";
import type { Alarms } from "../api/system";
import { formatAge } from "../lib/format";
import { alarmTitle, sortActive } from "../state/alarms";
import { Modal } from "./Modal";

const STATUS_CLS: Record<string, string> = {
  CRITICAL: "bg-red-600 text-white",
  WARNING: "bg-amber-400 text-amber-950",
  CLEAR: "bg-emerald-600/15 text-emerald-700 dark:text-emerald-300",
};

function StatusPill({ s }: { s: string }) {
  return (
    <span className={"inline-flex shrink-0 items-center rounded px-1.5 py-px text-[10px] font-bold uppercase " + (STATUS_CLS[s] ?? "bg-slate-200 text-slate-700 dark:bg-slate-700 dark:text-slate-200")}>
      {s.toLowerCase()}
    </span>
  );
}

export default function AlarmList({ alarms, error, onClose }: { alarms: Alarms | null; error: string | null; onClose: () => void }) {
  const now = Date.now() / 1000;
  const active = alarms ? sortActive(alarms.active) : [];
  // Portaled to <body>: the sticky header's backdrop-filter would otherwise be the
  // containing block of the modal's position: fixed.
  return createPortal(
    <Modal title="Alarms" onClose={onClose}>
      {!alarms ? (
        <p className="text-sm text-slate-500">{error ? `Could not load alarms: ${error}` : "Loading…"}</p>
      ) : (
        <div className="space-y-4 text-sm">
          <section>
            <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">Active ({active.length})</h3>
            {active.length === 0 ? (
              <p className="text-slate-500">Nothing active.</p>
            ) : (
              <ul className="space-y-2">
                {active.map((a) => (
                  <li key={a.id} className="rounded-lg border border-slate-200 p-2.5 dark:border-slate-700">
                    <div className="flex items-center gap-2">
                      <StatusPill s={a.status} />
                      <span className="min-w-0 flex-1 truncate font-medium">{alarmTitle(a.name)}</span>
                      <span className="shrink-0 text-xs text-slate-500" title={new Date(a.since * 1000).toLocaleString()}>
                        {formatAge(now - a.since)}
                      </span>
                    </div>
                    <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">{a.info}</p>
                    <p className="mt-0.5 break-all font-mono text-[11px] text-slate-500">
                      {a.chart}
                      {a.value ? ` · ${a.value}` : ""}
                    </p>
                  </li>
                ))}
              </ul>
            )}
          </section>
          <section>
            <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">Last 24 h</h3>
            {alarms.log.length === 0 ? (
              <p className="text-slate-500">No transitions.</p>
            ) : (
              <ul className="divide-y divide-slate-200 dark:divide-slate-800">
                {alarms.log.map((e) => (
                  <li key={e.unique_id} className="flex items-start gap-2 py-1.5">
                    <span className="w-9 shrink-0 pt-px text-right text-xs tabular-nums text-slate-500" title={new Date(e.when * 1000).toLocaleString()}>
                      {formatAge(now - e.when)}
                    </span>
                    <StatusPill s={e.status} />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{alarmTitle(e.name)}</span>
                      <span className="block truncate font-mono text-[11px] text-slate-500">
                        {e.old_status.toLowerCase()} → {e.status.toLowerCase()} · {e.chart}
                        {e.value ? ` · ${e.value}` : ""}
                      </span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </div>
      )}
    </Modal>,
    document.body,
  );
}
