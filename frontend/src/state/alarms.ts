// Alarm badge state (D33): pure, so it is unit-tested.
import type { Alarm, Alarms } from "../api/system";

export type AlarmLevel = "none" | "warning" | "critical";
export type BadgeState = { level: AlarmLevel; count: number; banner: Alarm[] };

/** Badge: total active count; red if any CRITICAL, amber if any WARNING. Banner: the CRITICALs. */
export function badgeState(a: Alarms | null): BadgeState {
  if (!a) return { level: "none", count: 0, banner: [] };
  const crit = a.active.filter((x) => x.status === "CRITICAL");
  const warn = a.active.filter((x) => x.status === "WARNING");
  // Trust the active list; counts is a fallback when the list is truncated or empty.
  const nCrit = Math.max(crit.length, a.counts?.critical ?? 0);
  const nWarn = Math.max(warn.length, a.counts?.warning ?? 0);
  const level: AlarmLevel = nCrit > 0 ? "critical" : nWarn > 0 ? "warning" : "none";
  return { level, count: nCrit + nWarn, banner: crit };
}

/** Active alarms in display order: CRITICAL first, then newest first. */
export function sortActive(active: Alarm[]): Alarm[] {
  return [...active].sort((a, b) => (a.status === b.status ? b.since - a.since : a.status === "CRITICAL" ? -1 : 1));
}

/** Netdata alarm names are snake_case ids; make them readable. */
export function alarmTitle(name: string): string {
  return name.replace(/_/g, " ");
}
