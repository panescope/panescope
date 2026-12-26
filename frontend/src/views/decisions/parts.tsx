// What the Decisions page of one machine and the hub's page of all machines both show: marks, where an entry
// comes from, and a flag with its objection. Every text is an agent's, so it is a React text node, never HTML.
import { useEffect, useState } from "react";
import { AlertTriangle, Bell, Bot } from "lucide-react";
import { errorText } from "../../api/client";
import { COMMENT_MAX, decisionsApi, machineAnswer, type DecisionStatus, type Flag, type FlagStatus, type FlagSummary } from "../../api/decisions";
import { Said } from "../../components/Said";
import { commentError, expiresText, FLAG_STATUS_TEXT, formatWhen, holdEntry, notifyPermission, STATUS_TEXT } from "../../state/decisions";
import { useInstance } from "../../state/instance";
import { folderText } from "./folderTree";

/** On a hub's page of all machines: the machine that stores an entry, so the one its answer goes to
 * (`machine` null: the hub itself). `answerable` false: it takes no answers through the hub. */
export type Target = { machine: string | null; name: string; answerable: boolean };

export const card = "rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900";
export const muted = "text-xs text-slate-500 dark:text-slate-400";

const STATUS_CLS: Record<DecisionStatus, string> = {
  open: "bg-sky-100 text-sky-800 dark:bg-sky-900/50 dark:text-sky-200",
  answered: "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200",
  unverified: "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200",
};

const FLAG_CLS: Record<FlagStatus, string> = {
  open: "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-200",
  objected: "bg-rose-100 text-rose-800 dark:bg-rose-900/50 dark:text-rose-200",
  expired: STATUS_CLS.answered,
  unverified: STATUS_CLS.unverified,
};

export function Chip({ status }: { status: DecisionStatus }) {
  return <span className={"shrink-0 rounded px-1.5 py-0.5 text-[11px] font-semibold " + STATUS_CLS[status]}>{STATUS_TEXT[status]}</span>;
}

export function RiskMark({ kind }: { kind?: string }) {
  if (kind !== "risk") return null;
  return (
    <span className="shrink-0 rounded border border-amber-500 px-1 py-px text-[11px] font-semibold text-amber-700 dark:border-amber-500 dark:text-amber-300" data-risk>
      Risk
    </span>
  );
}

/** The machine a post came from, beside its folder; nothing for this server's own posts. */
function MachineName({ machine }: { machine?: string | null }) {
  if (!machine) return null;
  return (
    <span className="mr-1 inline-flex items-center rounded border border-violet-400 px-1 font-mono text-[11px] text-violet-800 dark:border-violet-600 dark:text-violet-200" title={`Posted from the machine ${machine}`} data-machine>
      {machine}
    </span>
  );
}

/** The card's folder, with ~ for home (this server's only); the full path on hover. */
export function Folder({ folder, machine, target }: { folder?: string | null; machine?: string | null; target?: Target }) {
  const home = useInstance()?.home ?? null;
  return (
    <>
      {target ? <StoredOn target={target} poster={machine} /> : <MachineName machine={machine} />}
      <span className="font-mono" title={folder ?? undefined} data-folder>
        <Said>{folderText(folder, machine || target?.machine ? null : home)}</Said>
      </span>
    </>
  );
}

/** "Machine's answer": an answer or objection given with a machine's decisions certificate. */
export function MachineMark({ who, what = "answer" }: { who: string | null; what?: "answer" | "objection" }) {
  if (!who) return null;
  return (
    <span className="inline-flex shrink-0 items-center gap-0.5 rounded bg-violet-600 px-1.5 py-0.5 text-[11px] font-semibold text-white" title={`Given by the machine ${who}, not by you`} data-machine-answer>
      <Bot size={12} aria-hidden /> {`Machine's ${what}`}
    </span>
  );
}

/** Where an entry is stored, as the hub knows it; who posted it there is only that machine's word. */
export function StoredOn({ target, poster }: { target: Target; poster?: string | null }) {
  return (
    <>
      <span className="mr-1 inline-flex items-center rounded border border-sky-500 px-1 font-mono text-[11px] text-sky-800 dark:border-sky-600 dark:text-sky-200" title={`Stored on ${target.name}; an answer goes there`} data-stored-on={target.name}>
        on {target.name}
        {target.machine === null && " (this hub)"}
      </span>
      {poster && (
        <span data-posted-by>
          {target.name} says: posted by <Said>{poster}</Said> ·{" "}
        </span>
      )}
    </>
  );
}

/** The confirm step's words on where the answer goes. */
export function StoredThere({ target }: { target: Target }) {
  return (
    <span data-goes-to={target.name}>
      It goes to <b>{target.name}</b>
      {target.machine === null && " (this hub)"} and counts on that machine only.{" "}
    </span>
  );
}

/** In place of the answer buttons. */
export function NoAnswers({ target }: { target: Target }) {
  return (
    <p className={muted} data-not-answerable>
      {target.name} takes no answers through the hub. Answer on that machine's own panel.
    </p>
  );
}

export function NotifyOffer() {
  const [perm, setPerm] = useState(notifyPermission);
  if (perm === "granted" || perm === "unsupported") return null;
  if (perm === "denied") return <p className={muted}>Browser notifications are blocked for this site; the count in the header still updates.</p>;
  return (
    <div className={card + " flex flex-wrap items-center gap-2 px-3 py-2 text-sm"}>
      <Bell size={16} className="shrink-0 text-slate-500" />
      <span className="min-w-0 flex-1">Get a browser notification when an agent asks something while the panel is open.</span>
      <button className="btn" onClick={() => void Notification.requestPermission().then(setPerm, () => undefined)}>
        Turn on
      </button>
    </div>
  );
}

/** A comment written while another decision or flag stood under this id is not sent for the one shown now. */
export const staleText = (comment: string, textFor: string, sha256: string | undefined) => comment !== "" && textFor !== (sha256 ?? "");

export function StaleNote() {
  return (
    <p className="text-xs font-medium text-amber-700 dark:text-amber-300" role="alert" data-stale-text>
      This changed since you wrote your comment. Read it again, then edit or clear the comment: as it stands it is not sent.
    </p>
  );
}

export type FlagView = Omit<FlagSummary, "objection"> & { objection: { identity: string; at: string; comment?: string; scope?: "decisions" } | null };

/** `away`: its machine does not answer now, in words; the card is there for the text typed into it. */
export function FlagCard({ f, now, onChange, target, away = null }: { f: FlagView; now: number; onChange: (next?: Flag) => void; target?: Target; away?: string | null }) {
  // The hash of the flag the text is being written for; null while nothing is being written. The card is keyed
  // by machine and id, and a machine can come back with another flag under the same id: the text then belongs
  // to a flag that is no longer shown, so it is neither sent nor silently carried over.
  const [writtenFor, setWrittenFor] = useState<string | null>(null);
  const writing = writtenFor !== null;
  const changed = writing && writtenFor !== (f.sha256 ?? "");
  const setWriting = (on: boolean) => setWrittenFor(on ? (f.sha256 ?? "") : null);
  const [confirming, setConfirming] = useState(false);
  const [comment, setComment] = useState("");
  // The hash of the flag the comment was last edited under: a text kept over Cancel is not sent for another flag.
  const [textFor, setTextFor] = useState("");
  const stale = staleText(comment, textFor, f.sha256);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const cErr = commentError(comment, COMMENT_MAX);
  const on = target?.machine;
  useEffect(() => (writing && on !== undefined ? holdEntry(on, f.id) : undefined), [writing, on, f.id]);
  const objector = machineAnswer(f.objection);
  const confirm = async () => {
    setBusy(true);
    setErr(null);
    try {
      if (changed || stale) return; // the buttons are disabled; this holds even so
      const next = await decisionsApi.object(f.id, comment, writtenFor || undefined, target?.machine);
      setWriting(false);
      onChange(next);
    } catch (e) {
      setErr(errorText(e));
      onChange(); // 409: objected meanwhile, expired or changed; show the current state
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };
  return (
    <article className={card + " space-y-1.5 p-3"} data-flag={f.status}>
      <div className="flex items-start gap-2">
        <span className={"shrink-0 rounded px-1.5 py-0.5 text-[11px] font-semibold " + FLAG_CLS[f.status]}>{FLAG_STATUS_TEXT[f.status]}</span>
        <MachineMark who={objector} what="objection" />
        <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-sm font-medium">{f.chosen}</span>
      </div>
      <p className="whitespace-pre-wrap break-words text-sm text-slate-700 dark:text-slate-300">{f.why}</p>
      <p className={muted + " break-words"}>
        <Folder folder={f.folder} machine={f.machine} target={target} /> · <Said>{f.asked_by.phase}</Said> · <Said>{f.asked_by.step}</Said> · <Said>{formatWhen(f.created, now)}</Said>
        {f.status === "open" && ` · ${expiresText(f.expires, now)}`}
        {f.status === "objected" && f.objection &&
          (objector ? (
            <>
              {" "}
              · the machine <Said>{objector}</Said> objected <Said>{formatWhen(f.objection.at, now)}</Said>, not you
            </>
          ) : (
            <>
              {" "}
              · you objected <Said>{formatWhen(f.objection.at, now)}</Said>, as <Said>{f.objection.identity}</Said>
            </>
          ))}
      </p>
      {f.objection?.comment && <p className="whitespace-pre-wrap break-words rounded bg-rose-50 p-2 text-sm dark:bg-rose-950/40">{f.objection.comment}</p>}
      {f.status === "unverified" && <p className="text-xs text-amber-800 dark:text-amber-200" data-unverified>An objection is on file, but the panel could not confirm it against its audit log, so it does not count.</p>}
      {f.status === "open" && target?.answerable === false && <NoAnswers target={target} />}
      {f.status === "open" && target?.answerable !== false && !writing && (
        <button className="btn" onClick={() => setWriting(true)}>
          Object
        </button>
      )}
      {f.status === "open" && writing && (
        <div className="space-y-2 border-t border-slate-200 pt-2 dark:border-slate-800">
          <label className="block">
            <span className="label">Comment for the agent (optional)</span>
            <textarea
              className="input min-h-[4rem] w-full"
              value={comment}
              onChange={(e) => {
                setComment(e.target.value);
                setTextFor(f.sha256 ?? "");
              }}
              disabled={busy}
            />
          </label>
          {cErr && <p className="text-xs text-red-600 dark:text-red-400">{cErr}</p>}
          {away && (
            <p className="text-xs font-medium text-amber-700 dark:text-amber-300" role="status" data-away>
              {away}
            </p>
          )}
          {changed && (
            <p className="text-xs font-medium text-amber-700 dark:text-amber-300" role="alert" data-flag-changed>
              This flag changed while you were writing. Your text was written for the earlier one and is not sent. Read the flag again; to object to it as it is now, press Cancel, then Object.
            </p>
          )}
          {stale && !changed && <StaleNote />}
          {!confirming ? (
            <div className="flex flex-wrap gap-2">
              <button className="btn-primary" onClick={() => setConfirming(true)} disabled={!!cErr || changed || stale}>
                Object
              </button>
              <button className="btn" onClick={() => setWriting(false)}>
                Cancel
              </button>
            </div>
          ) : (
            <div className="rounded-md border border-rose-400 bg-rose-50 p-3 text-sm dark:border-rose-700 dark:bg-rose-950/40">
              <p className="break-words">
                You object to this flag{comment.trim() ? ", with your comment." : ", without a comment."} {target && <StoredThere target={target} />}It cannot be changed here afterwards.
              </p>
              <div className="mt-2 flex gap-2">
                <button className="btn-primary" onClick={() => void confirm()} disabled={busy || !!cErr || changed || stale}>
                  {busy ? "Saving…" : "Confirm"}
                </button>
                <button className="btn" onClick={() => setConfirming(false)} disabled={busy}>
                  Back
                </button>
              </div>
            </div>
          )}
        </div>
      )}
      {err && (
        <p className="flex items-start gap-1.5 rounded-md bg-red-50 p-2 text-sm text-red-700 dark:bg-red-950/50 dark:text-red-300" role="alert">
          <AlertTriangle size={16} className="mt-0.5 shrink-0" /> {err}
        </p>
      )}
    </article>
  );
}

