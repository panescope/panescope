import { createDecisionsMock } from "../../mock/decisions";
import {
  connected, FOLDER_KEY, folderText, folderTree, inPlace, isBelow, machineHome, machinesOf, narrow, parsePlace, PLACE_KEY, placeValue,
  projectOf, storedFolder, storedPlace, storeFolder, storePlace,
} from "./folderTree";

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
    expect(body.decisions).toHaveLength(6);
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

  it("filters by machine and keeps machines apart, as the backend does", async () => {
    const m = createDecisionsMock();
    const box = await get(m, "?machine=build-box");
    expect(box.body.decisions.map((d) => d.folder)).toEqual(["/home/bob/Projects/render"]);
    expect(box.body.flags).toHaveLength(1);
    // the same folder text, asked without a machine, is a folder of this server: none there
    expect((await get(m, "?folder=/home/bob/Projects/render")).body.decisions).toHaveLength(0);
    const win = await get(m, "?machine=lab-laptop&folder=/C:/Users/carol/Projects/notes/sub");
    expect(win.body.decisions).toHaveLength(1);
    expect((await get(m, "?machine=Bad")).status).toBe(422);
    expect((await get(m, "?machine=a&machine=b")).status).toBe(422);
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

describe("decisions: machines", () => {
  beforeEach(() => localStorage.clear());

  it("reads another machine's home from a folder there (the backend's machine_home)", () => {
    expect(machineHome("/home/u/a/b")).toBe("/home/u");
    expect(machineHome("/Users/u/x")).toBe("/Users/u");
    expect(machineHome("/C:/Users/u/x")).toBe("/C:/Users/u");
    expect(machineHome("/root/x")).toBe("/root");
    for (const f of ["/srv/x", "/home", "/C:/x", "/", "/CC:/Users/u"]) expect(machineHome(f)).toBeNull();
  });

  it("keeps machines apart: a folder is one machine's", () => {
    const here = { folder: "/home/alice/x", machine: null };
    const there = { folder: "/home/alice/x", machine: "build-box" };
    expect(inPlace(null, there, HOME)).toBe(true);
    expect(inPlace({ machine: null, folder: "/home/alice/x" }, here, HOME)).toBe(true);
    expect(inPlace({ machine: null, folder: "/home/alice/x" }, there, HOME)).toBe(false);
    expect(inPlace({ machine: "build-box", folder: "/home/alice/x/y" }, there, HOME)).toBe(true); // up to its home
    expect(inPlace({ machine: "build-box", folder: null }, here, HOME)).toBe(false);
    expect(inPlace({ machine: null, folder: null }, here, HOME)).toBe(true);
    expect(inPlace({ machine: "lab", folder: "/srv/a/b" }, { folder: "/srv/a", machine: "lab" }, HOME)).toBe(false); // no home to read
  });

  it("lists the machines that posted, by name", () => {
    expect(machinesOf([{ machine: "b" }, { machine: null }, { machine: "a" }, { machine: "b" }, {}, { machine: "Bad Name" }])).toEqual([
      { name: "a", count: 1 },
      { name: "b", count: 2 },
    ]);
  });

  it("round-trips a place, refuses a bad one, and reads a folder stored before machines", () => {
    for (const p of [null, { machine: null, folder: null }, { machine: "box", folder: "/C:/Users/a b" }, { machine: null, folder: "/x" }])
      expect(parsePlace(placeValue(p))).toEqual(p);
    for (const v of ["x", "[1,2]", '["Bad", null]', '[null, "rel"]', '[null, "/a\\nb"]', "[null]"]) expect(parsePlace(v)).toBeNull();
    localStorage.setItem(FOLDER_KEY, "/home/alice/Projects/webapp");
    expect(storedPlace()).toEqual({ machine: null, folder: "/home/alice/Projects/webapp" });
    storePlace(null);
    expect(storedPlace()).toBeNull();
    storePlace({ machine: "box", folder: null });
    expect(localStorage.getItem(PLACE_KEY)).toBe('["box",null]');
    expect(storedPlace()).toEqual({ machine: "box", folder: null });
  });

  it("narrows a list in the browser, counts included", () => {
    const l = {
      decisions: [{ status: "open", folder: "/a", machine: null }, { status: "open", folder: "/a", machine: "box" }, { status: "answered", folder: null }],
      open: 2,
      flags: [{ status: "open", folder: "/a", machine: "box" }],
      flags_open: 1,
    };
    const n = narrow(l, { machine: null, folder: null }, HOME);
    expect(n.decisions).toHaveLength(2);
    expect([n.open, n.flags.length, n.flags_open]).toEqual([1, 0, 0]);
    expect(narrow(l, null, HOME)).toBe(l);
  });
});
