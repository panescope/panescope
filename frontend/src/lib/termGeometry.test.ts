import { fitFont, followX, resolveMode } from "./termGeometry";
import { clampGrid, gridFor } from "./termGeometry";

describe("termGeometry", () => {
  it("fitFont scales the cell grid into the box", () => {
    // 10x20 px cells at 14px, 200x51 grid, 1000x600 box → width-bound k = 0.5 → 7px
    expect(fitFont({ w: 10, h: 20 }, 14, { cols: 200, rows: 51 }, { w: 1000, h: 600 })).toBe(7);
    expect(fitFont({ w: 10, h: 20 }, 14, { cols: 10, rows: 5 }, { w: 1000, h: 600 })).toBe(22);
  });
  it("auto mode picks pan below a readable fitted font", () => {
    expect(resolveMode("auto", 4.2)).toBe("pan");
    expect(resolveMode("auto", 11)).toBe("fit");
    expect(resolveMode("fit", 3)).toBe("fit");
    expect(resolveMode("pan", 20)).toBe("pan");
  });
  it("followX keeps the cursor in view", () => {
    expect(followX(0, 375, 1400, 100)).toBeNull();
    expect(followX(0, 375, 1400, 900)).toBe(713);
    expect(followX(0, 375, 300, 900)).toBeNull();
    expect(followX(1000, 375, 1400, 1390)).toBe(1025);
  });
});

describe("explicit window size helpers", () => {
  it("fits a phone box at a readable font", () => {
    // 7.2 x 17 px cells at 12 px -> 359 x 640 px box
    expect(gridFor({ w: 7.2, h: 17 }, 12, 12, { w: 359, h: 640 })).toEqual({ cols: 49, rows: 37 });
  });
  it("scales the cell with the font", () => {
    expect(gridFor({ w: 7.2, h: 17 }, 12, 24, { w: 359, h: 640 })).toEqual({ cols: 24, rows: 18 });
  });
  it("clamps to the backend limits", () => {
    expect(clampGrid(5, 9999)).toEqual({ cols: 20, rows: 200 });
    expect(clampGrid(NaN, NaN)).toEqual({ cols: 80, rows: 24 });
    expect(gridFor({ w: 0, h: 0 }, 12, 12, { w: 100, h: 100 })).toEqual({ cols: 80, rows: 24 });
  });
});
