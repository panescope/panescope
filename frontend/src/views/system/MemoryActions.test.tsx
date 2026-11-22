import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Instance, MemoryActions } from "../../api/instance";
import { systemApi, type DropCachesResult } from "../../api/system";
import { ApiError } from "../../api/client";
import * as instanceState from "../../state/instance";
import { MemoryActionsCard, outcomeText } from "./MemoryActions";

// The "Memory actions" card: its three states, the confirmation and the result (invented instance).
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const GiB = 1024 ** 3;
const ma = (state: MemoryActions["state"], detail = "detail text"): MemoryActions => ({
  state, detail, helper: "/usr/local/libexec/panescope-memory", command: "panescope memory-helper",
});
const inst = (m?: MemoryActions): Instance => ({
  name: "box", hostname: "box", user: "alice", home: "/home/alice", version: "t", roots: [],
  features: {} as Instance["features"], checked: 0, memory_actions: m,
});
const answer = (over: Partial<DropCachesResult>): DropCachesResult => ({
  action: "drop-caches", result: "done", detail: "RAM cache cleared", cached_before: null, cached_after: null,
  retry_after_s: null, ...over,
});

describe("outcomeText", () => {
  it("says how much was freed", () => {
    const o = outcomeText(answer({ cached_before: 40 * GiB, cached_after: 2 * GiB }));
    expect(o.tone).toBe("ok");
    expect(o.text).toBe("Freed 38.0 GiB: 40.0 GiB cached before, 2.0 GiB after.");
  });
  it("gives a refusal in plain words", () => {
    expect(outcomeText(answer({ result: "too_soon", detail: "too soon: it can be cleared again in 7 minutes" })))
      .toMatchObject({ tone: "warn", text: "Too soon: it can be cleared again in 7 minutes." });
    expect(outcomeText(answer({ result: "refused", detail: "sudo did not run the helper" })))
      .toMatchObject({ tone: "bad", text: "Not cleared: sudo did not run the helper" });
    expect(outcomeText(answer({ result: "timed_out", detail: "no answer within 120 seconds" })).tone).toBe("bad");
  });
});

describe("Memory actions card", () => {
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
    vi.restoreAllMocks();
  });
  const render = (m?: MemoryActions, pageCache: number | null = 41 * GiB) => {
    act(() => instanceState.setInstance(inst(m)));
    act(() => root.render(<MemoryActionsCard pageCache={pageCache} />));
  };
  const button = (label: string) => [...host.querySelectorAll("button")].find((b) => b.textContent!.includes(label))!;

  it("is not shown by an older backend", () => {
    render(undefined);
    expect(host.textContent).toBe("");
  });

  it("off: the button is disabled and the card says it needs root and how to turn it on", () => {
    const run = vi.spyOn(systemApi, "dropCaches");
    render(ma("off"));
    expect(host.querySelector("[data-memory-state]")!.getAttribute("data-memory-state")).toBe("off");
    expect(button("Clear RAM cache").disabled).toBe(true);
    const t = host.textContent!;
    expect(t).toContain("This action needs root access: a small helper and one sudoers line.");
    expect(t).toContain("panescope memory-helper");
    expect(t).toContain("[system] memory_actions = true");
    act(() => button("Clear RAM cache").click());
    expect(run).not.toHaveBeenCalled();
  });

  it("on but the helper is missing: disabled, with the reason, the command and a recheck", async () => {
    const refresh = vi.spyOn(instanceState, "refreshInstance").mockResolvedValue(inst(ma("missing")));
    render(ma("missing", "the helper /usr/local/libexec/panescope-memory is not installed"));
    expect(button("Clear RAM cache").disabled).toBe(true);
    expect(host.textContent).toContain("needs root access");
    expect(host.textContent).toContain("is not installed");
    expect(host.textContent).toContain("panescope memory-helper");
    await act(async () => button("Check again").click());
    expect(refresh).toHaveBeenCalledWith(true);
    expect(host.textContent).toContain("Still not ready.");
  });

  it("ready: asks first, naming the cached amount and the cost for everyone; Cancel runs nothing", () => {
    const run = vi.spyOn(systemApi, "dropCaches");
    render(ma("ready"));
    const b = button("Clear RAM cache");
    expect(b.disabled).toBe(false);
    act(() => b.click());
    const ask = host.querySelector("[data-memory-confirm]")!;
    expect(ask.textContent).toContain("41.0 GiB is cached right now");
    expect(ask.textContent).toContain("disk reads are slower for a while for everyone on this machine, running jobs included");
    act(() => button("Cancel").click());
    expect(host.querySelector("[data-memory-confirm]")).toBeNull();
    expect(run).not.toHaveBeenCalled();
  });

  it("ready: confirmed, it calls the action once and shows what was freed", async () => {
    let resolve!: (v: DropCachesResult) => void;
    const run = vi.spyOn(systemApi, "dropCaches").mockReturnValue(new Promise((r) => (resolve = r)));
    render(ma("ready"));
    act(() => button("Clear RAM cache").click());
    act(() => host.querySelector<HTMLButtonElement>("[data-memory-confirm] button")!.click());
    expect(run).toHaveBeenCalledTimes(1);
    expect(button("Clearing").disabled).toBe(true); // no second press while it runs
    await act(async () => resolve(answer({ cached_before: 41 * GiB, cached_after: 1 * GiB })));
    const res = host.querySelector("[data-memory-result]")!;
    expect(res.getAttribute("data-memory-result")).toBe("done");
    expect(res.textContent).toBe("Freed 40.0 GiB: 41.0 GiB cached before, 1.0 GiB after.");
  });

  it("ready: a refusal and a failed request are shown", async () => {
    vi.spyOn(systemApi, "dropCaches").mockResolvedValueOnce(answer({ result: "too_soon", detail: "too soon: again in 9 minutes", retry_after_s: 540 }))
      .mockRejectedValueOnce(new ApiError("Not signed in", 401, "auth"));
    render(ma("ready"), null);
    act(() => button("Clear RAM cache").click());
    expect(host.querySelector("[data-memory-confirm]")!.textContent).not.toContain("is cached right now");
    expect(host.querySelector("[data-memory-confirm]")!.textContent).toContain("How much is cached is not known yet.");
    await act(async () => host.querySelector<HTMLButtonElement>("[data-memory-confirm] button")!.click());
    expect(host.querySelector("[data-memory-result]")!.textContent).toBe("Too soon: again in 9 minutes.");
    act(() => button("Clear RAM cache").click());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-memory-confirm] button")!.click());
    expect(host.querySelector("[data-memory-result]")!.textContent).toBe("Not cleared: Not signed in");
  });
});
