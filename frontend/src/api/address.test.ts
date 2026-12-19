// The address helper (api/address.ts): the instance's own addresses unchanged, a machine's under
// /m/<name>/, and no address in the sources that bypasses the helper.
import { addr, hubAddr, machineBase, machineOf, page, pageMachine, pagePath, resetPageMachine, scopedKey } from "./address";
import { filesHref } from "../views/files/filesModel";
import { paneHref, projectHref } from "../views/projects/projectsModel";
import { viewOf } from "../router";
import { rawSrc, safeHref, safeSrc } from "../lib/markdown";
import { sharedGet, storageGet, storageSet } from "../lib/storage";
import { INSTANCE_KEY, setInstance } from "../state/instance";
import { LAYOUT_KEY, loadLayout } from "../state/layout";
import { PICK_KEY } from "../state/servers";
import { setTheme } from "../state/theme";

/** Show the page at `path` (the machine is read again from the address). */
export function at(path: string): void {
  window.history.replaceState(null, "", path);
  resetPageMachine();
}

afterEach(() => {
  at("/");
  localStorage.clear();
});

describe("machineOf / pagePath", () => {
  it.each([
    ["/m/lab/files", "lab", "/files"],
    ["/m/lab", "lab", "/"],
    ["/m/lab/", "lab", "/"],
    ["/m/a-1/sessions", "a-1", "/sessions"],
    ["/files", null, "/files"],
    ["/", null, "/"],
    ["/m/Bad/files", null, "/m/Bad/files"], // not a machine name: no prefix taken off
    ["/m/../files", null, "/m/../files"],
    ["/m//files", null, "/m//files"],
    ["/mm/lab/files", null, "/mm/lab/files"],
    ["/m/" + "x".repeat(41) + "/files", null, "/m/" + "x".repeat(41) + "/files"],
  ])("%s", (path, machine, inner) => {
    expect(machineOf(path)).toBe(machine);
    expect(pagePath(path)).toBe(inner);
  });
});

describe("the instance's own pages: every address as before", () => {
  it("adds nothing", () => {
    at("/files?path=a");
    expect(pageMachine()).toBeNull();
    expect(addr("/api/files/list")).toBe("/api/files/list");
    expect(addr("/ws/events")).toBe("/ws/events");
    expect(page("/files")).toBe("/files");
    expect(machineBase()).toBe("");
    expect(filesHref("", "a/b")).toBe("/files?path=a%2Fb");
    expect(projectHref("", "p")).toBe("/projects?p=p");
    expect(paneHref("", "%7")).toBe("/sessions#term-7");
    expect(rawSrc("a b.png")).toBe("/api/files/raw?path=a%20b.png");
    expect(safeHref("/files?path=a")).toBe(true);
    expect(safeHref("/m/lab/files?path=a")).toBe(false);
  });
});

describe("a machine's pages under /m/<name>/", () => {
  it("prefixes the API, the sockets, the pages and the file links", () => {
    at("/m/lab/files?path=a");
    expect(pageMachine()).toBe("lab");
    expect(addr("/api/files/list")).toBe("/m/lab/api/files/list");
    expect(addr("/ws/term/3?cols=80")).toBe("/m/lab/ws/term/3?cols=80");
    expect(hubAddr("/api/machines")).toBe("/api/machines"); // the hub's own, whatever is shown
    expect(page("/files")).toBe("/m/lab/files");
    expect(filesHref("", "a/b")).toBe("/m/lab/files?path=a%2Fb");
    expect(projectHref("", "p")).toBe("/m/lab/projects?p=p");
    expect(paneHref("", "%7", "srv")).toBe("/m/lab/sessions#term-srv/7");
    expect(viewOf("/m/lab/files")).toBe("files");
    expect(viewOf("/m/lab/system")).toBe("system");
    expect(viewOf("/m/lab")).toBe("sessions");
  });

  it("markdown keeps its links and images on the machine shown, and only there", () => {
    at("/m/lab/files");
    expect(rawSrc("a.png")).toBe("/m/lab/api/files/raw?path=a.png");
    expect(safeSrc("/m/lab/api/files/raw?path=a.png")).toBe(true);
    expect(safeSrc("/api/files/raw?path=a.png")).toBe(false);
    expect(safeSrc("/m/other/api/files/raw?path=a.png")).toBe(false);
    expect(safeHref("/m/lab/files?path=a")).toBe(true);
    expect(safeHref("/m/other/files?path=a")).toBe(false);
    expect(safeHref("/files?path=a")).toBe(false);
  });

  it("the machine is the one of the page as it loaded, until it is read again", () => {
    at("/m/lab/files");
    expect(addr("/api/health")).toBe("/m/lab/api/health");
    window.history.replaceState(null, "", "/m/other/files");
    expect(addr("/api/health")).toBe("/m/lab/api/health");
  });
});

describe("browser storage per machine", () => {
  it("the instance itself keeps today's keys", () => {
    at("/sessions");
    for (const k of [INSTANCE_KEY, PICK_KEY, LAYOUT_KEY, "panescope.files.hidden"]) expect(scopedKey(k)).toBe(k);
    storageSet(PICK_KEY, "x");
    expect(localStorage.getItem("panescope.server.v1")).toBe("x");
    setInstance({ name: "hub", features: {} } as never);
    expect(localStorage.getItem("panescope.instance.v1")).toContain('"hub"');
  });

  it("a machine gets keys of its own and never reads the instance's", () => {
    localStorage.setItem("panescope.layout.v1", JSON.stringify({ v: 1, mode: "list", order: ["%1"] }));
    localStorage.setItem("panescope.server.v1", "own");
    at("/m/lab/sessions");
    expect(scopedKey(LAYOUT_KEY)).toBe("panescope.layout.v1@m/lab");
    expect(storageGet(PICK_KEY)).toBeNull();
    expect(loadLayout().mode).toBe("grid");
    storageSet(PICK_KEY, "lab-pick");
    setInstance({ name: "lab", features: {} } as never);
    expect(localStorage.getItem("panescope.server.v1@m/lab")).toBe("lab-pick");
    expect(localStorage.getItem("panescope.instance.v1@m/lab")).toContain('"lab"');
    expect(localStorage.getItem("panescope.server.v1")).toBe("own"); // the hub's untouched
    at("/m/other/sessions");
    expect(storageGet(PICK_KEY)).toBeNull();
  });

  it("the theme is one per browser, on every machine", () => {
    at("/m/lab/sessions");
    setTheme("dark");
    expect(JSON.parse(sharedGet("panescope.layout.v1")!).theme).toBe("dark");
    expect(localStorage.getItem("panescope.layout.v1@m/lab")).toBeNull();
  });
});

// --- every address goes through the helper ---------------------------------------------------

const SOURCES = import.meta.glob(["../**/*.ts", "../**/*.tsx", "!../**/*.test.ts", "!../**/*.test.tsx", "!../mock/**", "!../test/**"], {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

/** Each quoted "/api/…" or "/ws/…" (and "/m/…/api/…") not written as addr("…") or hubAddr("…"). */
export function bypasses(files: Record<string, string>): string[] {
  const out: string[] = [];
  const lit = /(["'`])(?:\/m\/[^"'`]*)?\/(?:api|ws)(?:\/|\1)/g;
  for (const [file, text] of Object.entries(files)) {
    if (file.endsWith("/address.ts")) continue; // the helper itself
    text.split("\n").forEach((line, i) => {
      for (const m of line.matchAll(lit)) {
        const before = line.slice(0, m.index);
        if (!/\b(?:addr|hubAddr)\($/.test(before)) out.push(`${file}:${i + 1}: ${line.trim()}`);
      }
    });
  }
  return out;
}

describe("no address bypasses the helper", () => {
  it("reads the sources", () => {
    const names = Object.keys(SOURCES);
    expect(names.some((p) => p.endsWith("/client.ts"))).toBe(true);
    expect(names.some((p) => p.endsWith("/components/FullTerminal.tsx"))).toBe(true);
    expect(names.some((p) => p.includes("/mock/") || p.includes(".test."))).toBe(false);
  });

  it("every literal /api/ and /ws/ address is built by addr() or hubAddr()", () => {
    expect(bypasses(SOURCES)).toEqual([]);
  });

  it("the check catches a bypass in each form", () => {
    const bad = {
      "a.ts": 'fetch("/api/files/list")',
      "b.ts": "new WebSocket(`/ws/term/${id}`)",
      "c.tsx": "<img src={'/api/files/raw?path=' + p} />",
      "d.ts": 'const u = "/m/lab/api/x"',
      "e.ts": 'get(addr("/api/ok")) + "/api/not"',
      "f.ts": 'const root = "/api"',
    };
    expect(bypasses(bad).map((l) => l.split(":")[0])).toEqual(["a.ts", "b.ts", "c.tsx", "d.ts", "e.ts", "f.ts"]);
    expect(bypasses({ "ok.ts": 'getJson(addr("/api/x")); getJson(hubAddr("/api/machines")); import x from "../api/client";' })).toEqual([]);
  });
});
