import { compileDeny, denyHits, parseDeny } from "./deny";

describe("deny list format (src/test/deny.ts)", () => {
  it("reads one pattern per line, skips comments and blanks", () => {
    expect(parseDeny("# comment\n\n  alpha  \nbe+ta\n#gamma\n")).toEqual(["alpha", "be+ta"]);
    const re = compileDeny(["alpha", "be+ta"]);
    expect(re.test("x ALPHA y")).toBe(true);
    expect(re.test("beeeta")).toBe(true);
    expect(re.test("gamma")).toBe(false);
  });

  it("refuses an empty list and a bad pattern", () => {
    expect(() => parseDeny("# only a comment\n")).toThrow(/no pattern/);
    expect(() => parseDeny("ok\n(unclosed\n")).toThrow(/bad deny pattern/);
  });

  it("reports lines and paths that match", () => {
    expect(denyHits(/secret/i, { "./a.ts": "x\nmy Secret\n", "./secret.ts": "" })).toEqual(["./a.ts:2: my Secret", "./secret.ts: (path)"]);
  });
});
