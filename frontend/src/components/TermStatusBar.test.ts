import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import type { Instance } from "../api/instance";
import { setInstance } from "../state/instance";
import { barClock, barTitle, clock, TermStatusBar, uptime } from "./TermStatusBar";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("uptime", () => {
  it("formats minutes, hours and days", () => {
    expect(uptime(1000, 1000 + 7 * 60)).toBe("7m");
    expect(uptime(0, 2 * 3600 + 15 * 60)).toBe("2h 15m");
    expect(uptime(0, 3 * 86400 + 4 * 3600 + 59)).toBe("3d 4h");
  });
  it("never goes negative (clock skew)", () => {
    expect(uptime(100, 50)).toBe("0m");
  });
});

describe("clock", () => {
  const t = new Date(Date.UTC(2025, 10, 8, 0, 42));
  it("shows the given zone's time and offset", () => {
    const utc = clock(t, true, "UTC");
    expect(utc.time).toBe("Sat 08 Nov 00:42");
    expect(utc.zone).toMatch(/^GMT(\+0)?$/); // engines differ on the zero offset
    expect(clock(t, false, "Asia/Tokyo")).toEqual({ time: "09:42", zone: "GMT+9" });
    expect(clock(t, false, "America/St_Johns")).toEqual({ time: "21:12", zone: "GMT-3:30" });
  });
  it("defaults to the browser's own zone", () => {
    const local = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(t);
    expect(clock(t, false).time).toBe(local);
  });
  it("gives empty strings for an unknown zone", () => {
    expect(clock(t, false, "Nowhere/Nothing")).toEqual({ time: "", zone: "" });
  });
});

describe("barClock: the browser's time and the server's", () => {
  // 22:42 UTC on Friday is 02:42 on Saturday in Baku (GMT+4)
  const t = new Date(Date.UTC(2025, 10, 7, 22, 42));
  it("two zones with different offsets: both times, the server's labelled", () => {
    expect(barClock(t, "Etc/UTC", "wide", "Asia/Baku")).toBe("Sat 08 Nov 02:42 GMT+4 · server Fri 07 Nov 22:42 UTC");
    expect(barClock(t, "Asia/Baku", "wide", "Etc/UTC")).toBe("Fri 07 Nov 22:42 UTC · server Sat 08 Nov 02:42 GMT+4");
    expect(barClock(t, "Asia/Kolkata", "medium", "America/St_Johns")).toBe("Fri 07 Nov 19:12 GMT-3:30 · server 04:12 GMT+5:30");
  });
  it("equal offsets: one time, labelled as both", () => {
    expect(barClock(t, "Asia/Baku", "wide", "Asia/Dubai")).toBe("Sat 08 Nov 02:42 GMT+4 · browser and server");
    expect(barClock(t, "Etc/UTC", "narrow", "Europe/London")).toBe("22:42 UTC · browser and server"); // London in winter
  });
  it("a narrow bar drops the server's date first, then the browser's", () => {
    expect(barClock(t, "Etc/UTC", "medium", "Asia/Baku")).toBe("Sat 08 Nov 02:42 GMT+4 · server 22:42 UTC");
    expect(barClock(t, "Etc/UTC", "narrow", "Asia/Baku")).toBe("02:42 GMT+4 · server 22:42 UTC");
    expect(barClock(t, "Asia/Baku", "narrow", "Asia/Dubai")).toBe("02:42 GMT+4 · browser and server");
  });
  it("without a server zone (an older backend), or one the browser does not know: the browser's only", () => {
    expect(barClock(t, null, "wide", "Asia/Baku")).toBe("Sat 08 Nov 02:42 GMT+4");
    expect(barClock(t, undefined, "narrow", "Asia/Baku")).toBe("02:42 GMT+4");
    expect(barClock(t, "Nowhere/Nothing", "narrow", "Asia/Baku")).toBe("02:42 GMT+4");
  });
});

describe("barTitle: the tooltip names only what the bar shows", () => {
  const t = new Date(Date.UTC(2025, 10, 7, 22, 42));
  it("two times, one time for both, the browser's only", () => {
    expect(barTitle(t, "Etc/UTC", "Asia/Baku")).toBe("Your browser's time, then the server's (Etc/UTC)");
    expect(barTitle(t, "Asia/Baku", "Asia/Dubai")).toBe("Your browser's time, the same as the server's (Asia/Baku)");
    expect(barTitle(t, null, "Asia/Baku")).toBe("Your browser's time");
  });
  it("a server zone this browser cannot use: says so, and names no server time", () => {
    const s = barTitle(t, "Nowhere/Nothing", "Asia/Baku");
    expect(s).toBe("Your browser's time (this browser does not know the server's time zone, Nowhere/Nothing)");
    expect(barClock(t, "Nowhere/Nothing", "narrow", "Asia/Baku")).not.toMatch(/server/);
  });
});

describe("TermStatusBar's clock", () => {
  const ok = { ok: true, detail: null };
  const inst = (timezone?: string): Instance => ({
    name: "workstation", hostname: "demo", user: "alice", home: "/home/alice", version: "test", roots: [],
    features: { tmux: { ...ok, version: "3.8", need: "3.8", bin: "tmux", active: true }, netdata: ok, gpu: ok, docker: ok, vscode: ok, git: ok },
    checked: 0, ...(timezone ? { timezone } : {}),
  });
  function render(i: Instance) {
    setInstance(i);
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(createElement(TermStatusBar, { session: null, paneId: "%1", host: null, onOpenPane: () => {} })));
    const spans = Array.from(host.querySelectorAll("span[title] > span")).map((s) => ({ cls: s.className, text: s.textContent }));
    act(() => root.unmount());
    host.remove();
    return spans;
  }

  it("shows one text per width, the narrow one on a phone, with the server's zone from the instance", () => {
    vi.useFakeTimers();
    try {
      const now = new Date(Date.UTC(2025, 10, 7, 22, 42));
      vi.setSystemTime(now);
      const spans = render(inst("Pacific/Kiritimati")); // GMT+14: never the test machine's offset in practice
      expect(spans).toEqual([
        { cls: "sm:hidden", text: barClock(now, "Pacific/Kiritimati", "narrow") },
        { cls: "hidden sm:inline lg:hidden", text: barClock(now, "Pacific/Kiritimati", "medium") },
        { cls: "hidden lg:inline", text: barClock(now, "Pacific/Kiritimati", "wide") },
      ]);
      expect(spans[0]!.text).not.toMatch(/Nov/); // no date on a narrow bar
      expect(render(inst())[2]!.text).toBe(barClock(now, null, "wide"));
    } finally {
      vi.useRealTimers();
    }
  });

  it("on a very narrow screen the server's time wraps to its own line instead of being cut off", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date(Date.UTC(2025, 10, 7, 22, 42)));
      setInstance(inst("Pacific/Kiritimati"));
      const host = document.createElement("div");
      document.body.appendChild(host);
      const root = createRoot(host);
      act(() => root.render(createElement(TermStatusBar, { session: null, paneId: "%1", host: "demo", onOpenPane: () => {} })));
      const clockSpan = host.querySelector("span[title]")!;
      const right = clockSpan.parentElement!;
      // the right-hand group may break between its pieces; each piece stays whole
      expect(right.className).toMatch(/\bwhitespace-normal\b/);
      const narrow = clockSpan.querySelector(".sm\\:hidden")!;
      const pieces = Array.from(narrow.children).map((c) => [c.className, c.textContent]);
      expect(pieces).toHaveLength(2);
      expect(pieces.every(([cls]) => /\bwhitespace-nowrap\b/.test(cls!))).toBe(true);
      expect(pieces[1]![1]).toMatch(/^· server /);
      act(() => root.unmount());
      host.remove();
    } finally {
      vi.useRealTimers();
    }
  });

  it("the tooltip follows barTitle", () => {
    setInstance(inst("Nowhere/Nothing"));
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(createElement(TermStatusBar, { session: null, paneId: "%1", host: null, onOpenPane: () => {} })));
    expect(host.querySelector("span[title]")!.getAttribute("title")).toMatch(/does not know the server's time zone/);
    act(() => root.unmount());
    host.remove();
  });
});
