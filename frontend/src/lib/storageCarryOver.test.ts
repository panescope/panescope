import { carryOverStorage } from "./storageCarryOver";

beforeEach(() => localStorage.clear());

describe("carryOverStorage", () => {
  it("moves every panel.* key to panescope.* and removes the old one", () => {
    localStorage.setItem("panel.layout.v1", '{"theme":"dark","pinned":["%1"]}');
    localStorage.setItem("panel.compose.%3", "draft");
    localStorage.setItem("other", "x");
    expect(carryOverStorage(localStorage)).toBe(2);
    expect(localStorage.getItem("panescope.layout.v1")).toBe('{"theme":"dark","pinned":["%1"]}');
    expect(localStorage.getItem("panescope.compose.%3")).toBe("draft");
    expect(localStorage.getItem("panel.layout.v1")).toBeNull();
    expect(localStorage.getItem("panel.compose.%3")).toBeNull();
    expect(localStorage.getItem("other")).toBe("x");
    expect(carryOverStorage(localStorage)).toBe(0); // runs once in effect
  });

  it("never overwrites a new key that already exists", () => {
    localStorage.setItem("panel.files.wrap", "0");
    localStorage.setItem("panescope.files.wrap", "1");
    expect(carryOverStorage(localStorage)).toBe(0);
    expect(localStorage.getItem("panescope.files.wrap")).toBe("1");
    expect(localStorage.getItem("panel.files.wrap")).toBeNull();
  });

  it("does not throw when storage is missing or throws, and keeps the old key on a failed write", () => {
    expect(carryOverStorage(null)).toBe(0);
    const throwing = {
      get length(): number {
        throw new Error("SecurityError");
      },
    } as unknown as Storage;
    expect(() => carryOverStorage(throwing)).not.toThrow();

    const data = new Map<string, string>([["panel.layout.v1", "{}"]]);
    const full = {
      get length() {
        return data.size;
      },
      key: (i: number) => Array.from(data.keys())[i] ?? null,
      getItem: (k: string) => data.get(k) ?? null,
      setItem: () => {
        throw new Error("QuotaExceededError");
      },
      removeItem: (k: string) => data.delete(k),
    } as unknown as Storage;
    expect(carryOverStorage(full)).toBe(0);
    expect(data.get("panel.layout.v1")).toBe("{}");
  });
});
