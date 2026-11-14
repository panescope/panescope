// P9, P57, P59: no private name in the frontend sources. Every file under src outside src/mock
// (src/mockPrivacy.test.ts covers that), tests included, is matched against the private deny list
// (src/test/deny.ts); without it the scan skips and says why. (Vite's glob leaves out this file
// itself, which holds no pattern.)
import { denyHits, loadDeny } from "./test/deny";

const files = import.meta.glob(["./**/*", "!./mock/**"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;
const deny = loadDeny();

describe("frontend sources: no private name (P9, P57)", () => {
  it("reads the sources", () => {
    expect(Object.keys(files).some((p) => p.endsWith("components/Dialogs.tsx"))).toBe(true);
    expect(Object.keys(files)).toContain("./mockPrivacy.test.ts");
    expect(Object.keys(files)).toContain("./test/deny.ts");
    expect(Object.keys(files).some((p) => p.startsWith("./mock/"))).toBe(false);
  });

  if (!deny.pattern) {
    console.warn(deny.skip); // the reporter does not print a skipped test's name
    it.skip(deny.skip, () => {});
    return;
  }
  const re = deny.pattern;

  it("no line anywhere matches the deny list", () => {
    expect(denyHits(re, files, deny.allowed)).toEqual([]);
  });
});
