import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { ServerInfo } from "../api/types";
import type { Pick } from "../state/servers";
import { ServerPicker } from "./ServerPicker";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SERVERS: ServerInfo[] = [
  { name: "zeta", default: false, version: "3.8", watchable: true, reason: null },
  { name: "legacy", default: false, version: "3.2a", watchable: false, reason: "tmux 3.2a — not watched, it could crash" },
  { name: "main", default: true, version: "3.8", watchable: true, reason: null },
  { name: "lab", default: false, version: "3.8", watchable: true, reason: null },
];

describe("ServerPicker", () => {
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

  function open(pick: Pick | null, onPick: (p: Pick | null) => void = () => {}) {
    act(() => root.render(<ServerPicker servers={SERVERS} pick={pick} onPick={onPick} />));
    act(() => host.querySelector<HTMLButtonElement>("button[aria-haspopup]")!.click());
    return Array.from(host.querySelectorAll<HTMLElement>("[role=menuitemradio]"));
  }

  it("shows the default by its real name with a badge, the others by name, then All; greyed with the reason", () => {
    const items = open(null);
    expect(items.map((i) => i.textContent)).toEqual(["maindefault", "lab", "legacytmux 3.2a — not watched, it could crash", "zeta", "All servers"]);
    expect(host.querySelector("button[aria-haspopup]")!.textContent).toBe("main");
    expect(items[0]!.getAttribute("aria-checked")).toBe("true");
    expect(items[2]!.getAttribute("aria-disabled")).toBe("true");
    expect(items[2]!.tagName).toBe("DIV"); // not a button: it cannot be picked
  });

  it("picks a server, the default (as null) and All", () => {
    const got: (Pick | null)[] = [];
    let items = open({ kind: "one", name: "lab" }, (p) => got.push(p));
    expect(host.querySelector("button[aria-haspopup]")!.textContent).toBe("lab");
    expect(items[1]!.getAttribute("aria-checked")).toBe("true");
    act(() => items[3]!.click());
    items = open({ kind: "one", name: "lab" }, (p) => got.push(p));
    act(() => items[0]!.click());
    items = open({ kind: "one", name: "lab" }, (p) => got.push(p));
    act(() => items[2]!.click()); // greyed: nothing happens
    act(() => items[4]!.click());
    expect(got).toEqual([{ kind: "one", name: "zeta" }, null, { kind: "all" }]);
  });
});
