import type { Alarm, Alarms } from "../api/system";
import { alarmTitle, badgeState, sortActive } from "./alarms";

const al = (id: number, status: Alarm["status"], since = 100): Alarm => ({ id, name: `a_${id}`, chart: "system.cpu", status, value: null, info: "", since });
const alarms = (active: Alarm[]): Alarms => ({
  ts: 0,
  active,
  log: [],
  counts: { warning: active.filter((a) => a.status === "WARNING").length, critical: active.filter((a) => a.status === "CRITICAL").length },
});

describe("alarm badge", () => {
  it("is empty without data or alarms", () => {
    expect(badgeState(null)).toEqual({ level: "none", count: 0, banner: [] });
    expect(badgeState(alarms([]))).toEqual({ level: "none", count: 0, banner: [] });
  });
  it("is amber for warnings, no banner", () => {
    const s = badgeState(alarms([al(1, "WARNING"), al(2, "WARNING")]));
    expect(s).toEqual({ level: "warning", count: 2, banner: [] });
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
