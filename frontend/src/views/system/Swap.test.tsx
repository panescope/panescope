import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { SwapInfo, SwapProc } from "../../api/system";
import { SwapNumbers, SwapTable, swapPct } from "./Swap";

// The Swap section's numbers and its "swap by process" table (invented processes).
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const GiB = 1024 ** 3;
const MiB = 1024 ** 2;

const proc = (pid: number, swap: number, extra: Partial<SwapProc> = {}): SwapProc => ({
  pid, user: "alice", name: "python", cmdline: `python job_${pid}.py --long-argument-list`, swap, rss: 2 * GiB,
  start_time: 1_700_000_000 + pid, container: null, proc_id: null, ...extra,
});

const info = (over: Partial<SwapInfo> = {}): SwapInfo => ({
  ts: 1_700_000_000, total: 72 * GiB, used: 18 * GiB, free: 54 * GiB, cached: 300 * MiB,
  procs: [proc(41, 6 * GiB, { proc_id: 7, user: "bob" }), proc(42, 512 * MiB, { container: "web-1" })],
  unreadable: 0, limit: 50, scan_ms: 12, ...over,
});

describe("swapPct", () => {
  it("keeps small fractions visible", () => {
    expect(swapPct(0)).toBe("0%");
    expect(swapPct(0.00054)).toBe("0.05%");
    expect(swapPct(0.0123)).toBe("1.2%");
    expect(swapPct(0.25)).toBe("25%");
  });
});

describe("Swap section", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    window.history.replaceState(null, "", "/system");
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("shows used of total, the share and the free and cached amounts", () => {
    act(() => root.render(<SwapNumbers data={info()} error={null} />));
    const t = host.textContent!;
    expect(t).toContain("18.0 GiB");
    expect(t).toContain("used of 72.0 GiB");
    expect(t).toContain("25%");
    expect(t).toContain("free 54.0 GiB");
    expect(t).toContain("300 MiB");
    expect(host.querySelector("[role=meter]")!.getAttribute("aria-valuenow")).toBe(String(18 * GiB));
  });

  it("says when the machine has no swap, in both cards", () => {
    const none = info({ total: 0, used: 0, free: 0, cached: 0, procs: [] });
    act(() => root.render(<><SwapNumbers data={none} error={null} /><SwapTable data={none} error={null} /></>));
    expect(host.querySelector("[data-swap-none]")).not.toBeNull();
    expect(host.textContent).toContain("No swap on this machine.");
    expect(host.querySelector("[role=meter]")).toBeNull();
  });

  it("says when the numbers cannot be read", () => {
    act(() => root.render(<SwapNumbers data={info({ total: null, used: null, free: null, cached: null, procs: [] })} error={null} />));
    expect(host.textContent).toContain("cannot read its swap numbers");
  });

  it("lists the holders in the server's order with swap and rss", () => {
    act(() => root.render(<SwapTable data={info()} error={null} />));
    const rows = [...host.querySelectorAll("[data-swap-pid]")];
    expect(rows.map((r) => r.getAttribute("data-swap-pid"))).toEqual(["41", "42"]);
    expect(rows[0]!.textContent).toContain("bob · 41");
    expect(rows[0]!.textContent).toContain("6.0 GiB");
    expect(rows[1]!.textContent).toContain("512 MiB");
    expect(rows[1]!.textContent).toContain("web-1");
  });

  it("opens the process detail for a recorded process and expands one that is not", () => {
    act(() => root.render(<SwapTable data={info()} error={null} />));
    const [linked, plain] = [...host.querySelectorAll<HTMLButtonElement>("[data-swap-pid]")];
    act(() => linked!.click());
    expect(new URLSearchParams(window.location.search).get("proc")).toBe("7");
    expect(plain!.getAttribute("aria-expanded")).toBe("false");
    act(() => plain!.click());
    expect(plain!.getAttribute("aria-expanded")).toBe("true");
  });

  it("says how many processes could not be read, and that only the largest are shown", () => {
    const many = info({ procs: Array.from({ length: 50 }, (_, i) => proc(100 + i, (60 - i) * MiB)), unreadable: 3 });
    act(() => root.render(<SwapTable data={many} error={null} />));
    expect(host.querySelector("[data-swap-unreadable]")!.textContent).toBe("3 processes could not be read and are not listed.");
    expect(host.textContent).toContain("the 50 largest");
  });

  it("says when no process holds swap", () => {
    act(() => root.render(<SwapTable data={info({ used: 0, procs: [] })} error={null} />));
    expect(host.textContent).toContain("No process holds swap.");
  });
});
