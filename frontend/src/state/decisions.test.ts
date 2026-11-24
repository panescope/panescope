import type { DecisionSummary } from "../api/decisions";
import { viewOf, TAB_OF, VIEW_PATH } from "../router";
import { createDecisionsMock } from "../mock/decisions";
import { commentError, expiresText, formatWhen, freshOpen, notificationText } from "./decisions";

const sum = (id: string, status: DecisionSummary["status"] = "open"): DecisionSummary => ({
  id,
  created: "2026-11-11T10:00:00+00:00",
  question: `q ${id}`,
  asked_by: { phase: "webapp", step: "milestone 5" },
  status,
  answer: null,
});

describe("decisions: new-decision detection", () => {
  it("takes the first reading as the baseline: no notification for what was already open", () => {
    const r = freshOpen(null, [sum("a"), sum("b", "answered")]);
    expect(r.fresh).toEqual([]);
    expect([...r.seen]).toEqual(["a"]);
  });

  it("reports only open decisions not seen before, once", () => {
    const r1 = freshOpen(new Set(["a"]), [sum("c"), sum("a"), sum("d", "answered")]);
    expect(r1.fresh.map((d) => d.id)).toEqual(["c"]);
    const r2 = freshOpen(r1.seen, [sum("c"), sum("a")]);
    expect(r2.fresh).toEqual([]);
  });

  it("does not report a decision again after it was answered and left the open set", () => {
    const r = freshOpen(new Set(["a"]), [sum("a", "answered")]);
    expect(r.fresh).toEqual([]);
    expect(r.seen.has("a")).toBe(true);
  });

  it("words one notification per poll", () => {
    expect(notificationText([])).toBeNull();
    expect(notificationText([sum("x")])).toEqual({ title: "A decision waits for you", body: "q x", id: "x" });
    const two = notificationText([sum("x"), sum("y")])!;
    expect(two.title).toBe("2 decisions wait for you");
    expect(two.id).toBeNull();
  });
});

describe("decisions: text", () => {
  it("formats a time with its age, and leaves a non-time as it is", () => {
    const t = Date.parse("2026-11-11T10:00:00Z");
    expect(formatWhen("2026-11-11T10:00:00+00:00", t + 30_000)).toMatch(/^2026-11-1\d \d\d:\d\d \(just now\)$/);
    expect(formatWhen("2026-11-11T10:00:00+00:00", t + 3 * 3600_000)).toMatch(/\(3 h ago\)$/);
    expect(formatWhen("2026-11-11T10:00:00+00:00", t + 2 * 86400_000)).toMatch(/\(2 d ago\)$/);
    expect(formatWhen("not a time", t)).toBe("not a time");
  });

  it("refuses a comment over the cap", () => {
    expect(commentError("x".repeat(4000), 4000)).toBeNull();
    expect(commentError("x".repeat(4003), 4000)).toMatch(/3 characters too long/);
  });
});

describe("decisions: route and mock", () => {
  it("has its own path and tab", () => {
    expect(viewOf("/decisions")).toBe("decisions");
    expect(viewOf("/decisions/")).toBe("decisions");
    expect(viewOf("/decisionsx")).toBe("sessions");
    expect(VIEW_PATH.decisions).toBe("/decisions");
    expect(TAB_OF.decisions).toBe("decisions");
  });

  it("the mock lists open first, answers once, and refuses a second answer and a foreign option", async () => {
    const m = createDecisionsMock();
    const u = (p: string) => new URL(p, "http://mock");
    const list = await m.handle("GET", u("/api/decisions"), {})!.json();
    expect(list.open).toBe(3); // one of them from another machine (build-box)
    expect(list.decisions.slice(0, 3).every((d: DecisionSummary) => d.status === "open")).toBe(true);
    const id = list.decisions[0].id as string;
    expect(m.handle("POST", u(`/api/decisions/${id}/answer`), { option: "zzz", comment: "" })!.status).toBe(422);
    expect(m.handle("POST", u(`/api/decisions/${id}/answer`), { option: "seven", comment: "", sha256: "0".repeat(64) })!.status).toBe(409);
    const ok = m.handle("POST", u(`/api/decisions/${id}/answer`), { option: "seven", comment: "fine" })!;
    expect(ok.status).toBe(200);
    const body = await ok.json();
    expect(body.answer.comment).toBe("fine");
    expect(body.answer.label).toBe("Keep seven");
    expect(m.handle("POST", u(`/api/decisions/${id}/answer`), { option: "thirty", comment: "" })!.status).toBe(409);
    expect((await m.handle("GET", u("/api/decisions"), {})!.json()).open).toBe(2);
  });
});

describe("decisions: kinds", () => {
  it("never notifies for a flag, but does for a risk", () => {
    const f = { ...sum("f"), kind: "flag" } as unknown as DecisionSummary;
    const r = { ...sum("r"), kind: "risk" as const };
    const got = freshOpen(new Set(), [f, r]);
    expect(got.fresh.map((d) => d.id)).toEqual(["r"]);
  });

  it("says how long a flag stays open", () => {
    const t = Date.parse("2026-11-12T10:00:00Z");
    expect(expiresText("2026-11-27T10:00:00+00:00", t)).toBe("accepted in 15 days");
    expect(expiresText("2026-11-27T09:59:00+00:00", t)).toBe("accepted in 15 days");
    expect(expiresText("2026-11-13T09:00:00+00:00", t)).toBe("accepted in 23 h");
    expect(expiresText("2026-11-12T10:30:00+00:00", t)).toBe("accepted in 30 min");
    expect(expiresText("2026-11-12T09:00:00+00:00", t)).toBe("accepted now");
    expect(expiresText("soon", t)).toBe("soon");
  });

  it("the mock has a risk and three flags; flags stay out of the count and take one objection", async () => {
    const m = createDecisionsMock();
    const u = (p: string) => new URL(p, "http://mock");
    const list = await m.handle("GET", u("/api/decisions"), {})!.json();
    expect(list.open).toBe(3);
    expect(list.decisions.some((d: DecisionSummary) => d.kind === "risk")).toBe(true);
    expect(list.flags).toHaveLength(3);
    expect(list.flags_open).toBe(2);
    const open = list.flags.find((f: { status: string; machine?: string | null }) => f.status === "open" && !f.machine);
    const risk = list.decisions.find((d: DecisionSummary) => d.kind === "risk");
    expect(m.handle("POST", u(`/api/decisions/${open.id}/answer`), { option: "a", comment: "" })!.status).toBe(422);
    expect(m.handle("POST", u(`/api/decisions/${risk.id}/object`), { comment: "" })!.status).toBe(422);
    const ok = m.handle("POST", u(`/api/decisions/${open.id}/object`), { comment: "not this", sha256: open.sha256 })!;
    expect(ok.status).toBe(200);
    expect((await ok.json()).status).toBe("objected");
    expect(m.handle("POST", u(`/api/decisions/${open.id}/object`), { comment: "" })!.status).toBe(409);
    const after = await m.handle("GET", u("/api/decisions"), {})!.json();
    expect(after.flags_open).toBe(1);
    expect(after.open).toBe(3);
  });
});
