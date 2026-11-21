// Alarm badge state (D33), mutes and the red bar's close: pure, so it is unit-tested.
import type { Alarm, AlarmMute, Alarms } from "../api/system";
import { storageGet, storageSet } from "../lib/storage";

export type AlarmLevel = "none" | "warning" | "critical";
export type BadgeState = { level: AlarmLevel; count: number; muted: number; banner: Alarm[] };

/** Muted for the whole instance (the server lays its mutes over the answer). */
export const isMuted = (a: Alarm): boolean => !!a.mute;

/** Badge: the active count without muted alarms; red if any CRITICAL, amber if any WARNING.
 *  Banner: the CRITICALs that are not muted. */
export function badgeState(a: Alarms | null): BadgeState {
  if (!a) return { level: "none", count: 0, muted: 0, banner: [] };
  const loud = a.active.filter((x) => !isMuted(x));
  const crit = loud.filter((x) => x.status === "CRITICAL");
  const warn = loud.filter((x) => x.status === "WARNING");
  // Trust the active list; counts (muted alarms left out) is a fallback when the list is truncated or empty.
  const nCrit = Math.max(crit.length, a.counts?.critical ?? 0);
  const nWarn = Math.max(warn.length, a.counts?.warning ?? 0);
  const level: AlarmLevel = nCrit > 0 ? "critical" : nWarn > 0 ? "warning" : "none";
  return { level, count: nCrit + nWarn, muted: a.active.length - loud.length, banner: crit };
}

/** Active alarms in display order: CRITICAL first, then newest first. */
export function sortActive(active: Alarm[]): Alarm[] {
  return [...active].sort((a, b) => (a.status === b.status ? b.since - a.since : a.status === "CRITICAL" ? -1 : 1));
}

/** Netdata alarm names are snake_case ids; make them readable. */
export function alarmTitle(name: string): string {
  return name.replace(/_/g, " ");
}

// ---------------------------------------------------------------- mutes

export type MutedItem = { name: string; chart: string; until: number | null; alarm: Alarm | null };

const cmp = (x: string, y: string) => (x < y ? -1 : x > y ? 1 : 0);

/** Every mute held, with its active alarm when there is one; from the server's list, else (an older
 *  answer) from the active alarms' own marks. Sorted by name, then chart. */
export function mutedItems(a: Alarms | null): MutedItem[] {
  if (!a) return [];
  const byKey = new Map(a.active.map((x) => [`${x.name}\0${x.chart}`, x]));
  const src: Pick<AlarmMute, "name" | "chart" | "until">[] =
    a.mutes ?? a.active.filter(isMuted).map((x) => ({ name: x.name, chart: x.chart, until: x.mute?.until ?? null }));
  return src
    .map((m) => ({ name: m.name, chart: m.chart, until: m.until, alarm: byKey.get(`${m.name}\0${m.chart}`) ?? null }))
    .sort((x, y) => cmp(x.name, y.name) || cmp(x.chart, y.chart));
}

export type MuteDuration = "1h" | "8h" | "1d" | null;
export const MUTE_CHOICES: { duration: MuteDuration; label: string }[] = [
  { duration: null, label: "Until I unmute" },
  { duration: "1h", label: "1 hour" },
  { duration: "8h", label: "8 hours" },
  { duration: "1d", label: "1 day" },
];

/** "until unmuted", "until 14:05" (today) or "until Sat 14:05". */
export function muteUntilText(until: number | null, now: Date = new Date()): string {
  if (until == null) return "until unmuted";
  const d = new Date(until * 1000);
  const hm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === now.toDateString() ? `until ${hm}` : `until ${d.toLocaleDateString([], { weekday: "short" })} ${hm}`;
}

// ---------------------------------------------------------------- the red bar's close (this browser only)

export const BANNER_KEY = "panescope.alarmBanner.v1";
const MAX_CLOSED = 100;

/** A critical alarm as the bar showed it: a new turn to CRITICAL (a new `since`) counts as a new alarm. */
export const bannerKey = (a: Alarm): string => `${a.name}\0${a.chart}\0${a.since}`;

/** The bar shows while any critical alarm is not among those it showed when it was closed. */
export const bannerShown = (banner: Alarm[], closed: readonly string[]): boolean => banner.some((a) => !closed.includes(bannerKey(a)));

export function parseClosed(raw: string | null): string[] {
  try {
    const v: unknown = raw ? JSON.parse(raw) : [];
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string").slice(0, MAX_CLOSED) : [];
  } catch {
    return [];
  }
}

export const readClosed = (): string[] => parseClosed(storageGet(BANNER_KEY));

/** Close the bar for exactly the critical alarms it shows now. */
export function writeClosed(banner: Alarm[]): string[] {
  const keys = banner.map(bannerKey).slice(0, MAX_CLOSED);
  storageSet(BANNER_KEY, JSON.stringify(keys));
  return keys;
}
