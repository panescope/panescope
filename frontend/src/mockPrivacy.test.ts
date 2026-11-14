// P57, P59: the demo mock ships in every build and feeds the public screenshots, so it holds
// invented data only. Every file under src/mock is matched against the private deny list
// (src/test/deny.ts), which no tracked file spells out; without it the scan skips and says why.
// Free text that no pattern finds is checked by reading, not here.
import { INVENTED, denyHits, loadDeny } from "./test/deny";

const files = import.meta.glob("./mock/**/*", { query: "?raw", import: "default", eager: true }) as Record<string, string>;
const deny = loadDeny();

describe("mock: invented data only (P57)", () => {
  it("reads every mock file", () => {
    expect(Object.keys(files).length).toBeGreaterThanOrEqual(6);
  });

  if (!deny.pattern) {
    console.warn(deny.skip); // the reporter does not print a skipped test's name
    it.skip(deny.skip, () => {});
    return;
  }
  const re = deny.pattern;

  it("no line matches the deny list", () => {
    expect(denyHits(re, files, deny.allowed)).toEqual([]);
  });

  it("the deny list leaves the invented names usable", () => {
    for (const s of INVENTED) expect(re.test(s)).toBe(false);
  });
});
