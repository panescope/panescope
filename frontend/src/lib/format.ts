const UNITS = ["B", "KiB", "MiB", "GiB", "TiB"];

/** 1536 → "1.5 KiB"; 3.2e9 → "3.0 GiB". null/undefined → "—". */
export function formatBytes(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n) || n < 0) return "—";
  let i = 0;
  let v = n;
  while (v >= 1024 && i < UNITS.length - 1) {
    v /= 1024;
    i++;
  }
  if (i === 0) return `${Math.round(v)} B`;
  return `${v >= 100 ? Math.round(v) : v.toFixed(1)} ${UNITS[i]}`;
}

/** CPU % of one core: 0.04 → "0%", 3.27 → "3.3%", 187.4 → "187%". */
export function formatCpu(p: number | null | undefined): string {
  if (p == null || !Number.isFinite(p)) return "—";
  if (p < 0.05) return "0%";
  if (p < 10) return `${p.toFixed(1)}%`;
  return `${Math.round(p)}%`;
}

/** Seconds → compact age: 4 → "4s", 125 → "2m", 7300 → "2h", 200000 → "2d". */
export function formatAge(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

/** A Unix time as the clock ("14:02") when it is today, else with the date ("Nov 25, 14:02"). */
export function clockTime(ts: number, now = Date.now() / 1000): string {
  const d = new Date(ts * 1000);
  const hm = d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === new Date(now * 1000).toDateString() ? hm : `${d.toLocaleDateString(undefined, { month: "short", day: "numeric" })}, ${hm}`;
}

/** "14:02 (2h ago)": since when something holds. */
export const sinceText = (ts: number, now = Date.now() / 1000) => `${clockTime(ts, now)} (${formatAge(now - ts)} ago)`;

// The backend user's home (P25), set from /api/instance; null until known.
let HOME: string | null = null;
export function setHome(home: string | null | undefined): void {
  HOME = home ? home.replace(/\/+$/, "") || "/" : null;
}

/** "/home/u/Projects/x" → "~/Projects/x" (home = the instance's, unless given). */
export function tildify(path: string, home: string | null = HOME): string {
  if (!home || home === "/") return path;
  if (path === home) return "~";
  if (path.startsWith(home + "/")) return "~" + path.slice(home.length);
  return path;
}
