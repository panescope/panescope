// The demo's two views tell one story: every pane that the projects mock links to a project
// sits, in the sessions mock, in that project with the same target, kind, cwd and state, on the
// project's branch; the named sessions hold no unlinked pane; filler panes sit in a project
// that exists, on its branch.
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import type { Snapshot } from "../api/types";
import { paneLinks, projectAt } from "./projects";
import { createMockTransport } from "./server";

const ROOT = "/home/alice/Projects";
let snap: Snapshot;

beforeAll(() => {
  vi.useFakeTimers(); // the mock's producers stay still
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null); // jsdom has no canvas
  createMockTransport();
  snap = (window as unknown as { panescopeMock: { snapshot: () => Snapshot } }).panescopeMock.snapshot();
});
afterAll(() => vi.useRealTimers());

const panes = () => snap.sessions.flatMap((s) => s.windows.flatMap((w) => w.panes));

describe("mock: sessions agree with projects", () => {
  it("every linked pane shows its project, cwd, branch, target, kind and state", () => {
    const links = paneLinks();
    expect(links.length).toBeGreaterThanOrEqual(4);
    for (const { path, panes: ls } of links)
      for (const l of ls) {
        const p = panes().find((x) => x.id === l.id);
        expect(p, l.id).toBeDefined();
        expect({ id: p!.id, target: p!.target, kind: p!.kind, status: p!.status, cwd: p!.cwd }).toEqual({ id: l.id, target: l.target, kind: l.kind, status: l.status, cwd: l.cwd });
        expect(p!.project, l.id).toEqual({ name: path.split("/").pop(), path: `${ROOT}/${path}` });
        expect(l.cwd === `${ROOT}/${path}` || l.cwd.startsWith(`${ROOT}/${path}/`), l.id).toBe(true);
        expect(p!.branch, l.id).toBe(projectAt(path)!.git?.branch ?? null);
      }
  });

  it("the named sessions hold only linked panes", () => {
    const linked = new Set(paneLinks().flatMap((x) => x.panes.map((l) => l.id)));
    const named = panes().filter((p) => ["ai", "gpu", "dev"].includes(p.session));
    expect(named.length).toBeGreaterThan(0);
    expect(named.filter((p) => !linked.has(p.id)).map((p) => p.target)).toEqual([]);
  });

  it("filler panes sit in a real project, on its branch", () => {
    const filler = panes().filter((p) => p.session.startsWith("job-"));
    expect(filler.length).toBeGreaterThan(0);
    for (const p of filler) {
      expect(p.cwd.startsWith(ROOT + "/"), p.target).toBe(true);
      const where = projectAt(p.cwd.slice(ROOT.length + 1));
      expect(where, p.target).not.toBeNull();
      expect(p.project, p.target).toEqual(where!.project);
      expect(p.branch, p.target).toBe(where!.git?.branch ?? null);
    }
  });
});
