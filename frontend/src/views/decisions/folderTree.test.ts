import { createDecisionsMock } from "../../mock/decisions";
import { connected, FOLDER_KEY, folderText, folderTree, isBelow, projectOf, storedFolder, storeFolder } from "./folderTree";

const HOME = "/home/alice";
const ROOTS = [{ name: "Projects", path: "/home/alice/Projects" }];

describe("decisions: the folder rule (as the backend's folders.py)", () => {
  it("compares whole path parts", () => {
    expect(isBelow("/home/alice/ab", "/home/alice/a")).toBe(false);
    expect(isBelow("/home/alice/a/b", "/home/alice/a")).toBe(true);
    expect(isBelow("/home/alice/a", "/home/alice/a")).toBe(false);
    expect(isBelow("/x", "/")).toBe(true);
  });

  it("connects the same folder, below it, and above it up to home only", () => {
    const f = "/home/alice/Projects/webapp/api";
    expect(connected(f, f, HOME)).toBe(true);
    expect(connected(f, f + "/v2", HOME)).toBe(true);
    expect(connected(f, "/home/alice/Projects/webapp", HOME)).toBe(true);
    expect(connected(f, HOME, HOME)).toBe(true);
    expect(connected(f, "/home", HOME)).toBe(false);
    expect(connected(f, "/home/alice/Projects/web", HOME)).toBe(false);
    expect(connected("/srv/data/x", "/srv/data", HOME)).toBe(false);
    expect(connected(f, null, HOME)).toBe(false);
  });
});

describe("decisions: the folder tree", () => {
  it("names the project a folder sits in", () => {
    expect(projectOf("/home/alice/Projects/webapp/api", ROOTS)).toBe("/home/alice/Projects/webapp");
    expect(projectOf("/home/alice/Projects/webapp", ROOTS)).toBe("/home/alice/Projects/webapp");
    expect(projectOf("/home/alice/Projects", ROOTS)).toBeNull();
    expect(projectOf("/home/alice/infra", ROOTS)).toBeNull();
  });

  it("lists folders with decisions as a tree, projects by name, parents first, counts below", () => {
    const t = folderTree(
      ["/home/alice/Projects/webapp/deploy", "/home/alice/Projects/webapp/deploy", "/home/alice/infra", "/home/alice/Projects/status-page", "/home/alice/Projects/status-page/docs/api", null, undefined, "/srv/shared"],
      ROOTS,
      HOME,
    );
    expect(t.map((n) => n.path)).toEqual([
      "/home/alice/Projects/status-page",
      "/home/alice/Projects/status-page/docs/api",
      "/home/alice/Projects/webapp",
      "/home/alice/Projects/webapp/deploy",
      "/home/alice/infra",
      "/srv/shared",
    ]);
    expect(t.map((n) => `${n.depth}:${n.label}:${n.project}:${n.count}`)).toEqual([
      "0:status-page:true:2",
      "1:docs/api:false:1",
      "0:webapp:true:2",
      "1:deploy:false:2",
      "0:~/infra:false:1",
      "0:/srv/shared:false:1",
    ]);
  });

  it("keeps /a/b and /a-b apart and sorts by parts", () => {
    const t = folderTree(["/srv/a-b", "/srv/a/b", "/srv/a"], [], HOME);
    expect(t.map((n) => `${n.depth}:${n.label}`)).toEqual(["0:/srv/a", "1:b", "0:/srv/a-b"]);
  });

  it("is empty without folders, and a card without one says so", () => {
    expect(folderTree([null, undefined], ROOTS, HOME)).toEqual([]);
    expect(folderText(null, HOME)).toBe("no folder");
    expect(folderText("/home/alice/Projects/x", HOME)).toBe("~/Projects/x");
  });
});

describe("decisions: the remembered folder", () => {
  beforeEach(() => localStorage.clear());

  it("round-trips a folder and All", () => {
    expect(storedFolder()).toBeNull();
    storeFolder("/home/alice/Projects/webapp");
    expect(storedFolder()).toBe("/home/alice/Projects/webapp");
    storeFolder(null);
    expect(storedFolder()).toBeNull();
  });

  it("ignores a stored value that is not an absolute one-line path", () => {
    for (const v of ["relative/x", "/a\nb", "/" + "x".repeat(1100)]) {
      localStorage.setItem(FOLDER_KEY, v);
      expect(storedFolder()).toBeNull();
    }
  });

  it("works when storage throws", () => {
    const get = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const set = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(storedFolder()).toBeNull();
    expect(() => storeFolder("/x")).not.toThrow();
    get.mockRestore();
    set.mockRestore();
  });
});

describe("decisions: the filter (mock server)", () => {
  type L = { decisions: { folder: string | null; status: string }[]; open: number; flags: { folder: string | null }[]; flags_open: number };
  const get = async (m: ReturnType<typeof createDecisionsMock>, q = "") => {
    const r = m.handle("GET", new URL("http://x/api/decisions" + q), {})!;
    return { status: r.status, body: (await r.json()) as L };
  };

  it("shows everything without a folder, with each entry's folder", async () => {
    const { body } = await get(createDecisionsMock());
    expect(body.decisions).toHaveLength(4);
    expect(body.decisions.map((d) => d.folder)).toContain(null);
    expect(body.flags.every((f) => typeof f.folder === "string")).toBe(true);
  });

  it("narrows by the rule, counts included, and never shows a decision without a folder", async () => {
    const m = createDecisionsMock();
    const web = await get(m, "?folder=" + encodeURIComponent("/home/alice/Projects/webapp"));
    expect(web.body.decisions.map((d) => d.folder)).toEqual(["/home/alice/Projects/webapp/deploy"]);
    expect(web.body.open).toBe(1);
    expect(web.body.flags.map((f) => f.folder)).toEqual(["/home/alice/Projects/webapp"]);
    const deep = await get(m, "?folder=" + encodeURIComponent("/home/alice/Projects/webapp/deploy/x"));
    expect(deep.body.decisions).toHaveLength(1);
    expect(deep.body.flags).toHaveLength(1);
    const home = await get(m, "?folder=/home/alice");
    expect(home.body.decisions).toHaveLength(3);
    expect(home.body.flags).toHaveLength(2);
  });

  it("refuses a relative or repeated folder", async () => {
    const m = createDecisionsMock();
    expect((await get(m, "?folder=webapp")).status).toBe(422);
    expect((await get(m, "?folder=/a&folder=/b")).status).toBe(422);
  });
});

describe("decisions: the tab count ignores the filter", () => {
  it("polls every decision, whatever folder this browser picked", async () => {
    const { decisionsApi } = await import("../../api/decisions");
    const { refreshDecisions } = await import("../../state/decisions");
    storeFolder("/home/alice/Projects/webapp");
    const list = vi.spyOn(decisionsApi, "list").mockResolvedValue({ decisions: [], open: 0 });
    await refreshDecisions();
    expect(list).toHaveBeenCalledWith();
    list.mockRestore();
    localStorage.clear();
  });
});
