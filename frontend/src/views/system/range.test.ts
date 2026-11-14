import { refreshMs, absWindow, apiWindow, fromLocalInput, isLive, MAX_REL, MIN_ABS, MIN_SPAN, parseRange, pointsFor, rangeLabel, resetZoom, spanSeconds, toLocalInput, zoomTo } from "./range";

describe("range", () => {
  it("parses defensively", () => {
    expect(parseRange("")).toEqual({ preset: "15m", abs: null });
    expect(parseRange("?range=bogus")).toEqual({ preset: "15m", abs: null });
    expect(parseRange("?range=30d")).toEqual({ preset: "30d", abs: null });
    // before ≤ after, too old, not integers → no window
    expect(parseRange("?after=1794100000&before=1794100000").abs).toBeNull();
    expect(parseRange("?after=1000&before=2000").abs).toBeNull();
    expect(parseRange("?after=-900&before=0").abs).toBeNull();
    expect(parseRange("?after=1794100000.5&before=1794200000").abs).toBeNull();
    expect(parseRange("?range=6h&after=1794100000&before=1794200000")).toEqual({ preset: "6h", abs: { after: 1794100000, before: 1794200000 } });
  });

  it("gives API and axis windows", () => {
    const live = { preset: "1h" as const, abs: null };
    expect(isLive(live)).toBe(true);
    expect(apiWindow(live)).toEqual({ after: -3600, before: 0 });
    expect(absWindow(live, 1794100000)).toEqual({ after: 1794096400, before: 1794100000 });
    expect(spanSeconds(live)).toBe(3600);
    const abs = { preset: "1h" as const, abs: { after: 1794000000, before: 1794000600 } };
    expect(isLive(abs)).toBe(false);
    expect(apiWindow(abs)).toEqual({ after: 1794000000, before: 1794000600 });
    expect(spanSeconds(abs)).toBe(600);
    expect(resetZoom(abs)).toEqual(live);
  });

  it("zooms to a dragged range, in either direction, clamped", () => {
    const r = { preset: "6h" as const, abs: null };
    const now = 1794100000;
    expect(zoomTo(r, now - 600.4, now - 1200.7, now)).toEqual({ preset: "6h", abs: { after: now - 1201, before: now - 600 } });
    // Never past now.
    expect(zoomTo(r, now - 600, now + 500, now).abs).toEqual({ after: now - 600, before: now });
    // Too narrow → widened to MIN_SPAN around the middle, still ≤ now.
    const z = zoomTo(r, now - 10, now - 5, now).abs!;
    expect(z.before - z.after).toBeGreaterThanOrEqual(MIN_SPAN);
    expect(z.before).toBeLessThanOrEqual(now);
    // Never before 2020 or more than 400 days back (D32), and still a valid window.
    const old = zoomTo(r, 100, MIN_ABS + 3600, now).abs!;
    expect(old.after).toBe(Math.max(MIN_ABS, now - MAX_REL));
    expect(old.before - old.after).toBeGreaterThanOrEqual(MIN_SPAN);
    expect(zoomTo(r, 100, MIN_ABS + 3600, MIN_ABS + 86400).abs!.after).toBe(MIN_ABS);
  });

  it("chooses points from the chart width", () => {
    expect(pointsFor(0)).toBe(300);
    expect(pointsFor(20)).toBe(50);
    expect(pointsFor(333)).toBe(300);
    expect(pointsFor(1900)).toBe(600);
  });

  it("labels and converts datetime-local values", () => {
    expect(rangeLabel({ preset: "24h", abs: null })).toBe("Last 24 hours");
    const fmt = (t: number) => (t === 1 ? "11-08 10:01" : "11-08 10:07");
    expect(rangeLabel({ preset: "1h", abs: { after: 1, before: 2 } }, fmt)).toBe("11-08 10:01–10:07");
    const t = 1794100020;
    expect(fromLocalInput(toLocalInput(t))).toBe(t - (t % 60));
    expect(fromLocalInput("")).toBeNull();
  });

  it("refreshes live data every 5 s, but not faster than new points arrive", () => {
    expect(refreshMs({ preset: "15m", abs: null }, 300)).toBe(5000);
    expect(refreshMs({ preset: "1h", abs: null }, 600)).toBe(6000);
    expect(refreshMs({ preset: "7d", abs: null }, 600)).toBe(1008000);
  });
});
