// VS Code in the browser (D77/D83).
import { getJson, postJson } from "./client";

export type CodeStatus = {
  running: boolean;
  since: number | null; // unix seconds
  connections: number;
  idle_s: number | null; // seconds without an editor connection; null = in use or stopped
  folders: string[]; // absolute paths opened since no editor was open
  rss: number | null; // whole unit cgroup, bytes
  commit: string | null;
  idle_stop_s: number;
};

export const codeApi = {
  status: () => getJson<CodeStatus>("/api/code/status"),
  stop: () => postJson<{ stopped: boolean }>("/api/code/stop", {}),
};

/** The editor for an absolute folder (opens in a new tab; the backend starts the server on demand). */
export function codeHref(absFolder: string): string {
  return "/code/?" + new URLSearchParams({ folder: absFolder }).toString();
}
