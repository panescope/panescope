// What a hub knows of all its machines (backend/panescope/hub/collector.py): the card of each machine and
// everyone's open decisions. Both are asked of the hub itself, whatever machine is shown.
//
// Muting a machine's pushes, all of its calls (nothing else in the page knows it):
//   * every row of GET /api/machines/summary, the hub's own too, carries "mute": null (not muted) or
//     {"until": unix seconds | null} (null: until unmuted). A hub without pushes leaves the key out,
//     and the page then shows no control at all.
//   * POST /api/machines/mute {"machine": name, "duration": "1h" | "8h" | "1d"}; without "duration": until
//     unmuted. A second mute replaces the first. POST /api/machines/unmute {"machine": name}.
//     For the hub's own card both bodies also carry "self": true, as a machine may have the hub's name.
//     Both answer 2xx with any JSON object (the page then reads the summary again), else {"detail": text}.
import { hubAddr } from "./address";
import { getJson, postJson } from "./client";
import type { FlagSummary } from "./decisions";
import { hasMachineName } from "./machines";
import type { MuteDuration } from "../state/alarms";

export type RowState = "ok" | "asking" | "offline" | "no-answer" | "bad-answer" | "update-needed" | "update";

/** The fields both answers have for a machine. Its `base` is left out: addresses are built from the name. */
type Row = {
  name: string;
  self: boolean;
  state: RowState;
  last_seen: number | null; // unix seconds; of a linked machine: when it connected
  version: string | null;
  hub_version: string;
  age: number | null; // seconds since its answer
};

export type Gpu = { index: number; name: string; util: number | null; mem_used: number | null; mem_total: number | null; temp: number | null };
export type Disk = { mount: string; total: number; used: number; free: number; updated: number };
/** null anywhere: it could not be read just now, never "nothing". */
export type Summary = {
  ts: number;
  cpu: { percent: number | null; cores: number | null; load: number[] } | null;
  memory: { total: number; used: number; available: number } | null;
  gpus: Gpu[] | null;
  disks: { count: number; fullest: Disk[]; silent: string[] } | null;
  alarms: { state: "ok" | "none" | "no-answer"; critical: number | null; warning: number | null; muted: number | null };
  refuses: string[];
  sessions?: number | null; // absent: the machine refuses to tell
};
export type SummaryRow = Row & { failing_for: number | null; summary: Summary | null; mute?: { until: number | null } | null };

export type DecisionsRow = Row & { answerable: boolean | null; more: number };
type EntryBase = {
  key: string;
  stored_on: string;
  self: boolean;
  posted_by: string | null; // what that machine says, not what the hub knows
  answerable: boolean;
  id: string;
  created: string;
  asked_by: { phase: string; step: string };
  folder: string | null;
};
export type OpenQuestion = EntryBase & { kind: "decision" | "risk"; question: string };
export type OpenFlag = EntryBase & { kind: "flag" } & Pick<FlagSummary, "chosen" | "why" | "sha256" | "expires">;
export type OpenEntry = OpenQuestion | OpenFlag;
export type AllDecisions = { machines: DecisionsRow[]; entries: OpenEntry[] };

type Named = Pick<Row, "name" | "self">;
const who = (r: Named) => (r.self ? { machine: r.name, self: true } : { machine: r.name });

// Rows with a name no machine can have are left out: no address could be built for them.
export const overviewApi = {
  summary: async (): Promise<SummaryRow[]> => (await getJson<{ machines: SummaryRow[] }>(hubAddr("/api/machines/summary"))).machines.filter(hasMachineName),
  decisions: async (): Promise<AllDecisions> => {
    const d = await getJson<AllDecisions>(hubAddr("/api/machines/decisions"));
    return {
      machines: d.machines.filter(hasMachineName),
      entries: d.entries.filter((e) => hasMachineName({ name: e.stored_on, self: e.self })),
    };
  },
  mute: (r: Named, duration: MuteDuration) => postJson<object>(hubAddr("/api/machines/mute"), duration ? { ...who(r), duration } : who(r)),
  unmute: (r: Named) => postJson<object>(hubAddr("/api/machines/unmute"), who(r)),
};
