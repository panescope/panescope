// Fake decision routes for ?mock=1, about the demo's
// invented projects: two open decisions (one with HTML-looking text, which must show
// as plain text), one answered, one whose answer could not be confirmed. A third open
// one arrives 45 s after load, so the count and the browser notification can be seen.
// The first open one is a risk; two flags (one open, one objected) sit apart and never count.
// Each sits in an invented folder (one has none); ?folder= applies the backend's rule.
// Two invented machines posted over the API: one open question and one flag from build-box, and one
// question from lab-laptop (a Windows folder) that its own certificate answered: a machine's answer.
import type { Decision, DecisionSummary, Flag, FlagSummary } from "../api/decisions";
import { COMMENT_MAX } from "../api/decisions";
import { inPlace } from "../views/decisions/folderTree";

const HOME = "/home/alice";
const PROJ = `${HOME}/Projects`;

const iso = (agoS: number) => new Date(Date.now() - agoS * 1000).toISOString().replace(/\.\d+Z$/, "+00:00");
const id = (agoS: number, hex: string) => {
  const d = new Date(Date.now() - agoS * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getUTCFullYear()}${p(d.getUTCMonth() + 1)}${p(d.getUTCDate())}-${p(d.getUTCHours())}${p(d.getUTCMinutes())}${p(d.getUTCSeconds())}-${hex}`;
};

function make(agoS: number, hex: string, phase: string, step: string, question: string, extra: Partial<Decision> = {}): Decision {
  return {
    id: id(agoS, hex),
    folder: `${PROJ}/${phase}`,
    created: iso(agoS),
    asked_by: { phase, step },
    question,
    context: "The agent explains here what it found and why it cannot decide alone.\nA second line keeps its line break.",
    options: [
      { key: "a", label: "Keep the current behaviour", pluses: ["Nothing changes for users"], minuses: ["The gap stays open"] },
      { key: "b", label: "Change it now", pluses: ["Closes the gap", "Small change"], minuses: ["Users must update their config"] },
    ],
    recommendation: "b",
    why: "It is cheap now and expensive after the release.",
    why_otherwise: "If the release date matters more than the gap.",
    status: "open",
    answer: null,
    sha256: hex.repeat(10).padEnd(64, "0"),
    ...extra,
  };
}

export function createDecisionsMock() {
  const all: Decision[] = [
    make(25 * 60, "a1b2c3", "webapp", "milestone 2", "How many nightly database dumps should backup-host keep?", {
      options: [
        { key: "seven", label: "Keep seven", pluses: ["A week to notice a bad change"], minuses: ["Older mistakes cannot be undone from a dump"] },
        { key: "thirty", label: "Keep thirty", pluses: ["A month back"], minuses: ["About 2 GB on backup-host"] },
        { key: "all", label: "Keep all", pluses: [], minuses: ["The backup disk fills over the years"] },
      ],
      recommendation: "seven",
      kind: "risk",
      accepted: "2026-10-02: dumps older than a week are deleted on backup-host.",
      could_affect: "A data mistake noticed after eight days cannot be undone from a dump.",
      protected_by: "The weekly offsite disk keeps one dump per month.",
      folder: `${PROJ}/webapp/deploy`,
    }),
    make(3 * 3600, "d4e5f6", "status-page", "v2 task 3", "Show <b>this</b> as text? <img src=x onerror=alert(1)>", {
      context: "Field text with <script>alert('x')</script> must appear literally.",
      folder: `${PROJ}/status-page/docs`,
    }),
    make(2 * 86400, "0a0b0c", "status-page", "v2 task 1", "Rename the config key redis_url to cache_url?", {
      status: "answered",
      answer: { id: "", option: "a", comment: "Keep it; every existing setup already uses redis_url.", identity: "alice@example.org", at: iso(2 * 86400 - 600) },
    }),
    make(4 * 86400, "1d2e3f", "ml-train", "sweep 4", "Move the nightly eval from GPU 1 to GPU 3?", {
      status: "unverified",
      answer: { id: "", option: "b", comment: "", identity: "bob@example.org", at: iso(4 * 86400 - 60) },
      folder: null,
    }),
    make(40 * 60, "b0b001", "render", "batch 2", "Render the preview frames at half size on build-box?", {
      machine: "build-box",
      folder: "/home/bob/Projects/render",
    }),
    make(86400, "ca2001", "notes", "sync 1", "Keep the notes vault in OneDrive as well?", {
      machine: "lab-laptop",
      folder: "/C:/Users/carol/Projects/notes",
      status: "answered",
      answer: { id: "", option: "a", comment: "Answered by the agent itself.", identity: "cert:lab-laptop", at: iso(86400 - 300), scope: "decisions" },
    }),
  ];
  for (const d of all) if (d.answer) Object.assign(d.answer, { id: d.id, label: d.options.find((o) => o.key === d.answer!.option)!.label, decision_sha256: d.sha256 });
  const flag = (agoS: number, hex: string, chosen: string, why: string): Flag => ({
    id: id(agoS, hex),
    kind: "flag",
    created: iso(agoS),
    asked_by: { phase: "infra", step: "playbook 6" },
    folder: `${HOME}/infra`,
    chosen,
    why,
    status: "open",
    expires: new Date(Date.now() + (15 * 86400 - agoS) * 1000).toISOString().replace(/\.\d+Z$/, "+00:00"),
    sha256: hex.repeat(10).padEnd(64, "0"),
    objection: null,
  });
  const flags: Flag[] = [
    flag(2 * 86400, "f1a900", "The CUDA role pins the same driver on every lab machine", "Bob's containers need the host's driver; <i>plain text</i> stays plain."),
    flag(5 * 86400, "f1a901", "Backups to backup-host start at 02:30 instead of 04:00", "The 04:00 slot overlaps the weekly storage scan."),
  ];
  flags.push({ ...flag(3 * 3600, "f1a902", "The render cache lives on the scratch disk of build-box", "It is rebuilt in ten minutes."), machine: "build-box", folder: "/home/bob/Projects/render", asked_by: { phase: "render", step: "batch 2" } });
  Object.assign(flags[1]!, { folder: `${PROJ}/webapp`, status: "objected", objection: { id: flags[1]!.id, objection: true, decision_sha256: flags[1]!.sha256, comment: "Keep 04:00; move the scan instead.", identity: "alice@example.org", at: iso(4 * 86400) } });
  const flagSummary = (f: Flag): FlagSummary => ({ ...f, sha256: f.sha256 ?? "", objection: f.objection && { identity: f.objection.identity, at: f.objection.at, ...(f.objection.scope ? { scope: f.objection.scope } : {}) } });
  setTimeout(() => all.push(make(0, "ffee01", "ml-train", "sweep 5", "A new question arrived while you watched: pin timm to 1.0 in ml-train?")), 45_000);

  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  const summary = (d: Decision): DecisionSummary => ({
    id: d.id,
    created: d.created,
    question: d.question,
    asked_by: d.asked_by,
    kind: d.kind ?? "decision",
    status: d.status,
    folder: d.folder ?? null,
    machine: d.machine ?? null,
    answer: d.answer && { option: d.answer.option, label: d.answer.label, identity: d.answer.identity, at: d.answer.at, ...(d.answer.scope ? { scope: d.answer.scope } : {}) },
  });

  return {
    handle(method: string, url: URL, b: Record<string, unknown>): Response | null {
      const p = url.pathname;
      if (method === "GET" && p === "/api/decisions") {
        const want = url.searchParams.getAll("folder");
        if (want.length > 1 || (want.length === 1 && !want[0]!.startsWith("/"))) return json(422, { detail: "invalid folder: must be an absolute path" });
        const f = want[0]?.replace(/\/+$/, "") || (want.length ? "/" : null);
        const ms = url.searchParams.getAll("machine");
        if (ms.length > 1 || (ms.length === 1 && !/^[a-z0-9][a-z0-9-]{0,39}$/.test(ms[0]!))) return json(422, { detail: "invalid machine: not a machine name" });
        const m = ms[0] ?? null;
        // the backend's folders.shown: a folder alone is this server's; a machine alone, all of its posts
        const keep = (x: { folder?: string | null; machine?: string | null }) =>
          f === null && m === null ? true : f === null ? (x.machine ?? null) === m : inPlace({ machine: m, folder: f }, x, HOME);
        const list = [...all.filter(keep)].sort((x, y) => y.id.localeCompare(x.id)).sort((x, y) => Number(x.status !== "open") - Number(y.status !== "open"));
        const fl = [...flags.filter(keep)].sort((x, y) => y.id.localeCompare(x.id)).sort((x, y) => Number(x.status !== "open") - Number(y.status !== "open"));
        return json(200, {
          decisions: list.map(summary),
          open: list.filter((d) => d.status === "open").length,
          flags: fl.map(flagSummary),
          flags_open: fl.filter((f) => f.status === "open").length,
        });
      }
      const m = /^\/api\/decisions\/([^/]+)(\/answer|\/object)?$/.exec(p);
      if (!m) return null;
      const fid = decodeURIComponent(m[1]!);
      const f = flags.find((x) => x.id === fid);
      if (f) {
        if (method === "GET" && !m[2]) return json(200, f);
        if (method !== "POST") return null;
        if (m[2] === "/answer") return json(422, { detail: "this is a flag: it takes an objection, not an answer" });
        const comment = b.comment ?? "";
        if (typeof comment !== "string" || comment.length > COMMENT_MAX) return json(422, { detail: "invalid body: comment" });
        if (f.status !== "open") return json(409, { detail: "already objected; an objection is final" });
        if (b.sha256 !== undefined && b.sha256 !== f.sha256) return json(409, { detail: "the decision changed since the page loaded it; reload" });
        Object.assign(f, { status: "objected", objection: { id: f.id, objection: true, decision_sha256: f.sha256!, comment, identity: "mock@example.com", at: iso(0) } });
        return json(200, f);
      }
      const d = all.find((x) => x.id === fid);
      if (!d) return json(404, { detail: "no such decision" });
      if (method === "GET" && !m[2]) return json(200, d);
      if (method === "POST" && m[2] === "/object") return json(422, { detail: "only a flag takes an objection" });
      if (method === "POST" && m[2]) {
        const option = b.option, comment = b.comment ?? "";
        if (typeof option !== "string" || !d.options.some((o) => o.key === option)) return json(422, { detail: "option was not posted" });
        if (typeof comment !== "string" || comment.length > COMMENT_MAX) return json(422, { detail: [{ loc: ["body", "comment"], msg: "too long" }] });
        if (d.status !== "open") return json(409, { detail: "already answered; an answer is final" });
        if (b.sha256 !== undefined && b.sha256 !== d.sha256) return json(409, { detail: "the decision changed since the page loaded it; reload" });
        d.status = "answered";
        d.answer = { id: d.id, option, label: d.options.find((o) => o.key === option)!.label, decision_sha256: d.sha256, comment, identity: "mock@example.com", at: iso(0) };
        return json(200, d);
      }
      return null;
    },
  };
}
