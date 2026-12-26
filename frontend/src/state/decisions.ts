// The Decisions tab's count and the browser notification. The shell polls GET /api/decisions every 30 s,
// also while the browser tab is hidden (that is when a notification helps); the
// view calls refreshDecisions() after an answer so the count drops at once. On a hub's own pages it asks
// for the open decisions of all machines instead (GET /api/machines/decisions), so the count is everyone's.
import { useSyncExternalStore } from "react";
import { navigate } from "../router";
import { machineBase, page } from "../api/address";
import { overviewApi, type AllDecisions, type OpenEntry } from "../api/overview";
import { decisionsApi, type DecisionStatus, type DecisionSummary, type FlagStatus } from "../api/decisions";

export const DECISIONS_POLL_MS = 30_000;
/** On a hub, while a machine has not answered yet. */
const ASKING_POLL_MS = 2_000;

// ------------------------------------------------------------------ pure logic

/**
 * Open decisions not seen before. The first reading (`seen` null) only sets the
 * baseline: what was already open when the panel loaded raises no notification.
 */
export function freshOpen(seen: Set<string> | null, list: DecisionSummary[]): { fresh: DecisionSummary[]; seen: Set<string> } {
  // Flags never notify; the list holds none, but a stray one is not counted either.
  const open = list.filter((d) => d.status === "open" && (d.kind as string | undefined) !== "flag");
  const next = new Set(seen ?? []);
  for (const d of open) next.add(d.id);
  return { fresh: seen === null ? [] : open.filter((d) => !seen.has(d.id)), seen: next };
}

/** A decision's key among all machines: ids are made by each machine, so an id alone names nothing. */
export const decisionKey = (machine: string | null, id: string): string => `${machineBase(machine)}/${id}`;
const keyOfEntry = (e: OpenEntry) => decisionKey(e.self ? null : e.stored_on, e.id);

/** The row of the machine that stores an entry. */
export const rowOfEntry = (all: AllDecisions, e: OpenEntry) => all.machines.find((m) => m.self === e.self && (e.self || m.name === e.stored_on));

/** What to show after a new answer of the hub: while a machine is being asked again its entries stay, so the
 * count does not jump; an entry somebody writes an objection to (`held`) stays for as long as its machine
 * does not answer, so the text is not lost; what was answered here (`gone`) never comes back. */
export function mergeAll(prev: AllDecisions | null, next: AllDecisions, gone: ReadonlySet<string>, held: { has(key: string): boolean } = new Set()): AllDecisions {
  const kept = (prev?.entries ?? []).filter((e) => {
    const state = rowOfEntry(next, e)?.state;
    return (state === "asking" && !e.self) || (state !== undefined && state !== "ok" && held.has(keyOfEntry(e)));
  });
  const entries = [...next.entries, ...kept].filter((e) => !gone.has(keyOfEntry(e)));
  if (kept.length) entries.sort((a, b) => (a.id < b.id ? 1 : a.id > b.id ? -1 : 0)); // newest first, as the hub sorts
  return { machines: next.machines, entries };
}

/** `freshOpen` for all machines: the first list of each machine is its baseline, whenever it comes. */
export function freshAll(seen: Map<string, Set<string>>, all: AllDecisions): { fresh: OpenEntry[]; seen: Map<string, Set<string>> } {
  const next = new Map(seen);
  const fresh: OpenEntry[] = [];
  for (const m of all.machines) {
    if (m.state !== "ok") continue;
    const base = machineBase(m.self ? null : m.name);
    const known = seen.get(base);
    const open = all.entries.filter((e) => e.kind !== "flag" && e.self === m.self && (e.self || e.stored_on === m.name));
    if (known) fresh.push(...open.filter((e) => !known.has(e.id)));
    next.set(base, new Set([...(known ?? []), ...open.map((e) => e.id)]));
  }
  return { fresh, seen: next };
}

/** Decisions and risks that wait; flags are apart, as in one machine's count. */
export const countAll = (all: AllDecisions): number => all.entries.filter((e) => e.kind !== "flag").length;

export type NotifyPermission = "granted" | "denied" | "default" | "unsupported";

export function notifyPermission(): NotifyPermission {
  if (typeof window === "undefined" || !("Notification" in window)) return "unsupported";
  return Notification.permission;
}

/** The notification for new decisions: one per poll, however many arrived. */
export function notificationText(fresh: Pick<DecisionSummary, "id" | "question">[]): { title: string; body: string; id: string | null } | null {
  if (fresh.length === 0) return null;
  if (fresh.length === 1) return { title: "A decision waits for you", body: fresh[0]!.question.slice(0, 200), id: fresh[0]!.id };
  return { title: `${fresh.length} decisions wait for you`, body: fresh.map((d) => d.question.slice(0, 80)).join("\n"), id: null };
}

export const STATUS_TEXT: Record<DecisionStatus, string> = { open: "Open", answered: "Answered", unverified: "Answer not confirmed" };

export const FLAG_STATUS_TEXT: Record<FlagStatus, string> = { open: "Open", objected: "Objected", expired: "Accepted", unverified: "Objection not confirmed" };

/** How long a flag stays open: "accepted in 3 days", "accepted in 5 h", "accepted now"; the raw text when it is not a time. */
export function expiresText(iso: string, nowMs: number = Date.now()): string {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return iso;
  const s = Math.floor((t - nowMs) / 1000);
  if (s <= 0) return "accepted now";
  if (s < 3600) return `accepted in ${Math.max(1, Math.floor(s / 60))} min`;
  if (s < 2 * 86400) return `accepted in ${Math.floor(s / 3600)} h`;
  return `accepted in ${Math.ceil(s / 86400)} days`;
}

/** "2026-11-11 14:03" in local time, plus "(3h ago)"; the raw text when it is not a time. */
export function formatWhen(iso: string, nowMs: number = Date.now()): string {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return iso;
  const d = new Date(t);
  const p = (n: number) => String(n).padStart(2, "0");
  const abs = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  const s = Math.max(0, Math.floor((nowMs - t) / 1000));
  const ago = s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`;
  return `${abs} (${ago})`;
}

/** What a comment of this length is told: null when it is fine. */
export function commentError(text: string, max: number): string | null {
  return text.length > max ? `The comment is ${text.length - max} characters too long (at most ${max}).` : null;
}

// ------------------------------------------------------------------ the shared count

/** `all`: on a hub's own pages, the open entries of all machines. */
type Snap = { open: number | null; error: string | null; all: AllDecisions | null };
let snap: Snap = { open: null, error: null, all: null };
let seen: Set<string> | null = null;
let seenAll = new Map<string, Set<string>>();
let combined = false;
const gone = new Set<string>();
const held = new Map<string, number>(); // how many cards write to an entry
let seq = 0;
const subs = new Set<() => void>();
let timer: ReturnType<typeof setTimeout> | null = null;
let running = 0;

function set(s: Snap) {
  snap = s;
  subs.forEach((f) => f());
}

function notify(fresh: Pick<DecisionSummary, "id" | "question">[], on: string | null = null) {
  const n = notificationText(fresh);
  if (!n || notifyPermission() !== "granted") return;
  try {
    const note = new Notification(n.title, { body: n.body, tag: "panescope-decision" });
    note.onclick = () => {
      window.focus();
      const q = new URLSearchParams(window.location.search);
      const mock = q.get("mock");
      const qs = new URLSearchParams();
      if (mock !== null) qs.set("mock", mock);
      if (n.id && on) qs.set("on", on);
      if (n.id) qs.set("id", n.id);
      const s = qs.toString();
      navigate(page("/decisions") + (s ? `?${s}` : ""));
      note.close();
    };
  } catch {
    /* some mobile browsers only allow notifications from a service worker */
  }
}

async function refreshAll(n: number): Promise<void> {
  const got = await overviewApi.decisions();
  if (n !== seq) return;
  const all = mergeAll(snap.all, got, gone, held);
  const r = freshAll(seenAll, all);
  seenAll = r.seen;
  set({ open: countAll(all), error: null, all });
  const texts = r.fresh.map((e) => ({ id: e.id, question: `${e.stored_on}: ${e.kind === "flag" ? e.chosen : e.question}` }));
  notify(texts, r.fresh.length === 1 && !r.fresh[0]!.self ? r.fresh[0]!.stored_on : null);
}

async function refreshOwn(n: number): Promise<void> {
  const l = await decisionsApi.list();
  if (n !== seq) return;
  const r = freshOpen(seen, l.decisions);
  seen = r.seen;
  set({ open: l.open, error: null, all: null });
  notify(r.fresh);
}

/** Fetch the list now (also called by the view after an answer); the poll goes on from here. An answer that
 * a later call has overtaken is dropped. */
export async function refreshDecisions(): Promise<void> {
  const n = ++seq;
  if (timer) clearTimeout(timer);
  timer = null;
  try {
    await (combined ? refreshAll(n) : refreshOwn(n));
  } catch (e) {
    if (n === seq) set({ ...snap, error: String((e as Error)?.message ?? e) });
  }
  if (n !== seq || running === 0) return;
  timer = setTimeout(() => void refreshDecisions(), snap.all?.machines.some((m) => m.state === "asking") ? ASKING_POLL_MS : DECISIONS_POLL_MS);
}

/** Answered or objected to on the page of all machines: it leaves the list at once and for good. */
export function settled(machine: string | null, id: string): void {
  gone.add(decisionKey(machine, id));
  if (snap.all) {
    const all = mergeAll(null, snap.all, gone);
    set({ ...snap, all, open: countAll(all) });
  }
  void refreshDecisions();
}

/** An objection to this entry is being written; returns the end of it. */
export function holdEntry(machine: string | null, id: string): () => void {
  const key = decisionKey(machine, id);
  held.set(key, (held.get(key) ?? 0) + 1);
  return () => {
    const n = held.get(key)! - 1;
    if (n > 0) held.set(key, n);
    else held.delete(key);
  };
}

/** Start polling (refcounted); returns the stop function. `all`: everyone's open decisions (a hub's own pages). */
export function startDecisionsPoll(all = false): () => void {
  if (all !== combined) {
    combined = all;
    seen = null;
    seenAll = new Map();
    set({ open: snap.open, error: null, all: null });
  }
  if (running++ === 0) void refreshDecisions();
  return () => {
    if (--running === 0 && timer) {
      clearTimeout(timer);
      timer = null;
    }
  };
}

function subscribe(f: () => void) {
  subs.add(f);
  return () => void subs.delete(f);
}

export function useDecisionCount(): Snap {
  return useSyncExternalStore(subscribe, () => snap, () => snap);
}
