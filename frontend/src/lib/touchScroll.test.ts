import { describe, expect, it } from "vitest";
import { swipeLines } from "./touchScroll";

describe("swipeLines", () => {
  it("emits whole lines and keeps the remainder", () => {
    expect(swipeLines(35, 16)).toEqual({ lines: 2, rest: 3 });
    expect(swipeLines(-35, 16)).toEqual({ lines: -2, rest: -3 });
  });
  it("emits nothing below one line", () => {
    expect(swipeLines(15, 16)).toEqual({ lines: 0, rest: 15 });
  });
  it("ignores a zero line height", () => {
    expect(swipeLines(50, 0)).toEqual({ lines: 0, rest: 50 });
  });
});
