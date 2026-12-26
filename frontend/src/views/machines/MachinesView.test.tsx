// The Machines page on screen: a card per machine, hostile strings as text, and the mute control only where
// the hub offers it.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { RowState, Summary, SummaryRow } from "../../api/overview";
import { setTransport, transport, type Transport } from "../../api/transport";
import { Shell, type ShellCtx } from "../../shell";
import MachinesView from "./MachinesView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { state: "ok", recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const EVIL = '<img src=x onerror="alert(1)"><a href="javascript:alert(1)">x</a>';
const NOW = Math.floor(Date.now() / 1000);

const summary = (over: Partial<Summary> = {}): Summary => ({
  ts: NOW, cpu: { percent: 12, cores: 8, load: [1, 1, 1] }, memory: { total: 1000, used: 400, available: 600 }, gpus: [],
  disks: { count: 0, fullest: [], silent: [] }, alarms: { state: "ok", critical: 0, warning: 0, muted: 0 }, refuses: [], sessions: 3, ...over,
});
const row = (name: string, state: RowState, over: Partial<SummaryRow> = {}): SummaryRow => ({
  name, self: false, state, last_seen: NOW - 7200, version: "0.2.0", hub_version: "0.2.0", age: 1, failing_for: null,
  summary: state === "ok" ? summary() : null, ...over,
});

let host: HTMLDivElement;
let root: Root;
let prev: Transport;
let rows: SummaryRow[];
let posts: { path: string; body: unknown }[];
let postStatus: number;

beforeEach(() => {
  window.history.replaceState(null, "", "/machines");
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  posts = [];
  postStatus = 200;
  prev = transport();
  setTransport({
    ...prev,
    fetch: async (path: string, init?: RequestInit) => {
      const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
      if (init?.method === "POST") {
        posts.push({ path, body: JSON.parse(String(init.body)) });
        return json(postStatus, postStatus === 200 ? {} : { detail: "no such machine" });
      }
      return path === "/api/machines/summary" ? json(200, { machines: rows }) : json(404, {});
    },
  } as Transport);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  setTransport(prev);
  window.history.replaceState(null, "", "/");
});

async function show(r: SummaryRow[]) {
  rows = r;
  await act(async () => root.render(<Shell.Provider value={shell}><MachinesView /></Shell.Provider>));
  await vi.waitFor(() => expect(host.querySelector("[data-card]")).not.toBeNull());
}
const card = (name: string) => host.querySelector<HTMLElement>(`[data-card="${name}"]`)!;
const button = (el: HTMLElement, text: string) => [...el.querySelectorAll("button")].find((b) => b.textContent!.includes(text));

it("a card per machine: numbers only from one that answered", async () => {
  await show([
    row("hubbox", "ok", { self: true }),
    row("lab", "ok", { summary: summary({ refuses: ["sessions"], sessions: undefined, alarms: { state: "none", critical: null, warning: null, muted: null } }) }),
    row("cold", "offline", { failing_for: 60, summary: summary() }),
    row("older", "update"),
  ]);
  expect(host.textContent).toContain("4 machines · 3 online · 1 needs a look");
  expect(card("hubbox").textContent).toContain("this hub");
  expect(card("hubbox").querySelector("h3 a")!.getAttribute("href")).toBe("/system");
  const lab = card("lab");
  expect(lab.textContent).toContain("no alarms source");
  expect(lab.textContent).toContain("Refusessessions and terminals");
  expect([...lab.querySelectorAll("a")].map((a) => a.getAttribute("href"))).toEqual(["/m/lab/system", "/m/lab/system", "/m/lab/storage", "/m/lab/projects"]);
  expect(card("cold").textContent).toContain("last seen 2h ago");
  expect(card("cold").textContent).not.toContain("Processor");
  expect(card("cold").querySelector("a")).toBeNull();
  expect(card("older").textContent).toContain("Update for details");
});

it("what a machine sends is text, never markup or a link", async () => {
  await show([
    row("lab", "ok", {
      base: "https://evil.example",
      version: EVIL,
      summary: summary({
        gpus: [{ index: 0, name: EVIL, util: 1, mem_used: 1, mem_total: 2, temp: 3 }, { index: 1, name: "b", util: 1, mem_used: 1, mem_total: 2, temp: 3 }],
        disks: { count: 9, fullest: [{ mount: EVIL, total: 10, used: 5, free: 5, updated: NOW }], silent: [EVIL] },
        refuses: [EVIL],
      }),
    } as Partial<SummaryRow>),
    row("old", "update-needed", { version: EVIL }),
    row("../evil" as string, "ok"),
    row("//evil.example", "ok"),
  ]);
  expect(host.querySelectorAll("[data-card]")).toHaveLength(2); // no address for a name no machine can have
  expect(host.querySelector("img")).toBeNull();
  expect(host.textContent!.split(EVIL).length - 1).toBeGreaterThanOrEqual(5);
  for (const a of host.querySelectorAll("a")) expect(a.getAttribute("href")).toMatch(/^\/m\/lab\/[a-z]+$/);
});

describe("muting pushes", () => {
  it("is not there on a hub that does not offer it", async () => {
    await show([row("hubbox", "ok", { self: true }), row("lab", "ok")]);
    expect(host.querySelector("[data-mute]")).toBeNull();
    expect(host.textContent).not.toMatch(/mute/i);
  });

  it("mutes one machine for a time and unmutes it; the card keeps its trouble", async () => {
    await show([row("lab", "ok", { self: true, mute: null }), row("lab", "offline", { mute: null })]);
    const [own, other] = [...host.querySelectorAll<HTMLElement>("[data-card=lab]")];
    act(() => button(other!, "Mute phone pushes")!.click());
    rows = [rows[0]!, { ...rows[1]!, mute: { until: null } }];
    await act(async () => button(other!, "8 hours")!.click());
    expect(posts).toEqual([{ path: "/api/machines/mute", body: { machine: "lab", duration: "8h" } }]);
    await vi.waitFor(() => expect(other!.textContent).toContain("Phone pushes muted until unmuted"));
    expect(other!.textContent).toContain("last seen 2h ago");
    await act(async () => button(other!, "Unmute")!.click());
    expect(posts[1]).toEqual({ path: "/api/machines/unmute", body: { machine: "lab" } });
    act(() => button(own!, "Mute phone pushes")!.click());
    await act(async () => button(own!, "Until I unmute")!.click());
    expect(posts[2]).toEqual({ path: "/api/machines/mute", body: { machine: "lab", self: true } });
  });

  it("says when it was not changed", async () => {
    await show([row("lab", "ok", { mute: { until: null } })]);
    postStatus = 404;
    await act(async () => button(card("lab"), "Unmute")!.click());
    expect(card("lab").querySelector("[role=alert]")!.textContent).toContain("Not changed: Not found: no such machine");
  });
});
