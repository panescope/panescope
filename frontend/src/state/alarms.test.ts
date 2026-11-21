import type { Alarm, Alarms } from "../api/system";
import { alarmTitle, badgeState, BANNER_KEY, bannerShown, muteUntilText, mutedItems, parseClosed, readClosed, sortActive, writeClosed } from "./alarms";

const al = (id: number, status: Alarm["status"], since = 100): Alarm => ({ id, name: `a_${id}`, chart: "system.cpu", status, value: null, info: "", since });
const muted = (a: Alarm, until: number | null = null): Alarm => ({ ...a, mute: { until } });
// counts as the server sends them: muted alarms left out
const alarms = (active: Alarm[]): Alarms => {
  const loud = active.filter((a) => !a.mute);
  return {
    ts: 0,
    active,
    log: [],
    counts: { warning: loud.filter((a) => a.status === "WARNING").length, critical: loud.filter((a) => a.status === "CRITICAL").length, muted: active.length - loud.length },
  };
};

describe("alarm badge", () => {
  it("is empty without data or alarms", () => {
    expect(badgeState(null)).toEqual({ level: "none", count: 0, muted: 0, banner: [] });
    expect(badgeState(alarms([]))).toEqual({ level: "none", count: 0, muted: 0, banner: [] });
  });
  it("is amber for warnings, no banner", () => {
    const s = badgeState(alarms([al(1, "WARNING"), al(2, "WARNING")]));
    expect(s).toEqual({ level: "warning", count: 2, muted: 0, banner: [] });
  });
  it("is red with a banner while a critical is active", () => {
    const c = al(3, "CRITICAL");
    const s = badgeState(alarms([al(1, "WARNING"), c]));
    expect(s.level).toBe("critical");
    expect(s.count).toBe(2);
    expect(s.banner).toEqual([c]);
  });
  it("trusts counts when the list is shorter", () => {
    const a = { ...alarms([]), counts: { warning: 0, critical: 1 } };
    expect(badgeState(a).level).toBe("critical");
    expect(badgeState(a).banner).toEqual([]);
  });
  it("orders critical first, newest first", () => {
    const out = sortActive([al(1, "WARNING", 5), al(2, "CRITICAL", 1), al(3, "WARNING", 9)]);
    expect(out.map((a) => a.id)).toEqual([2, 3, 1]);
    expect(alarmTitle("out_of_disk_space_time")).toBe("out of disk space time");
  });
});

describe("muted alarms", () => {
  it("a muted critical raises neither the count nor the bar", () => {
    const s = badgeState(alarms([al(1, "WARNING"), muted(al(2, "CRITICAL"))]));
    expect(s).toEqual({ level: "warning", count: 1, muted: 1, banner: [] });
  });
  it("only muted alarms: no count, no colour, but they are counted as muted", () => {
    const s = badgeState(alarms([muted(al(1, "WARNING"), 9999), muted(al(2, "CRITICAL"))]));
    expect(s).toEqual({ level: "none", count: 0, muted: 2, banner: [] });
  });
  it("a timed mute that ran out (the server drops it) counts again", () => {
    const before = badgeState(alarms([muted(al(2, "CRITICAL"), 500)]));
    const after = badgeState(alarms([al(2, "CRITICAL")]));
    expect(before.level).toBe("none");
    expect(after).toMatchObject({ level: "critical", count: 1, muted: 0 });
    expect(after.banner.map((a) => a.id)).toEqual([2]);
  });
  it("lists every mute, also of alarms not active now, by name", () => {
    const a = { ...alarms([muted(al(2, "CRITICAL")), al(3, "WARNING")]), mutes: [
      { name: "zz_gone", chart: "system.x", until: 10, at: 1 },
      { name: "a_2", chart: "system.cpu", until: null, at: 1 },
    ] };
    const items = mutedItems(a);
    expect(items.map((m) => [m.name, m.alarm?.id ?? null])).toEqual([["a_2", 2], ["zz_gone", null]]);
  });
  it("falls back to the alarms' own marks without a mutes list", () => {
    expect(mutedItems(alarms([muted(al(2, "CRITICAL"), 77), al(3, "WARNING")]))).toEqual([{ name: "a_2", chart: "system.cpu", until: 77, alarm: muted(al(2, "CRITICAL"), 77) }]);
    expect(mutedItems(null)).toEqual([]);
  });
  it("says until when", () => {
    const now = new Date(2026, 10, 21, 10, 0);
    expect(muteUntilText(null, now)).toBe("until unmuted");
    expect(muteUntilText(new Date(2026, 10, 21, 11, 0).getTime() / 1000, now)).toMatch(/^until \d/);
    expect(muteUntilText(new Date(2026, 10, 22, 11, 0).getTime() / 1000, now)).toMatch(/^until \D+ \d/);
  });
});

describe("closing the red bar", () => {
  beforeEach(() => window.localStorage.clear());
  it("stays closed for the alarms it showed", () => {
    const crit = [al(2, "CRITICAL", 100), al(3, "CRITICAL", 200)];
    expect(bannerShown(crit, [])).toBe(true);
    const closed = writeClosed(crit);
    expect(bannerShown(crit, closed)).toBe(false);
    expect(bannerShown(crit.slice(0, 1), readClosed())).toBe(false); // one of them cleared: still closed
  });
  it("a new critical alarm reopens it", () => {
    const closed = writeClosed([al(2, "CRITICAL", 100)]);
    expect(bannerShown([al(2, "CRITICAL", 100), al(4, "CRITICAL", 300)], closed)).toBe(true);
  });
  it("the same alarm turning critical again is new", () => {
    const closed = writeClosed([al(2, "CRITICAL", 100)]);
    expect(bannerShown([al(2, "CRITICAL", 900)], closed)).toBe(true);
  });
  it("no critical alarm: nothing to show", () => {
    expect(bannerShown([], [])).toBe(false);
  });
  it("is kept in this browser, and survives junk in storage", () => {
    writeClosed([al(2, "CRITICAL", 100)]);
    expect(JSON.parse(window.localStorage.getItem(BANNER_KEY)!)).toHaveLength(1);
    expect(parseClosed("{bad")).toEqual([]);
    expect(parseClosed('{"a":1}')).toEqual([]);
    expect(parseClosed('["x", 3, null]')).toEqual(["x"]);
    expect(parseClosed(null)).toEqual([]);
  });
});
