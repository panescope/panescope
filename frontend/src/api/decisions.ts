// Typed client for the decision routes (backend/panescope/routers/decisions.py). Agents post with `panescope decide`, or
// from another machine over the API with a decisions certificate; the panel reads decisions and records the user's answer
// (a flag: the objection), which is final. An answer given with a decisions certificate carries `scope: "decisions"`:
// a machine's answer, never the user's.
import { ApiError, getJson, postJson } from "./client";
import { addr } from "./address";

export type DecisionStatus = "open" | "answered" | "unverified";
/** A risk is a decision with three more fields; a flag says what an agent chose and why. */
export type DecisionKind = "decision" | "risk" | "flag";
export type FlagStatus = "open" | "objected" | "expired" | "unverified";
export type Asker = { phase: string; step: string };
export type DecisionOption = { key: string; label: string; pluses: string[]; minuses: string[] };
/** `label` is the option's label as answered; `decision_sha256` ties the answer to the file the user saw;
 * `scope` "decisions": given with a machine's decisions certificate (absent: full access). */
export type Answer = { id: string; option: string; label?: string; decision_sha256?: string; comment: string; identity: string; at: string; scope?: "decisions" };
export type AnswerSummary = Pick<Answer, "option" | "label" | "identity" | "at" | "scope">;
export type DecisionSummary = {
  id: string;
  /** Absent from older backends: a decision. */
  kind?: DecisionKind;
  created: string;
  question: string;
  asked_by: Asker;
  status: DecisionStatus;
  answer: AnswerSummary | null;
  /** The folder it was posted from (or the instance's unfiled_folder); null: none. Absent from older backends. */
  folder?: string | null;
  /** The machine that posted it over the API (its certificate's name); null or absent: this server. */
  machine?: string | null;
};
/** A flag's objection, as the backend wrote it (final, like an answer). */
export type Objection = { id: string; objection: true; decision_sha256: string; comment: string; identity: string; at: string; scope?: "decisions" };
export type FlagSummary = {
  id: string;
  kind: "flag";
  created: string;
  asked_by: Asker;
  chosen: string;
  why: string;
  status: FlagStatus;
  /** When it is accepted unless the user objects (created + 15 days). */
  expires: string;
  sha256: string;
  objection: Pick<Objection, "identity" | "at" | "scope"> | null;
  folder?: string | null;
  machine?: string | null;
};
/** `open` counts open decisions and risks; flags are apart (none from older backends). */
export type DecisionList = { decisions: DecisionSummary[]; open: number; flags?: FlagSummary[]; flags_open?: number };
/** A flag as GET /api/decisions/{id} returns it. */
export type Flag = Omit<FlagSummary, "objection" | "sha256"> & { sha256?: string; objection: Objection | null };
export type Decision = {
  id: string;
  kind?: "decision" | "risk";
  created: string;
  asked_by: Asker;
  question: string;
  context: string;
  options: DecisionOption[];
  recommendation: string;
  why: string;
  why_otherwise: string;
  /** Risks only: what was accepted and when, what it could affect, what protects today. */
  accepted?: string;
  could_affect?: string;
  protected_by?: string;
  status: DecisionStatus;
  /** The hash of the decision file; posted back with the answer, so a decision that changed after
   * the page loaded it is refused (409, then the page reloads it). Optional only for older backends. */
  sha256?: string;
  /** null while open, and for "unverified" when the answer file itself is unreadable. */
  answer: Answer | null;
  folder?: string | null;
  machine?: string | null;
};

/** The backend's cap on a comment (schema.COMMENT_MAX). */
export const COMMENT_MAX = 4000;

const enc = encodeURIComponent;

/** Who gave an answer or objection, as the page names it: a machine by its name, else the identity. */
export const machineAnswer = (a: { identity: string; scope?: string } | null | undefined): string | null =>
  a && a.scope === "decisions" ? a.identity.replace(/^cert:/, "") : null;

const str = (v: unknown): boolean => typeof v === "string";
const strOr = (v: unknown): boolean => v == null || str(v);
const strs = (v: unknown): boolean => Array.isArray(v) && v.every(str);
const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const reply = (v: unknown): boolean => v === null || (isObj(v) && [v.identity, v.at, v.comment].every(str) && [v.option, v.label, v.scope].every(strOr));

/** A decision read through the hub from `machine`: that machine wrote it and the hub passed it on unread, so
 * it is shown only when it is the one asked for and every field has its type. */
export function checkedDecision(v: unknown, id: string, machine: string | null): Decision | Flag {
  const bad = new ApiError(`${machine ?? "The hub"} sent something that is not this decision, so it is not shown.`, 200, "http");
  if (!isObj(v) || v.id !== id || !isObj(v.asked_by)) throw bad;
  if (![v.created, v.asked_by.phase, v.asked_by.step].every(str) || ![v.folder, v.machine, v.sha256].every(strOr)) throw bad;
  const kind = v.kind ?? "decision";
  if (kind === "flag") {
    if (![v.chosen, v.why, v.expires].every(str) || !["open", "objected", "expired", "unverified"].includes(v.status as string) || !reply(v.objection)) throw bad;
    return v as unknown as Flag;
  }
  if ((kind !== "decision" && kind !== "risk") || !["open", "answered", "unverified"].includes(v.status as string) || !reply(v.answer)) throw bad;
  if (![v.question, v.context, v.recommendation, v.why, v.why_otherwise].every(str) || ![v.accepted, v.could_affect, v.protected_by].every(strOr)) throw bad;
  if (!Array.isArray(v.options) || !v.options.every((o) => isObj(o) && str(o.key) && str(o.label) && strs(o.pluses) && strs(o.minuses))) throw bad;
  return v as unknown as Decision;
}

const checked = async <T extends Decision | Flag>(p: Promise<T>, id: string, on?: string | null): Promise<T> =>
  on === undefined ? p : (checkedDecision(await p, id, on) as T);

/** `on`: the machine that stores the decision (null: the hub itself), on the hub's page of all machines;
 * left out, the machine shown. */
export const decisionsApi = {
  /** Every decision; with `folder`, only those the server connects to it (the counts too): a folder of `machine`
   * when it is named, else of this server; with `machine` alone, all of that machine's. */
  list: (folder?: string | null, machine?: string | null) => {
    const q = [machine ? `machine=${enc(machine)}` : "", folder ? `folder=${enc(folder)}` : ""].filter(Boolean).join("&");
    return getJson<DecisionList>(q ? addr(`/api/decisions?${q}`) : addr("/api/decisions"));
  },
  get: (id: string, on?: string | null) => checked(getJson<Decision | Flag>(addr(`/api/decisions/${enc(id)}`, on)), id, on),
  answer: (id: string, option: string, comment: string, sha256?: string, on?: string | null) =>
    checked(postJson<Decision>(addr(`/api/decisions/${enc(id)}/answer`, on), sha256 ? { option, comment, sha256 } : { option, comment }), id, on),
  object: (id: string, comment: string, sha256?: string, on?: string | null) =>
    checked(postJson<Flag>(addr(`/api/decisions/${enc(id)}/object`, on), sha256 ? { comment, sha256 } : { comment }), id, on),
};

export const isFlag = (d: Decision | Flag): d is Flag => d.kind === "flag";
