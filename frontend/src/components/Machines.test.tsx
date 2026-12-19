// The machine picker, the hub's answers about a machine, and the notices (components/Machines.tsx,
// api/machines.ts).
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { resetPageMachine } from "../api/address";
import { ApiError, readJson } from "../api/client";
import { canOpen, machineCloseText, machineHref, refusalOf, refusalText, showPicker, statusText, type Machine, type Machines } from "../api/machines";
import { closeMessage } from "./FullTerminal";
import { MachineBanner, MachinePicker, NotPassed } from "./Machines";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const NOW = 1_800_000_000;
const row = (name: string, over: Partial<Machine> = {}): Machine => ({
  name, self: false, base: `/m/${name}`, online: true, last_seen: NOW - 60, version: "0.2.0", update_needed: false, ...over,
});
const HUB: Machines = {
  hub: true,
  machines: [
    row("hubbox", { self: true, base: "", last_seen: null }),
    row("lab"),
    row("cold", { online: false, last_seen: NOW - 7200, version: "0.2.0" }),
    row("old", { version: "0.1.0", update_needed: true }),
  ],
};

function at(path: string) {
  window.history.replaceState(null, "", path);
  resetPageMachine();
}
afterEach(() => at("/"));

describe("which instances show a picker", () => {
  it.each([
    ["no answer", null, false],
    ["not a hub", { hub: false, machines: [row("me", { self: true })] }, false],
    ["a hub with no machine yet", { hub: true, machines: [row("me", { self: true })] }, false],
    ["a hub with machines", HUB, true],
    ["a malformed answer", { hub: true, machines: "x" } as unknown as Machines, false],
  ])("%s", (_l, ms, shown) => {
    expect(showPicker(ms as Machines | null)).toBe(shown);
  });
});

describe("rows", () => {
  it("opens the instance itself and online machines of the same version only", () => {
    expect(HUB.machines.map(canOpen)).toEqual([true, true, false, false]);
  });
  it("says offline with when it was last seen, and update needed with the version", () => {
    expect(HUB.machines.map((m) => statusText(m, NOW))).toEqual(["this hub", "online", "offline, last seen 2h ago", "update needed (runs 0.1.0)"]);
    expect(statusText(row("x", { online: false, last_seen: null }), NOW)).toBe("offline, never seen");
  });
  it("leads to the same page on the machine picked, built from its name", () => {
    expect(machineHref(HUB.machines[1]!, "/files")).toBe("/m/lab/files");
    expect(machineHref(HUB.machines[0]!, "/system")).toBe("/system");
    expect(machineHref(row("lab", { base: "https://evil.example" }), "/files")).toBe("/m/lab/files");
  });
});

describe("MachinePicker", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  function open(ms: Machines | null, path = "/files") {
    act(() => root.render(<MachinePicker machines={ms} path={path} />));
    const btn = host.querySelector<HTMLButtonElement>("button[aria-haspopup]");
    if (btn) act(() => btn.click());
    return Array.from(host.querySelectorAll<HTMLElement>("[role=menuitemradio]"));
  }

  it("renders nothing on an instance that is not a hub", () => {
    expect(open({ hub: false, machines: [row("me", { self: true })] })).toEqual([]);
    expect(host.innerHTML).toBe("");
    expect(open(null)).toEqual([]);
    expect(host.innerHTML).toBe("");
  });

  it("lists the hub first, then its machines; offline and update needed cannot be opened", () => {
    at("/files");
    const items = open(HUB);
    expect(items.map((i) => i.getAttribute("data-machine"))).toEqual(["", "lab", "cold", "old"]);
    expect(host.querySelector("button[aria-haspopup]")!.textContent).toBe("hubbox");
    expect(items[0]!.getAttribute("aria-checked")).toBe("true");
    expect(items[0]!.getAttribute("href")).toBe("/files");
    expect(items[1]!.getAttribute("href")).toBe("/m/lab/files");
    expect(items[2]!.tagName).toBe("DIV");
    expect(items[2]!.getAttribute("aria-disabled")).toBe("true");
    expect(items[2]!.getAttribute("data-machine-state")).toBe("offline");
    expect(items[2]!.textContent).toMatch(/offline, last seen/);
    expect(items[3]!.getAttribute("data-machine-state")).toBe("update-needed");
    expect(items[3]!.querySelector("a")).toBeNull();
    expect(items[3]!.textContent).toContain("update needed (runs 0.1.0)");
  });

  it("on a machine's page, names that machine and links back to the hub", () => {
    at("/m/lab/system");
    const items = open(HUB, "/system");
    expect(host.querySelector("button[aria-haspopup]")!.textContent).toBe("lab");
    expect(items[1]!.getAttribute("aria-checked")).toBe("true");
    expect(items[0]!.getAttribute("aria-checked")).toBe("false");
    expect(items[0]!.getAttribute("href")).toBe("/system");
  });

  it("the banner names the state and leads back to the hub", () => {
    at("/m/cold/files");
    act(() => root.render(<MachineBanner refusal={{ state: "offline", lastSeen: null, version: null, hubVersion: null }} path="/files" onRetry={() => {}} />));
    expect(host.textContent).toContain("cold is offline (never seen). It reconnects to the hub by itself.");
    expect(host.querySelector("a")!.getAttribute("href")).toBe("/files");
  });

  it("the notice for a feature that is not passed through", () => {
    act(() => root.render(<NotPassed what="VS Code" />));
    expect(host.textContent).toBe("VS Code: open this machine's own panel");
  });
});

describe("the hub's answers about the machine shown", () => {
  it("reads the header and the body into plain words", async () => {
    at("/m/lab/files");
    const res = (status: number, state: string, body: object) =>
      new Response(JSON.stringify({ detail: "x", state, ...body }), { status, headers: { "content-type": "application/json", "x-panescope-machine": state } });
    const seen = Math.floor(Date.now() / 1000) - 300;
    let e = await readJson(res(503, "offline", { last_seen: seen })).catch((x: unknown) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect((e as ApiError).kind).toBe("unreachable");
    expect((e as ApiError).machine).toEqual({ state: "offline", lastSeen: seen, version: null, hubVersion: null });
    expect((e as ApiError).message).toMatch(/^lab is offline \(last seen \d+m ago\)/);
    e = await readJson(res(409, "update-needed", { version: "0.1.0", hub_version: "0.2.0" })).catch((x: unknown) => x);
    expect((e as ApiError).kind).toBe("http");
    expect((e as ApiError).message).toBe("lab needs an update: it runs 0.1.0, the hub 0.2.0. Both must run the same minor version.");
    e = await readJson(res(403, "not-passed", {})).catch((x: unknown) => x);
    expect((e as ApiError).message).toBe("Not passed through the hub: open this machine's own panel.");
    // A member's own answer (no header) is read as before.
    e = await readJson(new Response(JSON.stringify({ detail: "nope" }), { status: 409, headers: { "content-type": "application/json" } })).catch((x: unknown) => x);
    expect((e as ApiError).machine).toBeNull();
    expect((e as ApiError).message).toBe("nope");
  });

  it("keeps only what it can show", () => {
    expect(refusalOf(null, {})).toBeNull();
    expect(refusalOf("offline", { last_seen: "soon", version: 3 })).toEqual({ state: "offline", lastSeen: null, version: null, hubVersion: null });
    expect(refusalText({ state: "x".repeat(100), lastSeen: null, version: null, hubVersion: null }, NOW)).toContain("x".repeat(10));
  });

  it("a machine's terminal that the hub closed, or whose link dropped", () => {
    at("/m/lab/sessions");
    expect(machineCloseText(1001, "")).toBe("lab went offline: its link to the hub dropped.");
    expect(closeMessage(4503, "offline")).toBe("lab is offline. It reconnects to the hub by itself.");
    expect(closeMessage(4409, "update-needed")).toMatch(/^lab needs an update/);
    expect(closeMessage(4503, "")).toMatch(/^tmux is missing/); // the member's own close
    at("/sessions");
    expect(machineCloseText(1001, "")).toBeNull();
    expect(closeMessage(4503, "offline")).toMatch(/^tmux is missing/);
  });
});
