import type { ChartData, Series } from "../../api/system";
import { buildOption, formatValue, latest, nearestIndex, PALETTE, ROLE, roleOf, seriesPlots, sumSeries, toPlot, unitOf, valuesAt } from "./chartModel";

const cd = (over: Partial<ChartData> = {}): ChartData => ({
  id: "system.net",
  title: "net",
  units: "kilobits/s",
  labels: ["received", "sent"],
  // Netdata order is newest first and "sent" is negative; the transform must fix both.
  data: [
    [300, 30, -3],
    [100, 10, -1],
    [200, null, -2],
  ],
  update_every: 100,
  after: 100,
  before: 300,
  ...over,
});

describe("ChartData → plot", () => {
  it("sorts rows, scales units and makes out-directions positive", () => {
    const p = toPlot(cd());
    expect(p.ts).toEqual([100, 200, 300]);
    expect(p.unit).toBe("bits/s");
    expect(p.series.map((s) => s.name)).toEqual(["received", "sent"]);
    expect(p.series[0]!.values).toEqual([10_000, null, 30_000]);
    expect(p.series[1]!.values).toEqual([1_000, 2_000, 3_000]);
    expect(p.series[0]!.color).toBe(ROLE.blue);
    expect(p.series[1]!.color).toBe(ROLE.orange);
  });

  it("keeps, folds into other, renames", () => {
    const cpu: ChartData = {
      ...cd(),
      units: "percentage",
      labels: ["softirq", "user", "system", "irq", "iowait"],
      data: [[1, 1, 40, 5, 0.5, 2]],
    };
    const p = toPlot(cpu, { keep: ["user", "system", "iowait"], other: "other", stacked: true });
    expect(p.series.map((s) => [s.name, s.values[0]])).toEqual([
      ["user", 40],
      ["system", 5],
      ["iowait", 2],
      ["other", 1.5],
    ]);
    expect(p.stacked).toBe(true);
    expect(p.series.map((s) => s.color)).toEqual([ROLE.blue, ROLE.orange, ROLE.yellow, ROLE.violet]);
    expect(sumSeries(p)).toEqual([48.5]);
    const r = toPlot(cd(), { rename: { received: "rx", sent: "tx" } });
    expect(r.series.map((s) => s.name)).toEqual(["rx", "tx"]);
    expect(r.series[0]!.color).toBe(ROLE.blue); // colour follows the meaning, not the label
  });

  it("converts MiB and reads latest values", () => {
    const ram: ChartData = { ...cd(), units: "MiB", labels: ["used", "free"], data: [[1, 2, 3], [2, 4, null]] };
    expect(latest(ram, "used")).toBe(4 * 1024 ** 2);
    expect(latest(ram, "free")).toBe(3 * 1024 ** 2);
    expect(latest(ram)).toBe(4 * 1024 ** 2);
    expect(latest(undefined)).toBeNull();
  });

  it("maps units and formats values", () => {
    expect(unitOf("KiB/s")).toEqual({ kind: "bytes/s", scale: 1024 });
    expect(unitOf("weird")).toEqual({ kind: "raw", scale: 1 });
    expect(formatValue("percent", 3.27)).toBe("3.3%");
    expect(formatValue("percent", 87.4, true)).toBe("87%");
    expect(formatValue("bytes", 1.5 * 1024 ** 3)).toBe("1.5 GiB");
    expect(formatValue("bytes", 35.4 * 1024 ** 2, true)).toBe("35 MiB");
    expect(formatValue("bits/s", 121_700_000)).toBe("121.7 Mb/s");
    expect(formatValue("bits/s", 50)).toBe("50 b/s");
    expect(formatValue("celsius", 64.6)).toBe("65°C");
    expect(formatValue("load", null)).toBe("—");
  });

  it("finds the nearest sample for the crosshair", () => {
    expect(nearestIndex([], 5)).toBe(-1);
    expect(nearestIndex([10, 20, 30], 0)).toBe(0);
    expect(nearestIndex([10, 20, 30], 24)).toBe(1);
    expect(nearestIndex([10, 20, 30], 26)).toBe(2);
    expect(nearestIndex([10, 20, 30], 99)).toBe(2);
    const p = toPlot(cd());
    expect(valuesAt(p, 190)).toEqual({ t: 200, rows: [{ name: "received", color: ROLE.blue, value: null }, { name: "sent", color: ROLE.orange, value: 2000 }] });
    expect(valuesAt(p, 5000)).toBeNull(); // far off the data
  });

  it("builds an ECharts option with fixed colours per theme", () => {
    const p = toPlot(cd());
    const light = buildOption({ plot: p, dark: false, window: { after: 100, before: 300 } }) as { series: { color: string; data: unknown[]; stack?: string }[]; xAxis: { min: number; max: number } };
    const dark = buildOption({ plot: p, dark: true, window: { after: 100, before: 300 } }) as typeof light;
    expect(light.series.map((s) => s.color)).toEqual([PALETTE.light[0], PALETTE.light[1]]);
    expect(dark.series.map((s) => s.color)).toEqual([PALETTE.dark[0], PALETTE.dark[1]]);
    expect(light.series[0]!.data).toEqual([[100_000, 10_000], [200_000, null], [300_000, 30_000]]);
    expect(light.xAxis).toMatchObject({ min: 100_000, max: 300_000 });
    expect(light.series[0]!.stack).toBeUndefined();
    const stacked = buildOption({ plot: { ...p, stacked: true }, dark: false, window: { after: 100, before: 300 } }) as typeof light;
    expect(stacked.series.every((s) => s.stack === "total")).toBe(true);
  });

  it("has stable roles for meanings", () => {
    expect(roleOf("reads")).toBe(roleOf("received"));
    expect(roleOf("writes")).toBe(roleOf("sent"));
    expect(roleOf("used")).not.toBe(roleOf("avail"));
    expect(roleOf("unknown-dim", 9)).toBe(1);
  });

  it("turns recorder series into detail plots", () => {
    const s: Series = { resolution: 300, ts: [1, 2], cpu: [10, 20], rss: [1, 2], gpu_mem: [null, null], io_read: [null, 5], io_write: [null, 1], cpu_max: [15, 25], rss_max: [2, 3] };
    const p = seriesPlots(s);
    expect(p.cpu.series.map((x) => x.name)).toEqual(["cpu avg", "cpu max"]);
    expect(p.cpu.series[1]!.dashed).toBe(true);
    expect(p.gpu).toBeNull();
    expect(p.io!.series.map((x) => x.name)).toEqual(["read", "write"]);
    const raw = seriesPlots({ ...s, resolution: 30, cpu_max: undefined, rss_max: undefined, gpu_mem: [0, 5], io_read: [null, null], io_write: [null, null] });
    expect(raw.cpu.series.map((x) => x.name)).toEqual(["cpu"]);
    expect(raw.gpu).not.toBeNull();
    expect(raw.io).toBeNull();
  });
});
