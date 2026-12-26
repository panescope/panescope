// A machine's card on a hub's Machines page: what it says in each state, and its numbers in words.
import type { RowState, Summary, SummaryRow } from "../api/overview";
import { alarmsText, ASKING_MS, cardState, cpuText, diskText, gpusText, gpuText, headline, HELD_MAX_S, memoryText, nextPoll, POLL_MS, refusesText, sessionsText, share } from "./overview";

const NOW = 1_800_000_000;
const GiB = 1024 ** 3;
export const summary = (over: Partial<Summary> = {}): Summary => ({
  ts: NOW, cpu: { percent: 12.4, cores: 48, load: [1.25, 1, 2] }, memory: { total: 1000 * GiB, used: 412 * GiB, available: 588 * GiB },
  gpus: [], disks: { count: 1, fullest: [{ mount: "/", total: 100 * GiB, used: 90 * GiB, free: 5 * GiB, updated: NOW }], silent: [] },
  alarms: { state: "ok", critical: 0, warning: 0, muted: 0 }, refuses: [], sessions: 3, ...over,
});
export const row = (name: string, state: RowState, over: Partial<SummaryRow> = {}): SummaryRow => ({
  name, self: false, state, last_seen: NOW - 7200, version: "0.2.0", hub_version: "0.2.0", age: state === "ok" ? 3 : null,
  failing_for: null, summary: state === "ok" ? summary() : null, ...over,
});

describe("cardState", () => {
  it.each<[RowState, string, string | RegExp | null, boolean, boolean]>([
    ["ok", "online", null, true, false],
    ["asking", "asking…", null, true, false],
    ["offline", "offline", "last seen 2h ago", false, true],
    ["no-answer", "not answering", /no answer in time \(for 3m\)/, true, true],
    ["bad-answer", "answer refused", /could not accept its answer/, true, true],
    ["update-needed", "update needed", /runs 0\.1\.0, the hub 0\.2\.0/, false, false],
    ["update", "online", /^Update for details/, true, false],
  ])("%s", (state, label, detail, open, trouble) => {
    const failing = ["no-answer", "bad-answer", "offline"].includes(state) ? 200 : null;
    const c = cardState(row("lab", state, { failing_for: failing, version: state === "update-needed" ? "0.1.0" : "0.2.0" }), 0, NOW);
    expect(c.label).toBe(label);
    if (detail === null) expect(c.detail).toBeNull();
    else expect(c.detail).toMatch(detail);
    expect([c.open, c.trouble]).toEqual([open, trouble]);
    expect(c.summary !== null).toBe(state === "ok");
  });

  it("shows no numbers in any state but ok, even when some came along", () => {
    for (const s of ["asking", "offline", "no-answer", "bad-answer", "update-needed", "update"] as RowState[])
      expect(cardState(row("lab", s, { summary: summary() }), 0, NOW).summary).toBeNull();
  });

  it("a state it does not know is no number and no crash", () => {
    const c = cardState(row("lab", "later" as RowState, { summary: summary() }), 0, NOW);
    expect([c.label, c.summary]).toEqual(["state not known", null]);
  });

  it("numbers this page has held too long are gone; older answers say their age", () => {
    expect(cardState(row("lab", "ok", { age: 5 }), 5, NOW).detail).toBeNull();
    expect(cardState(row("lab", "ok", { age: 30 }), 5, NOW).detail).toBe("Measured 35s ago.");
    const c = cardState(row("lab", "ok"), HELD_MAX_S + 1, NOW);
    expect([c.label, c.summary, c.trouble]).toEqual(["not known now", null, false]);
  });

  it("a critical alarm makes the card stand out, a warning does not", () => {
    const at = (critical: number, warning: number) => cardState(row("lab", "ok", { summary: summary({ alarms: { state: "ok", critical, warning, muted: 0 } }) }), 0, NOW).trouble;
    expect([at(1, 0), at(0, 4)]).toEqual([true, false]);
  });

  it("never seen; the hub's own card always opens", () => {
    expect(cardState(row("lab", "offline", { last_seen: null }), 0, NOW).detail).toBe("never seen");
    expect(cardState(row("hub", "bad-answer", { self: true }), 0, NOW).open).toBe(true);
  });
});

it("asks sooner while a machine is being asked", () => {
  expect(nextPoll([row("a", "ok"), row("b", "asking")])).toBe(ASKING_MS);
  expect(nextPoll([row("a", "ok"), row("b", "offline")])).toBe(POLL_MS);
  expect(nextPoll(null)).toBe(POLL_MS);
});

it("the headline counts, and claims nothing from old rows", () => {
  const rows = [row("a", "ok"), row("b", "update"), row("c", "offline"), row("d", "no-answer")];
  expect(headline(rows)).toBe("4 machines · 2 online · 2 need a look");
  expect(headline(rows, HELD_MAX_S + 1)).toBe("4 machines");
  expect(headline([row("a", "ok", { self: true })])).toBe("1 machine · 1 online");
});

describe("numbers in words", () => {
  it("what cannot be read is said, and is not nothing", () => {
    expect(cpuText(null)).toBe("cannot be read now");
    expect(cpuText({ percent: null, cores: 1, load: [0.5, 0, 0] })).toBe("1 core · load 0.5");
    expect(cpuText(summary().cpu)).toBe("12% · 48 cores · load 1.3");
    expect(memoryText(null)).toBe("cannot be read now");
    expect(memoryText(summary().memory)).toBe("412 GiB of 1000 GiB");
    expect([gpusText(null), gpusText([])]).toEqual(["cannot be read now", "none"]);
    expect([sessionsText(summary({ sessions: null })), sessionsText(summary({ sessions: 0 })), sessionsText(summary({ sessions: undefined }))]).toEqual(["cannot be read now", "0 open", "not shared"]);
  });

  it("GPUs", () => {
    const g = (index: number, name = "Demo GPU") => ({ index, name, util: 5, mem_used: 10 * GiB, mem_total: 40 * GiB, temp: 41 });
    expect(gpusText([g(0)])).toBe("Demo GPU");
    expect(gpusText([g(0), g(1)])).toBe("2 × Demo GPU");
    expect(gpusText([g(0), g(1, "Other")])).toBe("2 GPUs");
    expect(gpuText(g(0))).toBe("5% · 10.0 GiB of 40.0 GiB · 41 °C");
    expect(gpuText({ index: 0, name: "x", util: null, mem_used: null, mem_total: 1, temp: null })).toBe("cannot be read now");
  });

  it("a disk's share is df's, and an old size says when it was read", () => {
    const d = summary().disks!.fullest[0]!;
    expect(diskText(d, NOW)).toBe("95% · 5.0 GiB free");
    expect(diskText({ ...d, updated: NOW - 7200 }, NOW)).toBe("95% · 5.0 GiB free · read 2h ago");
    expect(share(5, 0)).toBeNull();
  });

  it("alarms: none active is not the same as no source", () => {
    const a = (state: "ok" | "none" | "no-answer", critical: number | null = 0, warning: number | null = 0, muted: number | null = 0) => alarmsText({ state, critical, warning, muted });
    expect(a("ok")).toEqual({ text: "none active", tone: "ok" });
    expect(a("ok", 1, 2, 1)).toEqual({ text: "1 critical, 2 warning (1 muted)", tone: "bad" });
    expect(a("none", null, null, null).text).toBe("no alarms source");
    expect(a("no-answer", null, null, null).text).toBe("the alarms source does not answer");
  });

  it("refused groups in words", () => {
    expect(refusesText([])).toBeNull();
    expect(refusesText(["sessions", "code"])).toBe("sessions and terminals, VS Code");
  });
});
