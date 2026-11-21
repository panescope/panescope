import { compileDeny, denyHit, denyHits, parseAllow, parseDeny } from "./deny";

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

  it("allowed values clear only their own exact text", () => {
    const ok = parseAllow("# exact values\n Secretname Jr \n\nalice@example.org\n");
    expect(ok).toEqual(["alice@example.org", "Secretname Jr"]);
    expect(denyHit(/secretname|alice@example/i, "By Secretname Jr <alice@example.org>", ok)).toBe(false);
    const re = /secretname|alice@example/i;
    expect(denyHits(re, { "./a.ts": "By Secretname Jr <alice@example.org>\nand secretname\nSecretname Sr\n" }, ok)).toEqual([
      "./a.ts:2: and secretname",
      "./a.ts:3: Secretname Sr",
    ]);
  });

  it.each([
    [/examplecorp/i, "Jane Examplecorp", true], // an allowed value never eats part of a longer match
    [/jane example|examplecorp/i, "Jane Examplecorp", true], // nor hides an overlapping one
    [/example|examplecorp/i, "Jane Examplecorp", true], // nor a longer one from the same start
    [/example/i, "By Jane Example.", false],
    [/example/i, "By Jane Example and example", true],
    [/\bexample\b/i, "By Jane Example, Jane Examples", false],
  ])("a match is cleared only wholly inside an allowed value (%s, %s)", (re, text, found) => {
    expect(denyHit(re, text, ["Jane Example"])).toBe(found);
  });

  it.each([
    [/zorblax roe(?=corp)/i, "Zorblax Roecorp", true], // the lookahead's context lies past the value
    [/zorblax roe(?:x(?=corp))??/i, "Zorblax Roexcorp", true], // a longer match needs it too
    [/(?<=corp )zorblax/i, "corp Zorblax Roe", true], // the lookbehind's context lies before it
    [/\Bzorblax/i, "xZorblax Roe", true],
    [/\Broe/i, "xZorblax Roe", false], // \B holds inside the value itself
    [/zorblax roe/i, "Zorblax Roe x", false],
    [/zorblax roe(?:x(?!(?!corp)))??/i, "Zorblax Roexcorp", true], // a doubly negated lookahead is one
    [/zorblax roe(?!x)/i, "Zorblax Roe", true], // any lookaround turns clearing off: (?!
    [/(?<![a-z])zorblax roe/i, "Zorblax Roe", true], // (?<!
    [/(?<=)zorblax roe/i, "Zorblax Roe", true], // (?<=
  ])("an allowed value clears no match that needs the text around it (%s, %s)", (re, text, found) => {
    expect(denyHit(re, text, ["Zorblax Roe"])).toBe(found);
  });

  it.each(["Zorblax Roe\nalice@example.org\nThird Value\n", "Zorblax Roe\nalice\n", "Zorblax Roe\na\u{1F600}bcd\n"])(
    "the allow list holds at most two values of six characters (%j)",
    (text) => {
      expect(() => parseAllow(text)).toThrow(/at most 2 values of 6 or more/);
    },
  );
});
