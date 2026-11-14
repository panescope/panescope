import { describe, expect, it } from "vitest";
import { clock, uptime } from "./TermStatusBar";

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
