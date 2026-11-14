import { describe, expect, it } from "vitest";
import { fromPixel, hasAxes, toPixel, type ECharts } from "./echarts";

// A stand-in for an ECharts instance: only what the helpers touch.
function fake(opts: { option?: object; disposed?: boolean; throws?: boolean; px?: number }): ECharts {
  const conv = () => {
    if (opts.throws) throw new TypeError("Cannot read properties of undefined (reading 'queryComponents')");
    return opts.px ?? 42;
  };
  return {
    isDisposed: () => !!opts.disposed,
    getOption: () => opts.option as never,
    convertToPixel: conv,
    convertFromPixel: conv,
  } as unknown as ECharts;
}

describe("pixel helpers never throw (blank-page regression)", () => {
  it("a chart that has no axes yet gives null instead of throwing", () => {
    const c = fake({ option: {}, throws: true });
    expect(hasAxes(c)).toBe(false);
    expect(toPixel(c, { xAxisIndex: 0 }, 1)).toBeNull();
    expect(fromPixel(c, { xAxisIndex: 0 }, 1)).toBeNull();
  });
  it("null, disposed or option-less charts give null", () => {
    expect(toPixel(null, { xAxisIndex: 0 }, 1)).toBeNull();
    expect(toPixel(fake({ disposed: true, option: { xAxis: [{}] } }), { xAxisIndex: 0 }, 1)).toBeNull();
    expect(toPixel(fake({ option: undefined }), { xAxisIndex: 0 }, 1)).toBeNull();
  });
  it("a throw from ECharts even with axes is swallowed", () => {
    expect(toPixel(fake({ option: { xAxis: [{}] }, throws: true }), { yAxisIndex: 0 }, 1)).toBeNull();
  });
  it("converts normally once the chart has axes; non-finite → null", () => {
    expect(toPixel(fake({ option: { xAxis: [{}] }, px: 17 }), { xAxisIndex: 0 }, 1)).toBe(17);
    expect(fromPixel(fake({ option: { xAxis: [{}] }, px: Number.NaN }), { xAxisIndex: 0 }, 1)).toBeNull();
  });
});
