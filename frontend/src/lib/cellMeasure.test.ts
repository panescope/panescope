import { describe, expect, it } from "vitest";
import { gridAt, largestFittingFont } from "./cellMeasure";

// Cell sizes measured in Chrome (Windows, Consolas, dpr 1).
const consolas = (f: number) => {
  const w = 0.5498 * f; // 7.697 px at 14, 7.478 at 13.6, 9.896 at 18
  const h = f < 12 ? 14 : f < 13.7 ? 16 : f < 15.5 ? 17 : f < 17 ? 19 : 22; // stepped rows
  return { w, h };
};

describe("largestFittingFont", () => {
  it("picks the font that fits the box that oscillated (180x42 in 1390x698)", () => {
    const f = largestFittingFont(consolas, { cols: 180, rows: 42 }, { w: 1390, h: 698 });
    expect(f).toBeLessThan(14); // 14 px is 714 px tall: overflows
    expect(42 * consolas(f).h).toBeLessThanOrEqual(698);
    expect(42 * consolas(f + 0.1).h > 698 || 180 * consolas(f + 0.1).w > 1390).toBe(true); // largest
  });
  it("180x38 in 1390x649 fits at 14 px (646 px tall), not 16", () => {
    expect(largestFittingFont(consolas, { cols: 180, rows: 38 }, { w: 1390, h: 649 })).toBeCloseTo(14, 1);
  });
  it("is capped and floored", () => {
    expect(largestFittingFont(consolas, { cols: 10, rows: 2 }, { w: 5000, h: 5000 })).toBe(22);
    expect(largestFittingFont(consolas, { cols: 500, rows: 200 }, { w: 100, h: 100 })).toBe(3);
  });
  it("treats zero measurements (no layout) as not fitting", () => {
    expect(largestFittingFont(() => ({ w: 0, h: 0 }), { cols: 80, rows: 24 }, { w: 800, h: 600 })).toBe(3);
  });
});

describe("gridAt", () => {
  it("fits whole cells", () => {
    expect(gridAt({ w: 7.697, h: 17 }, { w: 1390, h: 698 })).toEqual({ cols: 180, rows: 41 });
    expect(gridAt({ w: 0, h: 17 }, { w: 1390, h: 698 })).toBeNull();
  });
});
