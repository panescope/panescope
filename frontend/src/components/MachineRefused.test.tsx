// A machine the hub refuses (offline, update needed) or cannot have (a name no machine can have):
// what the page asks of the hub meanwhile, and what it lets the user do.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { App } from "../App";
import { addr, hubAddr, resetPageMachine } from "../api/address";
import { api, ApiError, getJson, holdMachine, postJson } from "../api/client";
import type { MachineRefusal } from "../api/machines";
import { setTransport, transport, type Transport } from "../api/transport";
import { HELD_MAX_MS, nextCheckMs } from "../hooks/useHealth";
import { SessionsActions } from "./Header";
import { MachineBanner, retryText } from "./Machines";
import { defaultLayout } from "../state/layout";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const OFFLINE: MachineRefusal = { state: "offline", lastSeen: null, version: null, hubVersion: null };

function at(path: string) {
  window.history.replaceState(null, "", path);
  resetPageMachine();
}

let prev: Transport;
let asked: string[];
beforeEach(() => {
  asked = [];
  prev = transport();
  setTransport({
    mock: false,
    fetch: (path: string) => {
      asked.push(path);
      return Promise.resolve(new Response(JSON.stringify({ ok: true }), { headers: { "content-type": "application/json" } }));
    },
    socket: (path: string) => {
      asked.push(path);
      throw new Error("no sockets here");
    },
  } as Transport);
});
afterEach(() => {
  setTransport(prev);
  holdMachine(null);
  at("/");
});

describe("an address with a name no machine can have", () => {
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

  it.each([
    ["/m/Prdt/sessions", "The hub has no machine called Prdt.", "/sessions"],
    ["/m/Bad/files?path=a", "The hub has no machine called Bad.", "/files"],
    ["/m//system", "This address names no machine.", "/system"],
  ])("%s says so, shows nothing of the hub's own pages and asks the hub nothing", async (path, text, back) => {
    at(path);
    await act(async () => {
      root.render(<App />);
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(host.querySelector("[data-machine-banner=unknown]")!.textContent).toContain(text);
    expect(host.querySelector("a")!.getAttribute("href")).toBe(back);
    expect(host.querySelector("nav")).toBeNull(); // no tabs, no views
    expect(asked).toEqual([]);
  });
});

describe("while the hub refuses the machine shown", () => {
  it("the views' GETs to that machine are answered here, not sent; health, the hub's own and actions still go", async () => {
    at("/m/lab/system");
    holdMachine(OFFLINE);
    const e = await getJson(addr("/api/system/swap")).catch((x: unknown) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect((e as ApiError).machine).toEqual(OFFLINE);
    expect((e as ApiError).message).toMatch(/^lab is offline/);
    await api.health();
    await getJson(hubAddr("/api/machines"));
    await postJson(addr("/api/system/memory/drop-caches"), {});
    expect(asked).toEqual(["/m/lab/api/health", "/api/machines", "/m/lab/api/system/memory/drop-caches"]);
    holdMachine(null); // the health check says it is back
    await getJson(addr("/api/system/swap"));
    expect(asked.at(-1)).toBe("/m/lab/api/system/swap");
  });

  it("a refusal that may pass on the next try holds nothing, and the hub's own pages are never held", async () => {
    at("/m/lab/system");
    holdMachine({ ...OFFLINE, state: "busy" });
    await getJson(addr("/api/system/swap"));
    at("/system");
    holdMachine(OFFLINE);
    await getJson(addr("/api/system/swap"));
    expect(asked).toEqual(["/m/lab/api/system/swap", "/api/system/swap"]);
  });

  it("the health check backs off to 15 s, and is back to 10 s once the machine is", () => {
    expect([1, 2, 3, 4, 5, 6].map((n) => nextCheckMs("unreachable", n))).toEqual([3000, 6000, 12000, 15000, 15000, 15000]);
    expect(HELD_MAX_MS).toBe(15000);
    expect(nextCheckMs("unreachable", 0)).toBe(3000); // the backend itself down: as before
    expect(nextCheckMs("ok", 0)).toBe(10000);
  });

  it("the banner says what the page does meanwhile", () => {
    expect(retryText(OFFLINE)).toContain("at least every 15 seconds");
    expect(retryText({ ...OFFLINE, state: "update-needed" })).toContain("at least every 15 seconds");
    expect(retryText({ ...OFFLINE, state: "busy" })).toBe("This page tries again every few seconds and comes back by itself.");
    const host = document.createElement("div");
    const root = createRoot(host);
    at("/m/cold/sessions");
    act(() => root.render(<MachineBanner refusal={OFFLINE} path="/sessions" onRetry={() => {}} />));
    expect(host.textContent).toContain("at least every 15 seconds");
    act(() => root.unmount());
  });

  it("New session cannot be clicked, and says why", () => {
    const host = document.createElement("div");
    const root = createRoot(host);
    const props = { layout: defaultLayout(), hidden: [], updateLayout: () => {}, onNewSession: () => {} };
    act(() => root.render(<SessionsActions {...props} refused="lab is offline." />));
    let btn = host.querySelector<HTMLButtonElement>("button[aria-label='New session']")!;
    expect(btn.disabled).toBe(true);
    expect(btn.title).toBe("lab is offline.");
    act(() => root.render(<SessionsActions {...props} />));
    btn = host.querySelector<HTMLButtonElement>("button[aria-label='New session']")!;
    expect(btn.disabled).toBe(false);
    act(() => root.unmount());
  });
});
