// The shell on a hub and on an instance that is none (the Machines tab and page), and the Sessions page of a
// machine that does not open its sessions to the hub.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { resetPageMachine } from "./api/address";
import { setTransport, transport, type SocketLike, type Transport } from "./api/transport";
import { App } from "./App";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const ok = { ok: true, detail: null };
const INSTANCE = {
  name: "hubbox", hostname: "hubbox", user: "alice", home: "/home/alice", version: "0.2.0", roots: [], checked: 0,
  features: { tmux: { ...ok, version: "3.8", need: "3.8", bin: "tmux", active: true }, netdata: { ok: false }, gpu: ok, docker: ok, vscode: ok, git: ok },
};
const M = (name: string, self: boolean) => ({ name, self, base: self ? "" : `/m/${name}`, online: true, last_seen: null, version: "0.2.0", update_needed: false });
const HUB = { hub: true, machines: [M("hubbox", true), M("lab", false)] };

let host: HTMLDivElement;
let root: Root;
let prev: Transport;
let sockets: { path: string; closed: boolean }[];
let gets: string[];
let answers: Record<string, [number, unknown]>;

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal("matchMedia", (q: string) => ({ matches: true, media: q, addEventListener: () => undefined, removeEventListener: () => undefined }));
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("IntersectionObserver", class { observe() {} unobserve() {} disconnect() {} });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  sockets = [];
  gets = [];
  prev = transport();
  setTransport({
    ...prev,
    fetch: async (path: string) => {
      gets.push(path);
      const [status, body] = answers[path.replace(/^\/m\/lab(?=\/)/, "").split("?")[0]!] ?? [404, { detail: "Not Found" }];
      return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
    },
    socket: (path: string) => {
      const s = { path, closed: false };
      sockets.push(s);
      return { readyState: 0, binaryType: "blob", onopen: null, onmessage: null, onclose: null, onerror: null, send: () => undefined, close: () => void (s.closed = true) } as SocketLike;
    },
  });
  answers = {
    "/api/health": [200, { ok: true, host: "hubbox" }],
    "/api/instance": [200, INSTANCE],
    "/api/machines": [200, HUB],
    "/api/machines/summary": [200, { machines: [{ name: "hubbox", self: true, state: "asking", last_seen: null, version: "0.2.0", hub_version: "0.2.0", age: null, failing_for: null, summary: null }] }],
    "/api/machines/decisions": [200, { machines: [], entries: [] }],
    "/api/decisions": [200, { decisions: [], open: 0 }],
    "/api/sessions": [200, { sessions: [], servers: [] }],
  };
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  setTransport(prev);
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
  resetPageMachine();
  localStorage.clear();
});

async function open(path: string) {
  window.history.replaceState(null, "", path);
  resetPageMachine();
  await act(async () => root.render(<App />));
}
const tabs = () => [...host.querySelectorAll('nav[aria-label="Views"] a')].map((a) => a.getAttribute("href"));

it("an instance that is no hub has no Machines page and asks nothing of one", async () => {
  answers["/api/machines"] = [200, { hub: false, machines: [M("hubbox", true)] }];
  await open("/machines");
  await vi.waitFor(() => expect(sockets.length).toBeGreaterThan(0)); // the Sessions page, as for any unknown address
  expect(tabs()).toEqual(["/sessions", "/system", "/storage", "/projects", "/decisions"]);
  expect(host.querySelector("[data-card]")).toBeNull();
  expect(gets.filter((g) => g.startsWith("/api/machines/"))).toEqual([]);
});

it("a hub has the Machines tab first, and its own pages count everyone's decisions", async () => {
  await open("/machines");
  await vi.waitFor(() => expect(host.querySelector("[data-card=hubbox]")).not.toBeNull());
  expect(tabs()[0]).toBe("/machines");
  expect(host.querySelector('nav [aria-current="page"]')!.textContent).toBe("Machines");
  await vi.waitFor(() => expect(gets).toContain("/api/machines/decisions"));
});

it("on a machine's page the Machines tab leads to the hub's, and the count is that machine's", async () => {
  await open("/m/lab/machines"); // no such page of a machine: its Sessions
  await vi.waitFor(() => expect(sockets.map((s) => s.path)).toContain("/m/lab/ws/events"));
  expect(tabs().slice(0, 2)).toEqual(["/machines", "/m/lab/sessions"]);
  expect(gets).not.toContain("/api/machines/decisions");
});

it("a machine that refuses its sessions: said once, and not asked over and over", async () => {
  answers["/api/sessions"] = [403, { detail: "switched off on this machine (sessions)" }];
  await open("/m/lab/sessions");
  await vi.waitFor(() => expect(host.querySelector("[data-sessions-refused]")).not.toBeNull(), { timeout: 3000 });
  expect(host.textContent).toContain("lab does not open its sessions and terminals to the hub.");
  expect(host.textContent).not.toContain("Loading sessions");
  expect(host.querySelector<HTMLButtonElement>('button[aria-label="New session"]')!.disabled).toBe(true);
  expect(sockets.every((s) => s.closed)).toBe(true);
  const [n, asked] = [sockets.length, gets.filter((g) => g === "/m/lab/api/sessions").length];
  await act(async () => new Promise((r) => setTimeout(r, 1500)));
  expect(sockets.length).toBe(n);
  expect(gets.filter((g) => g === "/m/lab/api/sessions").length).toBe(asked);
});
