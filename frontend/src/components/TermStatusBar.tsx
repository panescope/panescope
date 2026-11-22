import { useEffect, useState } from "react";
import type { Session } from "../api/types";
import { useInstance } from "../state/instance";

// The tmux status line's information under the browser terminal (the pane-only
// terminal of D23 has no tmux status line):
//   [session] 1:name* 2:name  …  up 3d 4h | host | Sat 08 Nov 00:42 GMT+1 · server 23:42 UTC
// The clocks are the browser's local time and the server's (its zone from /api/instance).
// Tapping a window opens that window's active pane (replaces tmux window switching).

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

/** A zone's short name: the offset ("GMT+4", "GMT-3:30"), and "UTC" for a zero offset. */
function zoneLabel(zone: string): string {
  return /^(GMT|UTC)([+-]0(:00)?)?$/.test(zone) ? "UTC" : zone;
}

/** How much room the bar has: narrow (a phone) drops both dates, medium the server's. */
export type ClockWidth = "narrow" | "medium" | "wide";

/** The bar's clock: the browser's time with its zone, then the server's, labelled:
 * "Sat 08 Nov 00:42 GMT+4 · server Fri 07 Nov 20:42 UTC". The same offset: one time, labelled as
 * both ("00:42 GMT+4 · browser and server"). No server zone (an older backend): the browser's only.
 * Both come from the browser's clock; ``browserZone`` defaults to the browser's own. */
export function barClock(now: Date, serverZone: string | null | undefined, width: ClockWidth, browserZone?: string): string {
  const here = clock(now, width !== "narrow", browserZone);
  const hereText = `${here.time} ${zoneLabel(here.zone)}`;
  if (!serverZone) return hereText;
  const there = clock(now, width === "wide", serverZone);
  if (!there.time) return hereText; // a zone this browser does not know
  if (there.zone === here.zone) return `${hereText} · browser and server`;
  return `${hereText} · server ${there.time} ${zoneLabel(there.zone)}`;
}

/** The clock's tooltip, naming only what ``barClock`` shows. */
export function barTitle(now: Date, serverZone: string | null | undefined, browserZone?: string): string {
  if (!serverZone) return "Your browser's time";
  const there = clock(now, false, serverZone);
  if (!there.time) return `Your browser's time (this browser does not know the server's time zone, ${serverZone})`;
  if (there.zone === clock(now, false, browserZone).zone) return `Your browser's time, the same as the server's (${serverZone})`;
  return `Your browser's time, then the server's (${serverZone})`;
}

/** One clock text in pieces that each stay whole: the browser's time, then "· server …" or "· browser
 * and server", so a bar too narrow for both puts the second on its own line instead of cutting it. */
function ClockText({ text }: { text: string }) {
  const [here, ...rest] = text.split(" · ");
  return (
    <>
      <span className="whitespace-nowrap">{here}</span>
      {rest.length > 0 && (
        <>
          {" "}
          <span className="whitespace-nowrap">· {rest.join(" · ")}</span>
        </>
      )}
    </>
  );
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
  const zone = useInstance()?.timezone ?? null;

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
      {/* whitespace-normal: the group may break between its pieces on a very narrow screen */}
      <span className="ml-auto min-w-0 whitespace-normal pl-3 text-right text-emerald-100">
        {session && <><span className="whitespace-nowrap">up {uptime(session.created, now.getTime() / 1000)} |</span>{" "}</>}
        {host && <><span className="whitespace-nowrap">{host} |</span>{" "}</>}
        <span title={barTitle(now, zone)}>
          <span className="sm:hidden"><ClockText text={barClock(now, zone, "narrow")} /></span>
          <span className="hidden sm:inline lg:hidden"><ClockText text={barClock(now, zone, "medium")} /></span>
          <span className="hidden lg:inline"><ClockText text={barClock(now, zone, "wide")} /></span>
        </span>
      </span>
    </div>
  );
}
