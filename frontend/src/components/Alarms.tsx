import { lazy, Suspense, useState } from "react";
import { Bell, OctagonAlert } from "lucide-react";
import type { Alarms } from "../api/system";
import { alarmTitle, badgeState } from "../state/alarms";

// The list (and the modal) load on first open; the badge and banner are in the shell.
const AlarmList = lazy(() => import("./AlarmList"));

/** Header badge (every view): count, amber for WARNING, red for CRITICAL; opens the list. */
export function AlarmBadge({ alarms, error }: { alarms: Alarms | null; error: string | null }) {
  const [open, setOpen] = useState(false);
  const st = badgeState(alarms);
  const label =
    st.level === "none" ? (error && !alarms ? "Alarms unavailable" : "No active alarms") : `${st.count} active alarm${st.count === 1 ? "" : "s"}`;
  return (
    <>
      <button className="icon-btn relative" onClick={() => setOpen(true)} title={label} aria-label={label}>
        <Bell size={18} className={st.level === "none" ? "" : st.level === "critical" ? "text-red-600 dark:text-red-400" : "text-amber-600 dark:text-amber-400"} />
        {st.count > 0 && (
          <span
            className={
              "absolute right-0.5 top-0.5 min-w-[1.05rem] rounded-full px-1 text-center text-[10px] font-bold leading-[1.05rem] " +
              (st.level === "critical" ? "bg-red-600 text-white" : "bg-amber-400 text-amber-950")
            }
            data-testid="alarm-count"
          >
            {st.count}
          </span>
        )}
      </button>
      {open && (
        <Suspense fallback={null}>
          <AlarmList alarms={alarms} error={error} onClose={() => setOpen(false)} />
        </Suspense>
      )}
    </>
  );
}

/** Full-width banner, only while a CRITICAL alarm is active (D33). */
export function CriticalBanner({ alarms }: { alarms: Alarms | null }) {
  const crit = badgeState(alarms).banner;
  if (!crit.length) return null;
  return (
    <div className="border-b border-red-800 bg-red-600 px-3 py-2 text-white dark:bg-red-800" role="alert">
      <div className="mx-auto flex max-w-[1920px] items-start gap-2 text-sm">
        <OctagonAlert size={18} className="mt-px shrink-0" />
        <div className="min-w-0">
          <span className="font-bold">Critical: </span>
          {crit.map((a, i) => (
            <span key={a.id}>
              {i > 0 && " · "}
              {alarmTitle(a.name)} <span className="opacity-80">({a.chart}{a.value ? `, ${a.value}` : ""})</span>
            </span>
          ))}
        </div>
      </div>
    </div>
  );
}
