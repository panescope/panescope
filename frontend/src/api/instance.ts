// GET /api/instance (P21): who and where this instance is, and which optional
// dependencies work (P11). Types mirror backend/panescope/instance.py.
import { getJson } from "./client";

export type Feature = { ok: boolean; detail?: string | null; [k: string]: unknown };
export type TmuxFeature = Feature & { version: string | null; need: string; bin: string; active: boolean };
export type Features = {
  tmux: TmuxFeature;
  netdata: Feature & { url?: string };
  gpu: Feature & { count?: number; names?: string[] };
  docker: Feature & { version?: string };
  vscode: Feature & { enabled?: boolean; commit?: string };
  git: Feature & { version?: string };
};
export type FeatureName = keyof Features;
export type Instance = {
  name: string; // display name ("workstation"); default: the short hostname
  hostname: string;
  user: string;
  home: string;
  version: string;
  roots: { name: string; path: string }[];
  features: Features;
  checked: number; // unix seconds of the last probe
  // P58: certificates ending within 30 days (standalone only; [] in proxy). Optional: an
  // older backend, or an answer kept in localStorage before the field existed, has none.
  warnings?: InstanceWarning[];
  // The server's IANA time zone ("Etc/UTC"); absent from an older backend.
  timezone?: string;
};
export type InstanceWarning = { id: string; text: string; cmd: string | null };

export const instanceApi = {
  get: (recheck = false) => getJson<Instance>(recheck ? "/api/instance?recheck=1" : "/api/instance"),
};
