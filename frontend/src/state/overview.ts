// The Machines page's logic: what a card says for each state of a machine, and its numbers in words.
import { seenText } from "../api/machines";
import type { Disk, Gpu, RowState, Summary, SummaryRow } from "../api/overview";
import { formatAge, formatBytes } from "../lib/format";

export const POLL_MS = 10_000;
/** While a machine is being asked for the first time. */
export const ASKING_MS = 2_000;
/** Numbers this page has held for longer (the hub stopped answering, the tab slept) are not shown. */
export const HELD_MAX_S = 45;
/** An answer this old says so. */
const OLD_S = 20;

export type Tone = "ok" | "wait" | "warn" | "bad";
export type CardState = {
  tone: Tone;
  label: string;
  detail: string | null;
  /** Its pages can be opened through the hub. */
  open: boolean;
  /** Something is wrong with the machine: the card stands out. */
  trouble: boolean;
  /** The numbers, only while they are fresh. */
  summary: Summary | null;
};

const LABEL: Record<RowState, [Tone, string]> = {
  ok: ["ok", "online"],
  asking: ["wait", "asking…"],
  offline: ["bad", "offline"],
  "no-answer": ["bad", "not answering"],
  "bad-answer": ["bad", "answer refused"],
  "update-needed": ["warn", "update needed"],
  update: ["warn", "online"],
};

/** `held`: seconds since this page got the row from the hub. */
export function cardState(r: SummaryRow, held = 0, now = Date.now() / 1000): CardState {
  const open = r.self || (r.state !== "offline" && r.state !== "update-needed");
  if (held > HELD_MAX_S)
    return { tone: "wait", label: "not known now", detail: `The hub last answered this page ${formatAge(held)} ago.`, open, trouble: false, summary: null };
  const [tone, label] = LABEL[r.state] ?? ["wait", "state not known"];
  const since = r.failing_for != null && r.failing_for >= 1 ? ` (for ${formatAge(r.failing_for)})` : "";
  const runs = r.version ?? "an unknown version";
  let detail: string | null = null;
  if (r.state === "offline") detail = seenText(r.last_seen, now);
  else if (r.state === "no-answer") detail = `Connected, but it gave no answer in time${since}.`;
  else if (r.state === "bad-answer") detail = `Connected, but the hub could not accept its answer${since}.`;
  else if (r.state === "update-needed") detail = `It runs ${runs}, the hub ${r.hub_version}. Both must run the same minor version.`;
  else if (r.state === "update") detail = `Update for details: it runs ${runs}, which has no overview yet.`;
  const summary = r.state === "ok" ? r.summary : null;
  const age = (r.age ?? 0) + held;
  if (summary && age >= OLD_S) detail = `Measured ${formatAge(age)} ago.`;
  const trouble = r.state === "offline" || r.state === "no-answer" || r.state === "bad-answer" || (summary?.alarms.critical ?? 0) > 0;
  return { tone, label, detail, open, trouble, summary };
}

export const nextPoll = (rows: SummaryRow[] | null): number => (rows?.some((r) => r.state === "asking") ? ASKING_MS : POLL_MS);

/** "4 machines · 3 online · 1 needs a look"; only the count when the rows are old. */
export function headline(rows: SummaryRow[], held = 0): string {
  const count = `${rows.length} machine${rows.length === 1 ? "" : "s"}`;
  if (held > HELD_MAX_S) return count;
  const online = rows.filter((r) => r.state === "ok" || r.state === "update").length;
  const bad = rows.filter((r) => cardState(r, held).trouble).length;
  return `${count} · ${online} online` + (bad ? ` · ${bad} need${bad === 1 ? "s" : ""} a look` : "");
}

const NOT_NOW = "cannot be read now";
const join = (parts: (string | null)[]) => parts.filter(Boolean).join(" · ");

/** A bar's fill, 0 to 100; null: no bar. */
export const share = (used: number | null, total: number | null): number | null =>
  used == null || total == null || total <= 0 ? null : Math.min(100, Math.max(0, (100 * used) / total));

export function cpuText(c: Summary["cpu"]): string {
  if (!c) return NOT_NOW;
  return join([
    c.percent == null ? null : `${Math.round(c.percent)}%`,
    c.cores == null ? null : `${c.cores} core${c.cores === 1 ? "" : "s"}`,
    c.load.length ? `load ${c.load[0]!.toFixed(1)}` : null,
  ]);
}

export const memoryText = (m: Summary["memory"]): string => (m ? `${formatBytes(m.used)} of ${formatBytes(m.total)}` : NOT_NOW);

/** The GPUs' common name ("4 × Demo GPU"), or how many there are; "none" on a machine without one. */
export function gpusText(g: Gpu[] | null): string {
  if (!g) return NOT_NOW;
  if (g.length === 0) return "none";
  if (g.length === 1) return g[0]!.name;
  return g.every((x) => x.name === g[0]!.name) ? `${g.length} × ${g[0]!.name}` : `${g.length} GPUs`;
}

export function gpuText(g: Gpu): string {
  const mem = g.mem_used == null || g.mem_total == null ? null : `${formatBytes(g.mem_used)} of ${formatBytes(g.mem_total)}`;
  return join([g.util == null ? null : `${g.util}%`, mem, g.temp == null ? null : `${g.temp} °C`]) || NOT_NOW;
}

/** Used against what a user can have, as df counts it (space reserved for root is neither). */
export const diskShare = (d: Disk): number | null => share(d.used, d.used + d.free);

/** `ts`: when the machine measured, by its own clock, as `updated` is. */
export function diskText(d: Disk, ts: number): string {
  const p = diskShare(d);
  const old = ts - d.updated;
  return join([p == null ? null : `${Math.ceil(p)}%`, `${formatBytes(d.free)} free`, old >= 600 ? `read ${formatAge(old)} ago` : null]);
}

export function alarmsText(a: Summary["alarms"]): { text: string; tone: Tone } {
  if (a.state === "none") return { text: "no alarms source", tone: "wait" };
  if (a.state !== "ok") return { text: "the alarms source does not answer", tone: "warn" };
  const active = [a.critical ? `${a.critical} critical` : null, a.warning ? `${a.warning} warning` : null].filter(Boolean).join(", ");
  return { text: (active || "none active") + (a.muted ? ` (${a.muted} muted)` : ""), tone: a.critical ? "bad" : a.warning ? "warn" : "ok" };
}

export function sessionsText(s: Summary): string {
  if (s.sessions === undefined) return "not shared";
  return s.sessions === null ? NOT_NOW : `${s.sessions} open`;
}

const GROUP: Record<string, string> = {
  sessions: "sessions and terminals",
  "file-writes": "file changes",
  "system-actions": "system actions and answers to decisions",
  code: "VS Code",
};

/** What the machine does not let the hub do; null when it refuses nothing. */
export const refusesText = (groups: string[]): string | null => (groups.length ? groups.map((g) => GROUP[g] ?? g).join(", ") : null);
