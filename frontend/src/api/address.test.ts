// The address helper (api/address.ts): the instance's own addresses unchanged, a machine's under
// /m/<name>/, and no address in the sources that bypasses the helper.
import { addr, badMachineOf, hubAddr, machineBase, machineOf, page, pageMachine, pagePath, resetPageMachine, scopedKey } from "./address";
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

  it.each([
    ["/m/Bad/files", "Bad"],
    ["/m/Prdt/sessions", "Prdt"],
    ["/m/../files", ".."],
    ["/m//files", ""],
    ["/m/", ""],
    ["/m", ""],
    ["/m/" + "x".repeat(41), "x".repeat(41)],
    ["/m/lab/files", null],
    ["/m/lab", null],
    ["/files", null],
    ["/mm/lab/files", null],
    ["/", null],
  ])("a name no machine can have: %s", (path, bad) => {
    expect(badMachineOf(path)).toBe(bad);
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
    expect(addr("/api/decisions/x", "other")).toBe("/m/other/api/decisions/x"); // a machine named
    expect(addr("/api/decisions/x", null)).toBe("/api/decisions/x"); // the hub itself
    for (const bad of ["", "..", "a/b", "Lab", "//evil.example", "lab?x"]) expect(() => addr("/api/x", bad)).toThrow();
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

/** A string or template literal: its text (each `${…}` as \0), where it starts and ends, and the
 * code just before it (comments and literal texts blanked). */
type Lit = { text: string; at: number; end: number; before: string };

/** A "/" after these starts a regex literal, not a division. */
const REGEX_AFTER = /(?:^|[(,=:[!&|?;{+\-*%~^])$|(?:^|[^\w$])(?:return|typeof|case|in|of|void|delete|throw|yield|await)$/;

/** The literals of a source, and the source with comments, literal texts and regexes blanked. */
export function lex(src: string): { lits: Lit[]; code: string } {
  const lits: Lit[] = [];
  const code = src.split("");
  const n = src.length;
  const blank = (a: number, b: number) => {
    for (let k = a; k < Math.min(b, n); k++) if (code[k] !== "\n") code[k] = " ";
  };
  const prev = (i: number) => code.slice(Math.max(0, i - 60), i).join("").trimEnd();
  function str(i: number, q: string): number {
    let j = i + 1;
    let t = "";
    while (j < n && src[j] !== q && src[j] !== "\n") {
      if (src[j] === "\\") (t += src[j + 1] ?? ""), (j += 2);
      else t += src[j++];
    }
    lits.push({ text: t, at: i, end: j + 1, before: prev(i) });
    blank(i + 1, j);
    return j + 1;
  }
  function tpl(i: number): number {
    const before = prev(i);
    let j = i + 1;
    let t = "";
    while (j < n && src[j] !== "`") {
      if (src[j] === "\\") (t += src[j + 1] ?? ""), blank(j, j + 2), (j += 2);
      else if (src[j] === "$" && src[j + 1] === "{") (t += "\0"), blank(j, j + 2), (j = run(j + 2, true));
      else (t += src[j]), blank(j, j + 1), j++;
    }
    lits.push({ text: t, at: i, end: j + 1, before });
    return j + 1;
  }
  function run(i: number, inner: boolean): number {
    let depth = 0;
    while (i < n) {
      const c = src[i]!;
      if (c === "/" && src[i + 1] === "/") {
        const e = src.indexOf("\n", i);
        blank(i, e < 0 ? n : e);
        i = e < 0 ? n : e;
      } else if (c === "/" && src[i + 1] === "*") {
        const e = src.indexOf("*/", i + 2);
        blank(i, e < 0 ? n : e + 2);
        i = e < 0 ? n : e + 2;
      } else if (c === '"' || c === "'") i = str(i, c);
      else if (c === "`") i = tpl(i);
      else if (c === "/" && REGEX_AFTER.test(prev(i))) {
        let j = i + 1;
        let cls = false;
        while (j < n && src[j] !== "\n" && (cls || src[j] !== "/")) {
          if (src[j] === "\\") j++;
          else if (src[j] === "[") cls = true;
          else if (src[j] === "]") cls = false;
          j++;
        }
        if (src[j] === "/") blank(i + 1, j), (i = j + 1);
        else i++;
      } else {
        if (inner && c === "{") depth++;
        else if (inner && c === "}" && depth-- === 0) return i + 1;
        i++;
      }
    }
    return i;
  }
  run(0, false);
  lits.sort((a, b) => a.at - b.at);
  return { lits, code: code.join("") };
}

/** Paths of the hub that hubAddr() may be given (before any "?"); nothing else goes through it. */
export const HUB_ONLY = ["/api/machines", "/api/machines/summary", "/api/machines/decisions", "/api/machines/mute", "/api/machines/unmute", "/api/whoami", "/auth/login", "/auth/logout", "/oauth2/start"];
/** The view table (VIEW_PATH) and viewOf's own comparisons: page paths without a machine, by design. */
const PAGE_TABLE = ["/router.ts"];
/** Literals that look like addresses and are not: file → exact texts, with the reason. */
const NOT_ADDRESSES: Record<string, string[]> = {
  "/lib/sizeBudget.ts": ["/projects", "/files"], // the size report's labels
  "/views/SessionsView.tsx": ["The backend has no sessions API yet (GET /api/sessions → 404)."], // words on screen
};

const API = /(?:^|[/\0])(?:api|ws)(?:[/?\0]|$)/; // "/api/x", "api/x", "${…}/ws/x", "/api"
const PAGE = /^\0?\/(?:sessions|system|storage|projects|files|decisions|machines)(?:[/?#\0]|$)/;
const MACHINE = /^\0?\/m(?:[/\0]|$)/;
const HUB_PATH = /^\0?\/(?:auth|oauth2)(?:[/?\0]|$)/;
const IMPORT = /(?:^|[^\w$.])(?:from|import)\s*\(?$/;
const inCall = (fn: string, before: string) => new RegExp(`(?:^|[^\\w$.])${fn}\\(\\s*$`).test(before);
const hubOnly = (t: string) => !t.includes("\0") && HUB_ONLY.includes(t.split("?")[0]!);

/**
 * Every address in the sources not built by the helper: an API or socket path outside addr(), a
 * page link outside page(), a machine prefix written by hand, a hub path outside hubAddr(), and
 * hubAddr() given anything but a literal of HUB_ONLY (or passed around as a value).
 */
export function bypasses(files: Record<string, string>): string[] {
  const out: string[] = [];
  for (const [file, src] of Object.entries(files)) {
    if (file.endsWith("/address.ts")) continue; // the helper itself
    const { lits, code } = lex(src);
    const where = (at: number) => `${file}:${src.slice(0, at).split("\n").length}: ${src.split("\n")[src.slice(0, at).split("\n").length - 1]!.trim()}`;
    const known = Object.entries(NOT_ADDRESSES).find(([f]) => file.endsWith(f))?.[1] ?? [];
    for (const l of lits) {
      if (IMPORT.test(l.before) || known.includes(l.text)) continue;
      const t = l.text;
      const ok =
        (!API.test(t) || (inCall("addr", l.before) && /^\/(?:api|ws)\//.test(t)) || (inCall("hubAddr", l.before) && hubOnly(t))) &&
        !MACHINE.test(t) &&
        (!PAGE.test(t) || inCall("page", l.before) || PAGE_TABLE.some((f) => file.endsWith(f))) &&
        (!HUB_PATH.test(t) || (inCall("hubAddr", l.before) && hubOnly(t)));
      if (!ok) out.push(where(l.at));
    }
    // hubAddr: called with one literal of HUB_ONLY and nothing else, never passed around.
    for (const m of code.matchAll(/(?:^|[^\w$.])hubAddr\b/g)) {
      const at = m.index! + m[0].indexOf("hubAddr");
      const lineStart = code.lastIndexOf("\n", at) + 1;
      if (/^\s*import\b/.test(code.slice(lineStart, at))) continue;
      const rest = code.slice(at + "hubAddr".length);
      const open = /^\s*\(\s*/.exec(rest);
      const arg = open ? lits.find((l) => l.at === at + "hubAddr".length + open[0].length) : undefined;
      if (!arg || !hubOnly(arg.text) || !/^\s*\)/.test(code.slice(arg.end))) out.push(where(at));
    }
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

  it("every API, socket and page address is built by addr(), page() or hubAddr()", () => {
    expect(bypasses(SOURCES)).toEqual([]);
  });

  // Still not caught: a path spelled in pieces with no "api/", "ws/" or page name in any one piece
  // ("a" + "pi/x", "/fi" + "les"), one built from character codes or read from data, a page path
  // held in a variable and joined to machineBase(), and addr() or page() given a variable that
  // holds the wrong kind of path.
  it("the check catches a bypass in each form", () => {
    const bad = {
      "a.ts": 'fetch("/api/files/list")',
      "b.ts": "new WebSocket(`/ws/term/${id}`)",
      "c.tsx": "<img src={'/api/files/raw?path=' + p} />",
      "d.ts": 'const u = "/m/lab/api/x"',
      "e.ts": 'get(addr("/api/ok")) + "/api/not"',
      "f.ts": 'const root = "/api"',
      "g.tsx": "const sessions = \"/sessions\" + stickyQuery(search);",
      "h.ts": "transport().socket(hubAddr(`/ws/term/${id}`))",
      "i.ts": 'img.src = `${""}/api/files/raw`',
      "j.ts": 'a.href = "/" + "api/files/download"',
      "k.ts": "const go = hubAddr;",
      "l.ts": 'getJson(hubAddr("/api/files/list"))',
      "m.ts": 'fetch("/auth/logout", { method: "POST" })',
      "n.ts": "const p = `${machineBase()}/files?path=${x}`",
      "o.ts": 'const s = transport().socket("ws/events")',
      "p.ts": 'getJson(hubAddr("/api/whoami" + q))',
      "q.ts": 'getJson(addr("/files"))',
      "r.ts": "const t = `x${\"/m/\"}${name}`",
    };
    const caught = new Set(bypasses(bad).map((l) => l.split(":")[0]));
    expect([...caught].sort()).toEqual(Object.keys(bad).sort());
    const ok = [
      'getJson(addr("/api/x")); getJson(hubAddr("/api/machines")); import x from "../api/client";',
      'export const SIGN_IN_URL = hubAddr("/oauth2/start?rd=/");',
      "import { addr, hubAddr } from \"./address\";",
      'a.href = page("/files") + q; navigate(page(`/decisions?${s}`));',
      '// fetch("/api/in/a/comment")',
      '/* new WebSocket("/ws/x") */ const re = /["\'`]\\/api\\//;',
      "const s = `${addr(`/ws/term/${n}`)}`;",
      'const word = "apis/wsdl"; const v = x / 2 / y; <p>Don\'t</p>;',
    ].join("\n");
    expect(bypasses({ "ok.tsx": ok })).toEqual([]);
  });
});
