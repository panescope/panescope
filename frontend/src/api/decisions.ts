// Typed client for the decision routes (backend/panescope/routers/decisions.py). Agents post with `panescope decide`; the panel
// only reads decisions and records the user's answer (a flag: the objection), which is final.
import { getJson, postJson } from "./client";

export type DecisionStatus = "open" | "answered" | "unverified";
/** A risk is a decision with three more fields; a flag says what an agent chose and why. */
export type DecisionKind = "decision" | "risk" | "flag";
export type FlagStatus = "open" | "objected" | "expired" | "unverified";
export type Asker = { phase: string; step: string };
export type DecisionOption = { key: string; label: string; pluses: string[]; minuses: string[] };
/** `label` is the option's label as answered; `decision_sha256` ties the answer to the file the user saw. */
export type Answer = { id: string; option: string; label?: string; decision_sha256?: string; comment: string; identity: string; at: string };
export type AnswerSummary = Pick<Answer, "option" | "label" | "identity" | "at">;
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
};
/** A flag's objection, as the backend wrote it (final, like an answer). */
export type Objection = { id: string; objection: true; decision_sha256: string; comment: string; identity: string; at: string };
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
  objection: Pick<Objection, "identity" | "at"> | null;
  folder?: string | null;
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
};

/** The backend's cap on a comment (schema.COMMENT_MAX). */
export const COMMENT_MAX = 4000;

const enc = encodeURIComponent;

export const decisionsApi = {
  /** Every decision; with `folder`, only those the server connects to it (the counts too). */
  list: (folder?: string | null) => getJson<DecisionList>(folder ? `/api/decisions?folder=${enc(folder)}` : "/api/decisions"),
  get: (id: string) => getJson<Decision | Flag>(`/api/decisions/${enc(id)}`),
  answer: (id: string, option: string, comment: string, sha256?: string) =>
    postJson<Decision>(`/api/decisions/${enc(id)}/answer`, sha256 ? { option, comment, sha256 } : { option, comment }),
  object: (id: string, comment: string, sha256?: string) =>
    postJson<Flag>(`/api/decisions/${enc(id)}/object`, sha256 ? { comment, sha256 } : { comment }),
};

export const isFlag = (d: Decision | Flag): d is Flag => d.kind === "flag";
