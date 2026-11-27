// Drives that halt or answer slowly, as the pages show them: the Storage card's notice and round line,
// "gave up" nodes, stale charts and rows, and the "the drive does not answer" error.
import { ApiError, errorText, noAnswerDrive, readJson } from "../../api/client";
import { fileErrorText } from "../../api/files";
import type { Mount, SlowInfo, TreeNode } from "../../api/storage";
import { clockTime, sinceText } from "../../lib/format";
import { staleText } from "../system/chartModel";
import { gaveUpBelow, isDrillable, mountNotice, roundText, sizesAgeText, slowPhase, sortChildren, treemapData } from "./storageModel";

const NOW = 1_800_000_000;
const res = (status: number, body: string) => new Response(body, { status, headers: { "content-type": "application/json" } });

const slow = (over: Partial<SlowInfo> = {}): SlowInfo => ({
  state: "idle",
  answered: NOW - 30,
  silent_since: null,
  sizes_at: NOW - 240,
  next_round: NOW + 3600,
  next_at: null,
  hung_in_row: 0,
  stuck: false,
  outcome: null,
  outcome_at: null,
  round: null,
  ...over,
});

const mount = (over: Partial<Mount> = {}): Mount => ({
  mount: "/mnt/nas",
  slug: "_mnt_nas",
  schedule: "daily",
  present: true,
  df: { total: 100, used: 50, free: 50 },
  last: null,
  last_ok: null,
  scan: { state: "idle" },
  netdata_chart: null,
  ...over,
});

describe("time words", () => {
  it("a time of today is the clock only, another day carries the date", () => {
    expect(clockTime(NOW - 60, NOW)).toMatch(/^\d{1,2}[:.]\d{2}/);
    expect(clockTime(NOW - 60, NOW)).not.toMatch(/[A-Za-z]{3}/);
    expect(clockTime(NOW - 3 * 86400, NOW)).toMatch(/[A-Za-z]{3}/);
  });
  it("since: the time and how long ago", () => {
    expect(sinceText(NOW - 7200, NOW)).toBe(`${clockTime(NOW - 7200, NOW)} (2h ago)`);
  });
});

describe("the drive does not answer (503)", () => {
  const body = '{"detail":"the drive does not answer","why":"no-answer","drive":"/mnt/nas"}';
  it("is a backend error naming the drive, not an unreachable backend", async () => {
    const e = await readJson<never>(res(503, body)).catch((x: ApiError) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect(e).toMatchObject({ kind: "http", status: 503, drive: "/mnt/nas" });
    expect(noAnswerDrive(e)).toBe("/mnt/nas");
  });
  it("reads as plain words in every view", async () => {
    const e = await readJson<never>(res(503, body)).catch((x: ApiError) => x);
    expect(errorText(e)).toBe("The drive /mnt/nas does not answer. Try again later.");
    expect(fileErrorText(e)).toBe(errorText(e));
  });
  it("other 503s and other reasons keep their text", async () => {
    const e = await readJson<never>(res(503, '{"detail":"netdata unreachable"}')).catch((x: ApiError) => x);
    expect(noAnswerDrive(e)).toBeNull();
    expect(errorText(e)).toBe("netdata unreachable");
    const f = await readJson<never>(res(503, '{"detail":"x","why":"slow","drive":"/mnt/nas"}')).catch((x: ApiError) => x);
    expect(noAnswerDrive(f)).toBeNull();
    expect(noAnswerDrive(new Error("x"))).toBeNull();
  });
});

describe("the Storage card of a drive that halts", () => {
  it("an ordinary drive that answers has no notice", () => {
    expect(mountNotice(mount(), NOW)).toBeNull();
    expect(mountNotice(mount({ silent_since: null, suggest_slow: false }), NOW)).toBeNull();
  });
  it("does not answer since …", () => {
    const n = mountNotice(mount({ silent_since: NOW - 7200, df: null }), NOW)!;
    expect(n.tone).toBe("bad");
    expect(n.title).toBe(`Does not answer since ${sinceText(NOW - 7200, NOW)}`);
  });
  it("a marked drive reads its silence from the lane, and says the sizes are old", () => {
    const m = mount({ schedule: "slow", silent_since: NOW - 600, slow: slow({ state: "not answering", silent_since: NOW - 600 }) });
    const n = mountNotice(m, NOW)!;
    expect(n.title).toContain("Does not answer since");
    expect(n.text).toContain("last sizes");
  });
  it("not mounted, for a marked drive", () => {
    const n = mountNotice(mount({ schedule: "slow", present: false, df: null, slow: slow({ state: "not mounted" }) }), NOW)!;
    expect(n).toMatchObject({ tone: "muted", title: "Not mounted" });
  });
  it("the hint to mark a drive, only where the backend suggests it", () => {
    const n = mountNotice(mount({ suggest_slow: true }), NOW)!;
    expect(n.tone).toBe("info");
    expect(n.text).toContain("[storage] slow");
    expect(mountNotice(mount({ suggest_slow: true, silent_since: NOW - 60 }), NOW)!.text).toContain("[storage] slow");
  });
  it("a process stuck on a marked drive is said", () => {
    const n = mountNotice(mount({ schedule: "slow", slow: slow({ stuck: true }) }), NOW)!;
    expect(n.text).toContain("stuck");
  });
  it("the sizes' age, for a marked drive only", () => {
    expect(sizesAgeText(mount({ schedule: "slow", slow: slow({ sizes_at: NOW - 240 }) }), NOW)).toBe("measured 4m ago");
    expect(sizesAgeText(mount({ schedule: "slow", slow: slow({ sizes_at: null }) }), NOW)).toBeNull();
    expect(sizesAgeText(mount(), NOW)).toBeNull();
  });
  it("a partial scan's progress: level, folders read, folders left, gave up", () => {
    const r = { started: NOW - 900, level: 3, read: 1204, left: 310, gave_up: 2, parts: 41 };
    expect(roundText(r)).toBe("level 3 · 1.2k folders read · 310 left · 2 gave up");
    expect(roundText({ ...r, gave_up: 0, level: null, left: 0 })).toBe("1.2k folders read · 0 left");
    expect(roundText({ ...r, level: 0, read: 1 })).toBe("level 0 · 1 folder read · 310 left · 2 gave up");
  });
  it("what the lane is doing, in plain words", () => {
    expect(slowPhase("reading")).toBe("reading");
    expect(slowPhase("pausing")).toBe("pause between parts");
    expect(slowPhase("not answering")).toBe("waiting for the drive");
    expect(slowPhase("joining")).toBe("putting the tree together");
    expect(slowPhase("waiting")).toBe("waiting for its turn");
    expect(slowPhase("not mounted")).toBe("not mounted");
    expect(slowPhase("idle")).toBe("");
    expect(slowPhase("something new")).toBe("something new");
  });
});

describe("folders the scan gave up on", () => {
  const g = (name: string): TreeNode => ({ name, path: `/m/${name}`, kind: "gave_up", size: null, files: null, dirs: null, mtime: null, has_children: false });
  const d = (name: string, size: number, children: TreeNode[] = []): TreeNode => ({ name, path: `/m/${name}`, kind: "dir", size, files: 1, dirs: 0, mtime: 1, has_children: children.length > 0, children });
  const root = d("m", 300, [d("a", 200, [g("a/deep")]), g("b"), d("c", 100)]);
  it("are not drillable, go last by size, and have no tile", () => {
    expect(isDrillable(g("b"))).toBe(false);
    expect(sortChildren(root.children!, "size").map((n) => n.name)).toEqual(["a", "c", "b"]);
    expect(treemapData(root).map((t) => t.name)).toEqual(["a", "c"]);
  });
  it("are named below the treemap, both levels", () => {
    expect(gaveUpBelow(root).map((n) => n.name)).toEqual(["b", "a/deep"]);
    expect(gaveUpBelow(d("x", 1))).toEqual([]);
  });
});

describe("charts and rows whose numbers stopped", () => {
  it("say since when; a current one says nothing", () => {
    expect(staleText({ stale: true, updated: NOW - 3600 }, NOW)).toBe(`no data since ${clockTime(NOW - 3600, NOW)}`);
    expect(staleText({ stale: true, updated: null }, NOW)).toBe("no data");
    expect(staleText({ stale: false, updated: NOW - 3 }, NOW)).toBeNull();
    expect(staleText({}, NOW)).toBeNull(); // an older backend sends neither
    expect(staleText(undefined, NOW)).toBeNull();
  });
});
