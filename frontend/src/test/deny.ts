// The private deny list (P47, P59): the loader the frontend privacy tests share. Test-only: no
// product module imports it. The patterns name private hosts, people, paths and devices, so they
// never sit in a tracked or exported file: vite.config.ts reads deploy/secrets/deny-patterns.txt
// (or the file $PANESCOPE_DENY_FILE names) and provides its text to the tests. Without it (a public
// checkout) the scans skip and say so. Format, the same as backend/tests/deny.py: one regular
// expression per line, matched case-insensitively; blank lines and lines starting with # ignored.
// Exact values a pattern matches that may stand anyway (the author's name in the metadata, say) are
// listed one per line in deny-allow.txt beside the deny file; a match is cleared only when it lies
// wholly inside one of them, so an allowed value never hides a longer match it is part of.
import { inject } from "vitest";

declare module "vitest" {
  export interface ProvidedContext {
    denyFile: string;
    denyText: string | null;
    denyAllowText: string | null;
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

const MAX_ALLOWED = 2; // the author's name and contact address, as backend/tests/deny.py
const MIN_LEN = 6;

/** The length in code points, as Python's len (String.length counts UTF-16 units). */
const chars = (s: string): number => [...s].length;

/** The exact values of an allow file, longest first; throws on more than two or one shorter than six characters. */
export function parseAllow(text: string): string[] {
  const vals = new Set(
    text
      .split("\n")
      .map((s) => s.trim())
      .filter((s) => s && !s.startsWith("#")),
  );
  if (vals.size > MAX_ALLOWED || [...vals].some((v) => chars(v) < MIN_LEN)) {
    throw new Error(`the allow file holds at most ${MAX_ALLOWED} values of ${MIN_LEN} or more characters`);
  }
  return [...vals].sort((a, b) => chars(b) - chars(a) || (a < b ? -1 : 1));
}

const REACH = 1024; // how far past an allowed value a longer match is looked for
const LOOKAROUND = ["(?=", "(?!", "(?<=", "(?<!"]; // an escaped "\(?=" counts too: fail closed

/**
 * Whether `re` matches `text` outside the allowed values, as backend/tests/deny.py `hit`: the untouched
 * text is matched, and a match is cleared only when it lies wholly inside an occurrence of an allowed
 * value and no longer match from the same start runs past it (within the line, up to REACH characters).
 * The match must also be one the pattern finds in the allowed value's own text (a lookbehind or `\B` that
 * needs the text around it is not cleared), and a pattern with any lookaround (`(?=`, `(?!`, `(?<=`, `(?<!`;
 * a doubly negated one is a lookahead too) is never cleared: the search for a longer match cannot show it the
 * text past its end.
 */
export function denyHit(re: RegExp, text: string, allowed: string[] = []): boolean {
  const flags = re.flags.replace(/[gy]/g, "");
  const from = new RegExp(re.source, flags + "g");
  const spans: [number, number][] = [];
  for (const a of LOOKAROUND.some((t) => re.source.includes(t)) ? [] : allowed) {
    for (let i = text.indexOf(a); i !== -1; i = text.indexOf(a, i + 1)) spans.push([i, i + a.length]);
  }
  const upTo = new RegExp(`(?:${re.source})$`, flags + "y");
  const endsAt = (head: string, start: number): boolean => {
    upTo.lastIndex = start;
    return upTo.test(head);
  };
  let pos = 0;
  while (pos <= text.length) {
    from.lastIndex = pos;
    const m = from.exec(text);
    if (m === null) return false;
    const s = m.index;
    const e = s + m[0].length;
    const ends = spans.filter(([a, b]) => a <= s && e <= b && endsAt(text.slice(a, e), s - a)).map(([, b]) => b);
    if (ends.length === 0) return true;
    const b = Math.max(...ends);
    const nl = text.indexOf("\n", b);
    const stop = Math.min(nl === -1 ? text.length : nl, b + REACH);
    for (let end = b + 1; end <= stop; end++) {
      if (endsAt(text.slice(0, end), s)) return true;
    }
    pos = s + 1;
  }
  return false;
}

export type Deny = { pattern: RegExp | null; skip: string; allowed: string[] };

/** The combined pattern, or null with the reason the scan skips. */
export function loadDeny(): Deny {
  const file = inject("denyFile");
  const text = inject("denyText");
  const allow = inject("denyAllowText");
  const allowed = allow === null || allow === undefined ? [] : parseAllow(allow);
  return text === null || text === undefined
    ? { pattern: null, skip: `privacy scan skipped: no deny file at ${file} (it is private and not part of a public checkout; set PANESCOPE_DENY_FILE to run the scan)`, allowed }
    : { pattern: compileDeny(parseDeny(text)), skip: "", allowed };
}

/** `path:line: text` for every line of `files` that matches `re`, and every path that does. */
export function denyHits(re: RegExp, files: Record<string, string>, allowed: string[] = []): string[] {
  const out: string[] = [];
  for (const [path, text] of Object.entries(files)) {
    if (denyHit(re, path, allowed)) out.push(`${path}: (path)`);
    text.split("\n").forEach((line, i) => {
      if (denyHit(re, line, allowed)) out.push(`${path}:${i + 1}: ${line.trim().slice(0, 120)}`);
    });
  }
  return out;
}

/** Names of the P57 map that the deny list must leave usable. */
export const INVENTED = ["/home/alice", "build-box", "NVIDIA Demo GPU 24GB", "Projects/webapp", "GPU_1", "192.0.2.10", "alice-laptop", "demo", "shop-api-1", "/srv/media"];
