import { useEffect, useState } from "react";
import type { Session } from "../api/types";

// The tmux status line's information under the browser terminal (the pane-only
// terminal of D23 has no tmux status line):
//   [session] 1:name* 2:name  …  up 3d 4h | host | Sat 08 Nov 00:42 GMT+1
// The clock is the browser's local time. Tapping a window opens that window's
// active pane (replaces tmux window switching).

/** A session's age: "3d 4h", "2h 15m", "7m". */
export function uptime(createdS: number, nowS: number): string {
  const s = Math.max(0, Math.floor(nowS - createdS));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d > 0 ? `${d}d ${h}h` : h > 0 ? `${h}h ${m}m` : `${m}m`;
}

/** The clock: "Sat 08 Nov 00:42" (or "00:42" without the date) and the zone, such as "GMT+1".
 * `timeZone` defaults to the browser's own. */
export function clock(now: Date, withDate: boolean, timeZone?: string): { time: string; zone: string } {
  try {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZoneName: "shortOffset",
      ...(withDate ? { weekday: "short", day: "2-digit", month: "short" } : {}),
    }).formatToParts(now);
    const get = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
    const hm = `${get("hour")}:${get("minute")}`;
    return { time: withDate ? `${get("weekday")} ${get("day")} ${get("month")} ${hm}` : hm, zone: get("timeZoneName") };
  } catch {
    return { time: "", zone: "" };
  }
}

type Props = {
  session: Session | null;
  paneId: string;
  host: string | null;
  onOpenPane: (paneId: string) => void;
};

export function TermStatusBar({ session, paneId, host, onOpenPane }: Props) {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const t = window.setInterval(() => setNow(new Date()), 15_000); // tmux status-interval 15
    return () => window.clearInterval(t);
  }, []);
  const cur = session?.windows.find((w) => w.panes.some((p) => p.id === paneId));

  return (
    <div className="flex flex-wrap items-center gap-x-2 whitespace-nowrap border-t border-slate-800 bg-emerald-700/90 px-2 py-0.5 font-mono text-[11px] leading-5 text-emerald-50 [scrollbar-width:none]">
      {session && <span className="font-semibold">[{session.name}]</span>}
      {session?.windows.map((w) => {
        const target = w.panes.find((p) => p.active) ?? w.panes[0];
        const here = w.id === cur?.id;
        return (
          <button
            key={w.id}
            type="button"
            disabled={!target || here}
            onClick={() => target && onOpenPane(target.id)}
            title={here ? "This window" : `Open window ${w.index} (its active pane)`}
            className={"rounded px-1 " + (here ? "bg-emerald-950/50 font-semibold" : "hover:bg-emerald-600")}
          >
            {w.index}:{w.name}
            {w.active ? "*" : ""}
            {w.zoomed ? "Z" : ""}
          </button>
        );
      })}
      <span className="ml-auto pl-3 text-emerald-100">
        {session && <>up {uptime(session.created, now.getTime() / 1000)} | </>}
        {host && <>{host} | </>}
        <span className="hidden sm:inline">{clock(now, true).time}</span>
        <span className="sm:hidden">{clock(now, false).time}</span> {clock(now, false).zone}
      </span>
    </div>
  );
}
