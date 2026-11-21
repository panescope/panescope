import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { vi } from "vitest";
import type { Alarm, Alarms } from "../api/system";
import { AlarmBadge, CriticalBanner } from "./Alarms";
import AlarmList from "./AlarmList";
import { BANNER_KEY, bannerKey } from "../state/alarms";

const api = vi.hoisted(() => ({ muteAlarm: vi.fn(), unmuteAlarm: vi.fn() }));
vi.mock("../api/alarms", () => ({ ...api, fetchAlarms: vi.fn() }));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const al = (id: number, name: string, status: Alarm["status"], since = 100, mute: Alarm["mute"] = null): Alarm => ({ id, name, chart: "system.ram", status, value: "97 %", info: `${name} info`, since, mute });
const answer = (active: Alarm[], mutes: Alarms["mutes"] = []): Alarms => {
  const loud = active.filter((a) => !a.mute);
  return {
    ts: 0, active, log: [], mutes, mutes_warning: null,
    counts: { warning: loud.filter((a) => a.status === "WARNING").length, critical: loud.filter((a) => a.status === "CRITICAL").length, muted: active.length - loud.length },
  };
};

describe("alarms in the shell", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    window.localStorage.clear();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    api.muteAlarm.mockReset().mockResolvedValue({ mutes: [] });
    api.unmuteAlarm.mockReset().mockResolvedValue({ mutes: [] });
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    document.body.innerHTML = "";
  });

  const bar = () => host.querySelector("[data-testid=critical-banner]");

  it("a muted critical alarm raises neither the count nor the bar", () => {
    const a = answer([al(1, "ram_in_use", "CRITICAL", 100, { until: null }), al(2, "disk_full", "WARNING")]);
    act(() => root.render(<><AlarmBadge alarms={a} error={null} /><CriticalBanner alarms={a} /></>));
    expect(host.querySelector("[data-testid=alarm-count]")!.textContent).toBe("1");
    expect(host.querySelector("button")!.getAttribute("aria-label")).toBe("1 active alarm (1 muted)");
    expect(bar()).toBeNull();
  });

  it("the bar closes, stays closed, and comes back for a new critical alarm", () => {
    const one = answer([al(1, "ram_in_use", "CRITICAL", 100)]);
    act(() => root.render(<CriticalBanner alarms={one} />));
    expect(bar()!.textContent).toContain("ram in use");
    act(() => (bar()!.querySelector("button[aria-label='Close the critical alarm bar']") as HTMLButtonElement).click());
    expect(bar()).toBeNull();
    act(() => root.render(<CriticalBanner alarms={answer([al(1, "ram_in_use", "CRITICAL", 100)])} />)); // the next poll
    expect(bar()).toBeNull();
    // closed in this browser: a fresh mount (a reload) keeps it closed
    act(() => root.unmount());
    root = createRoot(host);
    act(() => root.render(<CriticalBanner alarms={one} />));
    expect(bar()).toBeNull();
    // a new critical alarm reopens it, showing all of them
    act(() => root.render(<CriticalBanner alarms={answer([al(1, "ram_in_use", "CRITICAL", 100), al(3, "gpu_hot", "CRITICAL", 300)])} />));
    expect(bar()!.textContent).toContain("gpu hot");
    expect(bar()!.textContent).toContain("ram in use");
  });

  it("a bar closed in another tab of this browser closes here too, without a reload", () => {
    const crit = al(1, "ram_in_use", "CRITICAL", 100);
    const one = answer([crit]);
    act(() => root.render(<CriticalBanner alarms={one} />));
    expect(bar()).not.toBeNull();
    // the other tab writes the closed set; this tab only hears the storage event
    const value = JSON.stringify([bannerKey(crit)]);
    window.localStorage.setItem(BANNER_KEY, value);
    act(() => window.dispatchEvent(new StorageEvent("storage", { key: BANNER_KEY, newValue: value })));
    expect(bar()).toBeNull();
    // the other tab clearing the storage brings the bar back
    window.localStorage.clear();
    act(() => window.dispatchEvent(new StorageEvent("storage", { key: null })));
    expect(bar()).not.toBeNull();
  });

  it("the list mutes with a time, groups muted alarms and unmutes", async () => {
    const changed = vi.fn();
    const a = answer([al(1, "ram_in_use", "CRITICAL"), al(2, "disk_full", "WARNING", 50, { until: 2_000_000_000 })], [
      { name: "disk_full", chart: "system.ram", until: 2_000_000_000, at: 1 },
      { name: "old_alarm", chart: "system.cpu", until: null, at: 1 },
    ]);
    act(() => root.render(<AlarmList alarms={a} error={null} onClose={() => {}} onChanged={changed} />));
    const body = document.body;
    expect(body.querySelector("[data-testid=alarms-active-heading]")!.textContent).toBe("Active (1) · 2 muted");
    const activeItem = body.querySelector("[data-alarm=ram_in_use]")!;
    act(() => (activeItem.querySelector("button") as HTMLButtonElement).click());
    const eight = [...activeItem.querySelectorAll("button")].find((b) => b.textContent === "8 hours")!;
    await act(async () => eight.click());
    expect(api.muteAlarm).toHaveBeenCalledWith("ram_in_use", "system.ram", "8h");
    expect(changed).toHaveBeenCalledTimes(1);
    const mutedRows = [...body.querySelectorAll("[data-muted-alarm]")];
    expect(mutedRows.map((r) => r.getAttribute("data-muted-alarm"))).toEqual(["disk_full", "old_alarm"]);
    expect(mutedRows[1]!.textContent).toContain("not active");
    expect(mutedRows[1]!.textContent).toContain("until unmuted");
    const unmute = [...mutedRows[0]!.querySelectorAll("button")].find((b) => b.textContent?.includes("Unmute"))!;
    await act(async () => unmute.click());
    expect(api.unmuteAlarm).toHaveBeenCalledWith("disk_full", "system.ram");
  });

  it("a failed mute is shown, and the broken mutes file is a warning", async () => {
    api.muteAlarm.mockRejectedValue(new Error("Forbidden"));
    const a = { ...answer([al(1, "ram_in_use", "CRITICAL")]), mutes_warning: "the alarm mutes file is not valid JSON; no alarm is muted" };
    act(() => root.render(<AlarmList alarms={a} error={null} onClose={() => {}} />));
    expect(document.body.textContent).toContain("no alarm is muted");
    const item = document.body.querySelector("[data-alarm=ram_in_use]")!;
    act(() => (item.querySelector("button") as HTMLButtonElement).click());
    const forever = [...item.querySelectorAll("button")].find((b) => b.textContent === "Until I unmute")!;
    await act(async () => forever.click());
    expect(api.muteAlarm).toHaveBeenCalledWith("ram_in_use", "system.ram", null);
    expect(document.body.textContent).toContain("Forbidden");
  });
});
