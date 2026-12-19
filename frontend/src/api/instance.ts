// GET /api/instance (P21): who and where this instance is, and which optional
// dependencies work (P11). Types mirror backend/panescope/instance.py.
import { getJson } from "./client";
import { addr } from "./address";

export type Feature = { ok: boolean; detail?: string | null; [k: string]: unknown };
export type TmuxFeature = Feature & { version: string | null; need: string; bin: string; active: boolean };
export type Features = {
  tmux: TmuxFeature;
  netdata: Feature & { url?: string };
  gpu: Feature & { count?: number; names?: string[] };
  docker: Feature & { version?: string };
  vscode: Feature & { enabled?: boolean; commit?: string };
  git: Feature & { version?: string };
  // The converters' sandbox and LibreOffice (absent from an older backend). note: LibreOffice works,
  // but a part is missing (Calc: no .xls).
  bwrap?: Feature & { bin?: string };
  libreoffice?: Feature & { bin?: string; formats?: string[]; note?: string };
  // poppler's pdftoppm and pdfinfo, which draw PDFs in the sandbox (absent from an older backend)
  poppler?: Feature & { bin?: string };
  // ffmpeg and ffprobe, which stream videos the browser cannot play, in the sandbox (absent from an older backend)
  ffmpeg?: Feature & { bin?: string; note?: string };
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
  // "Clear RAM cache" (system/memory.py); absent from an older backend.
  memory_actions?: MemoryActions;
};
/** off: the switch in panescope.toml is off; missing: on, but the root helper or its sudoers line is not
 * there; ready: the action can run. command prints the root commands that install the helper. */
export type MemoryActions = { state: "off" | "missing" | "ready"; detail: string; helper: string; command: string };
export type InstanceWarning = { id: string; text: string; cmd: string | null };

export const instanceApi = {
  get: (recheck = false) => getJson<Instance>(recheck ? addr("/api/instance?recheck=1") : addr("/api/instance")),
};
