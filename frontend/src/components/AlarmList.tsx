// Alarm list (D33): active alarms, the muted ones, then the last 24 h of transitions. Lazy chunk.
import { useState } from "react";
import { createPortal } from "react-dom";
import { BellOff, BellRing } from "lucide-react";
import { muteAlarm, unmuteAlarm } from "../api/alarms";
import type { Alarm, Alarms } from "../api/system";
import { formatAge } from "../lib/format";
import { alarmTitle, isMuted, MUTE_CHOICES, type MuteDuration, mutedItems, muteUntilText, sortActive } from "../state/alarms";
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

const SMALL_BTN = "inline-flex shrink-0 items-center gap-1 rounded border border-slate-300 px-1.5 py-0.5 text-xs hover:bg-slate-100 disabled:opacity-50 dark:border-slate-600 dark:hover:bg-slate-800";

function AlarmBody({ a, now }: { a: Alarm; now: number }) {
  return (
    <>
      <p className="mt-1 text-xs text-slate-600 dark:text-slate-400">{a.info}</p>
      <p className="mt-0.5 break-all font-mono text-[11px] text-slate-500">
        {a.chart}
        {a.value ? ` · ${a.value}` : ""}
        <span className="font-sans" title={new Date(a.since * 1000).toLocaleString()}>
          {" · "}
          {formatAge(now - a.since)}
        </span>
      </p>
    </>
  );
}

export default function AlarmList({ alarms, error, onClose, onChanged }: { alarms: Alarms | null; error: string | null; onClose: () => void; onChanged?: () => void }) {
  const now = Date.now() / 1000;
  const all = alarms ? sortActive(alarms.active) : [];
  const active = all.filter((a) => !isMuted(a));
  const muted = mutedItems(alarms);
  const [choosing, setChoosing] = useState<string | null>(null); // the alarm whose mute choices are open
  const [busy, setBusy] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const key = (name: string, chart: string) => `${name}\0${chart}`;

  async function act(k: string, call: () => Promise<unknown>) {
    setBusy(k);
    setActionError(null);
    try {
      await call();
      setChoosing(null);
      onChanged?.();
    } catch (e) {
      setActionError(String((e as Error)?.message ?? e));
    } finally {
      setBusy(null);
    }
  }
  const mute = (a: Alarm, d: MuteDuration) => act(key(a.name, a.chart), () => muteAlarm(a.name, a.chart, d));
  const unmute = (name: string, chart: string) => act(key(name, chart), () => unmuteAlarm(name, chart));

  // Portaled to <body>: the sticky header's backdrop-filter would otherwise be the
  // containing block of the modal's position: fixed.
  return createPortal(
    <Modal title="Alarms" onClose={onClose}>
      {!alarms ? (
        <p className="text-sm text-slate-500">{error ? `Could not load alarms: ${error}` : "Loading…"}</p>
      ) : (
        <div className="space-y-4 text-sm">
          {alarms.mutes_warning && <p className="rounded border border-amber-400 bg-amber-50 p-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">{alarms.mutes_warning}</p>}
          {actionError && <p className="rounded border border-red-400 bg-red-50 p-2 text-xs text-red-800 dark:bg-red-950/40 dark:text-red-200">{actionError}</p>}
          <section>
            <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500" data-testid="alarms-active-heading">
              Active ({active.length}){muted.length > 0 ? ` · ${muted.length} muted` : ""}
            </h3>
            {active.length === 0 ? (
              <p className="text-slate-500">{muted.length ? "Nothing active that is not muted." : "Nothing active."}</p>
            ) : (
              <ul className="space-y-2">
                {active.map((a) => {
                  const k = key(a.name, a.chart);
                  return (
                    <li key={a.id} className="rounded-lg border border-slate-200 p-2.5 dark:border-slate-700" data-alarm={a.name}>
                      <div className="flex items-center gap-2">
                        <StatusPill s={a.status} />
                        <span className="min-w-0 flex-1 truncate font-medium">{alarmTitle(a.name)}</span>
                        <button className={SMALL_BTN} disabled={busy === k} onClick={() => setChoosing(choosing === k ? null : k)} aria-expanded={choosing === k} title="Mute for everyone on this instance">
                          <BellOff size={12} /> Mute
                        </button>
                      </div>
                      {choosing === k && (
                        <div className="mt-2 flex flex-wrap items-center gap-1.5" role="group" aria-label="Mute for">
                          <span className="text-xs text-slate-500">Mute for everyone:</span>
                          {MUTE_CHOICES.map((c) => (
                            <button key={c.label} className={SMALL_BTN} disabled={busy === k} onClick={() => void mute(a, c.duration)}>
                              {c.label}
                            </button>
                          ))}
                        </div>
                      )}
                      <AlarmBody a={a} now={now} />
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
          {muted.length > 0 && (
            <section>
              <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-slate-500">Muted ({muted.length})</h3>
              <ul className="space-y-2">
                {muted.map((m) => {
                  const k = key(m.name, m.chart);
                  return (
                    <li key={k} className="rounded-lg border border-dashed border-slate-300 p-2.5 text-slate-500 dark:border-slate-700" data-muted-alarm={m.name}>
                      <div className="flex items-center gap-2">
                        {m.alarm ? <span className="opacity-60"><StatusPill s={m.alarm.status} /></span> : <StatusPill s="not active" />}
                        <span className="min-w-0 flex-1 truncate font-medium">{alarmTitle(m.name)}</span>
                        <span className="shrink-0 text-xs">{muteUntilText(m.until)}</span>
                        <button className={SMALL_BTN} disabled={busy === k} onClick={() => void unmute(m.name, m.chart)}>
                          <BellRing size={12} /> Unmute
                        </button>
                      </div>
                      {m.alarm ? <div className="opacity-70"><AlarmBody a={m.alarm} now={now} /></div> : <p className="mt-0.5 break-all font-mono text-[11px]">{m.chart}</p>}
                    </li>
                  );
                })}
              </ul>
            </section>
          )}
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
