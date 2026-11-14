// The private deny list (P47, P59): the loader the frontend privacy tests share. Test-only: no
// product module imports it. The patterns name private hosts, people, paths and devices, so they
// never sit in a tracked or exported file: vite.config.ts reads deploy/secrets/deny-patterns.txt
// (or the file $PANESCOPE_DENY_FILE names) and provides its text to the tests. Without it (a public
// checkout) the scans skip and say so. Format, the same as backend/tests/deny.py: one regular
// expression per line, matched case-insensitively; blank lines and lines starting with # ignored.
import { inject } from "vitest";

declare module "vitest" {
  export interface ProvidedContext {
    denyFile: string;
    denyText: string | null;
  }
}

/** The patterns of a deny file, in order; throws on an empty list or a bad pattern. */
export function parseDeny(text: string): string[] {
  const pats = text
    .split("\n")
    .map((s) => s.trim())
    .filter((s) => s && !s.startsWith("#"));
  if (!pats.length) throw new Error("the deny file holds no pattern");
  for (const p of pats) {
    try {
      new RegExp(p);
    } catch (e) {
      throw new Error(`bad deny pattern ${JSON.stringify(p)}: ${String(e)}`);
    }
  }
  return pats;
}

export function compileDeny(pats: string[]): RegExp {
  return new RegExp(pats.map((p) => `(?:${p})`).join("|"), "i");
}

export type Deny = { pattern: RegExp | null; skip: string };

/** The combined pattern, or null with the reason the scan skips. */
export function loadDeny(): Deny {
  const file = inject("denyFile");
  const text = inject("denyText");
  return text === null || text === undefined
    ? { pattern: null, skip: `privacy scan skipped: no deny file at ${file} (it is private and not part of a public checkout; set PANESCOPE_DENY_FILE to run the scan)` }
    : { pattern: compileDeny(parseDeny(text)), skip: "" };
}

/** `path:line: text` for every line of `files` that matches `re`, and every path that does. */
export function denyHits(re: RegExp, files: Record<string, string>): string[] {
  const out: string[] = [];
  for (const [path, text] of Object.entries(files)) {
    if (re.test(path)) out.push(`${path}: (path)`);
    text.split("\n").forEach((line, i) => {
      if (re.test(line)) out.push(`${path}:${i + 1}: ${line.trim().slice(0, 120)}`);
    });
  }
  return out;
}

/** Names of the P57 map that the deny list must leave usable. */
export const INVENTED = ["/home/alice", "build-box", "NVIDIA Demo GPU 24GB", "Projects/webapp", "GPU_1", "192.0.2.10", "alice-laptop", "demo", "shop-api-1", "/srv/media"];
