import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Instance } from "../../api/instance";
import { setTransport, transport, type Transport } from "../../api/transport";
import { createDecisionsMock } from "../../mock/decisions";
import { navigate } from "../../router";
import { Shell, type ShellCtx } from "../../shell";
import { setInstance } from "../../state/instance";
import DecisionsView from "./DecisionsView";
import { PLACE_KEY, placeValue } from "./folderTree";

// The Decisions page with posts from other machines (the mock's build-box and lab-laptop): each card names
// its machine, the menu groups folders by machine, and a machine's answer is never shown as the user's.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { state: "ok", recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const ok = { ok: true, detail: null };
const inst: Instance = {
  name: "workstation", hostname: "demo", user: "alice", home: "/home/alice", version: "test",
  roots: [{ name: "Projects", path: "/home/alice/Projects" }],
  features: { tmux: { ...ok, version: "3.8", need: "3.8", bin: "tmux", active: true }, netdata: ok, gpu: ok, docker: ok, vscode: ok, git: ok },
  checked: 0,
};

describe("decisions page: machines", () => {
  let host: HTMLDivElement;
  let root: Root;
  let prev: Transport;
  let calls: string[];

  beforeEach(() => {
    localStorage.clear();
    setInstance(inst);
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    const mock = createDecisionsMock();
    prev = transport();
    setTransport({
      ...prev,
      fetch: async (p: string, init?: RequestInit) => {
        calls.push(p);
        const url = new URL(p, "http://x");
        return mock.handle(init?.method ?? "GET", url, init?.body ? JSON.parse(String(init.body)) : {}) ?? new Response("{}", { status: 404 });
      },
    } as Transport);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
    navigate("/");
    localStorage.clear();
  });

  const show = async (path = "/decisions") => {
    navigate(path);
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <DecisionsView />
        </Shell.Provider>,
      );
    });
    await vi.waitFor(() => expect(host.textContent).not.toContain("Loading…"));
  };

  it("names the machine beside the folder, and marks a machine's answer", async () => {
    await show();
    const machines = [...host.querySelectorAll("[data-machine]")].map((e) => e.textContent);
    expect(machines).toEqual(expect.arrayContaining(["build-box", "lab-laptop"]));
    // a Windows folder of another machine is shown as stored, never with this server's ~
    expect([...host.querySelectorAll("[data-folder]")].map((e) => e.textContent)).toContain("/C:/Users/carol/Projects/notes");
    const marks = host.querySelectorAll("[data-machine-answer]");
    expect(marks).toHaveLength(1);
    const row = marks[0]!.closest("a")!;
    expect(row.textContent).toContain("by the machine lab-laptop, not you");
    expect(row.textContent).not.toContain("cert:lab-laptop");
  });

  it("groups the menu by machine, this server first", async () => {
    await show();
    const menu = host.querySelector<HTMLSelectElement>("[data-folder-menu]")!;
    const groups = [...menu.querySelectorAll("optgroup")].map((g) => g.label);
    expect(groups).toEqual(["workstation (this server)", "build-box", "lab-laptop"]);
    expect(menu.options[0]!.textContent).toBe("All machines and folders");
  });

  it("asks the server for a machine's folder and keeps machines apart", async () => {
    localStorage.setItem(PLACE_KEY, placeValue({ machine: "build-box", folder: "/home/bob/Projects/render" }));
    await show();
    expect(calls).toContain("/api/decisions?machine=build-box&folder=%2Fhome%2Fbob%2FProjects%2Frender");
    const rows = [...host.querySelectorAll("a[href*='id=']")];
    expect(rows).toHaveLength(1);
    expect(rows[0]!.textContent).toContain("half size on build-box");
    expect(host.textContent).toContain("1 waiting in this folder");
  });

  it("narrows to this server with all its folders in the browser", async () => {
    localStorage.setItem(PLACE_KEY, placeValue({ machine: null, folder: null }));
    await show();
    expect(calls.filter((c) => c.startsWith("/api/decisions"))).toEqual(["/api/decisions"]);
    expect(host.querySelectorAll("[data-machine]")).toHaveLength(0);
    expect(host.textContent).toContain("waiting on this server");
  });

  it("shows a machine's answer on its own page as the machine's, not yours", async () => {
    await show();
    const href = host.querySelector("[data-machine-answer]")!.closest("a")!.getAttribute("href")!;
    act(() => root.unmount());
    root = createRoot(host);
    await show(href);
    await vi.waitFor(() => expect(host.querySelector("[data-machine-answered]")).not.toBeNull());
    const box = host.querySelector("[data-machine-answered]")!.textContent!;
    expect(box).toContain("Answered by the machine lab-laptop, not by you");
    expect(host.textContent).not.toContain("Your answer");
    expect(host.textContent).toContain("lab-laptop's answer");
  });
});
