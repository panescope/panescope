// The machines of a hub (GET /api/machines on the instance that served the page) and the hub's
// answers about one of them: a refusal under /m/<name>/ carries the header X-Panescope-Machine
// with its state, and a refused socket closes with 4000 + the status and the state as its reason.
import { hubAddr, isMachineName, machineBase, pageMachine } from "./address";
import { getJson } from "./client";
import { formatAge } from "../lib/format";

export type Machine = {
  name: string;
  self: boolean;
  base: string;
  online: boolean;
  last_seen: number | null; // unix seconds
  version: string | null;
  update_needed: boolean;
};
export type Machines = { hub: boolean; machines: Machine[] };

export const machinesApi = { get: () => getJson<Machines>(hubAddr("/api/machines")) };

/** A row whose name can be a machine's (the instance itself may have any). */
export const hasMachineName = (m: { name: string; self: boolean } | null): boolean =>
  !!m && typeof m.name === "string" && (m.self || isMachineName(m.name));

/** The rows the picker may show: the instance itself, then machines with a valid name. */
export function machineRows(ms: Machines | null | undefined): Machine[] {
  if (!ms || !Array.isArray(ms.machines)) return [];
  return ms.machines.filter(hasMachineName);
}

/** This instance is a hub (it may have no machine yet). */
export const isHub = (ms: Machines | null | undefined): boolean => ms?.hub === true;

/** A picker only on a hub with at least one machine besides itself. */
export function showPicker(ms: Machines | null | undefined): boolean {
  return !!ms && ms.hub === true && machineRows(ms).length > 1;
}

/** Only an online machine of the hub's version is opened (the instance itself always). */
export function canOpen(m: Machine): boolean {
  return m.self || (m.online && !m.update_needed);
}

/** Where a row leads: the same page path on that machine (built from its name, never from `base`). */
export function machineHref(m: Machine, path: string): string {
  return machineBase(m.self ? null : m.name) + path;
}

/** Is this the row of the machine shown? */
export function isShown(m: Machine): boolean {
  const shown = pageMachine();
  return shown === null ? m.self : !m.self && m.name === shown;
}

/** "last seen 5m ago" / "never seen". */
export function seenText(ts: number | null, now = Date.now() / 1000): string {
  return ts == null ? "never seen" : `last seen ${formatAge(now - ts)} ago`;
}

/** One line under a row's name. */
export function statusText(m: Machine, now = Date.now() / 1000): string {
  if (m.self) return "this hub";
  if (!m.online) return `offline, ${seenText(m.last_seen, now)}`;
  if (m.update_needed) return `update needed (runs ${m.version ?? "an unknown version"})`;
  return "online";
}

/** What the hub said about the machine of a refused request (the header and its JSON body). */
export type MachineRefusal = { state: string; lastSeen: number | null; version: string | null; hubVersion: string | null };

export function refusalOf(state: string | null, body: unknown): MachineRefusal | null {
  if (!state) return null;
  const b = (body && typeof body === "object" ? body : {}) as Record<string, unknown>;
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const str = (v: unknown) => (typeof v === "string" ? v.slice(0, 40) : null);
  return { state: state.slice(0, 40), lastSeen: num(b.last_seen), version: str(b.version), hubVersion: str(b.hub_version) };
}

/** A refusal that lasts until the machine changes (offline, update needed, no such machine), as
 * opposed to one that may pass on the next try (busy, no answer). */
export function isHeld(r: MachineRefusal | null | undefined): r is MachineRefusal {
  return !!r && (r.state === "offline" || r.state === "update-needed" || r.state === "unknown");
}

/** The machine shown, for texts ("lab is offline"). */
const shownName = () => pageMachine() ?? "This machine";

/** Plain words for a refusal about the machine shown, or the one named. */
export function refusalText(r: MachineRefusal, now = Date.now() / 1000, name = shownName()): string {
  switch (r.state) {
    case "offline":
      return `${name} is offline (${seenText(r.lastSeen, now)}). It reconnects to the hub by itself.`;
    case "update-needed":
      return `${name} needs an update: it runs ${r.version ?? "another version"}, the hub ${r.hubVersion ?? "another"}. Both must run the same minor version.`;
    case "unknown":
      return `The hub has no machine called ${name}.`;
    case "not-passed":
      return "Not passed through the hub: open this machine's own panel.";
    case "busy":
      return `${name}'s link to the hub is busy. Try again.`;
    case "no-answer":
      return `${name} did not answer in time.`;
    case "bad-answer":
      return `The hub refused ${name}'s answer.`;
    case "ended":
      return `${name} ended the request.`;
    default:
      return `The hub cannot reach ${name} (${r.state}).`;
  }
}

const CLOSE_STATE: Record<number, string> = { 4404: "unknown", 4503: "offline", 4409: "update-needed", 4403: "not-passed" };

/** A terminal or event socket of a machine that closed: the hub's words, or null for any other close. */
export function machineCloseText(code: number, reason: string | null): string | null {
  if (!pageMachine()) return null;
  if (code === 1001) return `${shownName()} went offline: its link to the hub dropped.`;
  const state = CLOSE_STATE[code];
  if (state && reason === state) return refusalText({ state, lastSeen: null, version: null, hubVersion: null }).replace(" (never seen)", "");
  return null;
}
