// Decisions: what agents asked the user, open
// ones first; one decision is the same route with ?id=<id>. Every field comes from
// a file an agent wrote, so it is rendered as plain text only (React text nodes,
// never HTML). An answer is final: one button per option, then a confirm step.
// Risks carry a "Risk" marker and three more fields; flags (what an agent
// chose and why) sit in their own group below and take one final "Object".
// Every card names its folder; the folder menu narrows the list through ?folder= and is
// remembered in this browser; the tab's count still counts every open decision.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ArrowLeft, Bell, Check, ChevronRight, RefreshCw } from "lucide-react";
import { COMMENT_MAX, decisionsApi, isFlag, type Decision, type DecisionList, type DecisionStatus, type Flag, type FlagStatus, type FlagSummary } from "../../api/decisions";
import { errorText } from "../../api/client";
import { useTicker } from "../../hooks/useTabVisible";
import { linkClick, qget, stickyQuery, useSearch, withQuery } from "../../router";
import { useShell } from "../../shell";
import { commentError, expiresText, FLAG_STATUS_TEXT, formatWhen, notifyPermission, refreshDecisions, STATUS_TEXT, useDecisionCount } from "../../state/decisions";
import { useInstance } from "../../state/instance";
import { folderText, folderTree, storedFolder, storeFolder, type FolderNode } from "./folderTree";

const card = "rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900";
const muted = "text-xs text-slate-500 dark:text-slate-400";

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

function Chip({ status }: { status: DecisionStatus }) {
  return <span className={"shrink-0 rounded px-1.5 py-0.5 text-[11px] font-semibold " + STATUS_CLS[status]}>{STATUS_TEXT[status]}</span>;
}

function RiskMark({ kind }: { kind?: string }) {
  if (kind !== "risk") return null;
  return (
    <span className="shrink-0 rounded border border-amber-500 px-1 py-px text-[11px] font-semibold text-amber-700 dark:border-amber-500 dark:text-amber-300" data-risk>
      Risk
    </span>
  );
}

const hrefOf = (search: string, id: string | null) => "/decisions" + withQuery(stickyQuery(search), { id });

/** The card's folder, with ~ for home; the full path on hover. */
function Folder({ folder }: { folder?: string | null }) {
  const home = useInstance()?.home ?? null;
  return (
    <span className="font-mono" title={folder ?? undefined} data-folder>
      {folderText(folder, home)}
    </span>
  );
}

/** The folder menu: "All folders", then the tree (projects by name), each with its count. */
function FolderMenu({ nodes, value, onChange }: { nodes: FolderNode[]; value: string | null; onChange: (f: string | null) => void }) {
  const home = useInstance()?.home ?? null;
  const known = value === null || nodes.some((n) => n.path === value);
  return (
    <label className="flex min-w-0 items-center gap-2 text-sm">
      <span className={muted + " shrink-0"}>Folder</span>
      <select className="input min-w-0 max-w-full flex-1 py-1 sm:flex-none" value={value ?? ""} onChange={(e) => onChange(e.target.value || null)} aria-label="Show decisions of folder" data-folder-menu>
        <option value="">All folders</option>
        {nodes.map((n) => (
          <option key={n.path} value={n.path} title={n.path}>
            {"\u00a0\u00a0".repeat(n.depth) + n.label + (n.project ? " (project)" : "") + ` · ${n.count}`}
          </option>
        ))}
        {!known && <option value={value}>{folderText(value, home)} · none now</option>}
      </select>
    </label>
  );
}

export default function DecisionsView() {
  const search = useSearch();
  const id = qget(search, "id");
  useEffect(() => {
    document.title = "Decisions · Panescope";
    return () => {
      document.title = "Panescope";
    };
  }, []);
  const { health } = useShell();
  return (
    <main className={"mx-auto max-w-[900px] space-y-3 px-3 py-3 sm:px-4 " + (health.state === "unreachable" ? "opacity-40 grayscale" : "")}>
      {id ? <DecisionPage key={id} id={id} /> : <DecisionsList />}
    </main>
  );
}

function NotifyOffer() {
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

function DecisionsList() {
  const search = useSearch();
  const count = useDecisionCount();
  const now = useTicker(60_000) * 1000;
  const inst = useInstance();
  const [folder, setFolder] = useState<string | null>(storedFolder);
  const [all, setAll] = useState<DecisionList | null>(null);
  const [list, setList] = useState<DecisionList | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const seq = useRef(0);
  const load = useCallback(async () => {
    const n = ++seq.current;
    setLoading(true);
    try {
      // every decision feeds the menu; the server narrows the list itself (?folder=)
      const [a, f] = await Promise.all([decisionsApi.list(), folder ? decisionsApi.list(folder) : null]);
      if (n !== seq.current) return;
      setAll(a);
      setList(f ?? a);
      setErr(null);
    } catch (e) {
      if (n === seq.current) setErr(errorText(e));
    } finally {
      if (n === seq.current) setLoading(false);
    }
  }, [folder]);
  // Reload when the shell's poll sees the open count change, or the folder changes.
  useEffect(() => void load(), [load, count.open]);
  const nodes = useMemo(
    () => folderTree([...(all?.decisions ?? []), ...(all?.flags ?? [])].map((d) => d.folder), inst?.roots ?? [], inst?.home ?? null),
    [all, inst],
  );
  const pick = (f: string | null) => {
    storeFolder(f);
    setList(null);
    setFolder(f);
  };

  return (
    <>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Decisions</h2>
          {list && (
            <p className={muted}>
              {folder
                ? `${list.open} waiting in this folder (${all?.open ?? list.open} in all) · ${list.decisions.length} shown`
                : `${list.open === 0 ? "Nothing waits for you." : `${list.open} waiting for you`} · ${list.decisions.length} in all`}
            </p>
          )}
        </div>
        <button className="icon-btn" onClick={() => void load()} title="Refresh now" aria-label="Refresh">
          <RefreshCw size={17} className={loading ? "animate-spin" : ""} />
        </button>
      </div>
      {(nodes.length > 0 || folder) && <FolderMenu nodes={nodes} value={folder} onChange={pick} />}
      <NotifyOffer />
      {!list ? (
        <div className="py-20 text-center text-sm text-slate-500">{err ? `Could not load decisions: ${err}` : "Loading…"}</div>
      ) : (
        <>
          {err && <p className="text-xs text-red-600 dark:text-red-400">Refresh failed: {err}</p>}
          <div className={card + " divide-y divide-slate-100 overflow-hidden dark:divide-slate-800/70"}>
            {list.decisions.length === 0 && (
              <div className="px-3 py-10 text-center text-sm text-slate-500">
                {folder ? "No decisions for this folder." : <>No decisions yet. Scripts and agents post them with <code>panescope decide</code>.</>}
              </div>
            )}
            {list.decisions.map((d) => {
              const url = hrefOf(search, d.id);
              return (
                <a key={d.id} href={url} onClick={(e) => linkClick(e, url)} className="block px-3 py-2.5 hover:bg-slate-50 dark:hover:bg-slate-800/50">
                  <div className="flex items-start gap-2">
                    <Chip status={d.status} />
                    <RiskMark kind={d.kind} />
                    <span className={"min-w-0 flex-1 break-words text-sm " + (d.status === "open" ? "font-semibold" : "")}>{d.question}</span>
                  </div>
                  <p className={muted + " mt-1 break-words"}>
                    <Folder folder={d.folder} /> · {d.asked_by.phase} · {d.asked_by.step} · {formatWhen(d.created, now)}
                    {d.status === "answered" && d.answer && ` · answered “${d.answer.label ?? d.answer.option}” by ${d.answer.identity}`}
                  </p>
                </a>
              );
            })}
          </div>
          <Flags flags={list.flags ?? []} open={list.flags_open ?? 0} now={now} onChange={() => void load()} />
        </>
      )}
    </>
  );
}

/** The flags group: open ones expanded, collapsed to one line when there is none. */
function Flags({ flags, open, now, onChange }: { flags: FlagSummary[]; open: number; now: number; onChange: () => void }) {
  const [shown, setShown] = useState(open > 0);
  useEffect(() => setShown((s) => s || open > 0), [open]);
  return (
    <section className="pt-2" data-flags>
      <button className="flex w-full items-center gap-1.5 text-left" onClick={() => setShown(!shown)} aria-expanded={shown} disabled={flags.length === 0}>
        {flags.length > 0 && <ChevronRight size={15} className={"shrink-0 text-slate-500 transition-transform " + (shown ? "rotate-90" : "")} />}
        <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Flags</h2>
        <span className={muted + " min-w-0 flex-1"}>{flags.length === 0 ? "· none" : `· ${open} open · ${flags.length} in all`}</span>
      </button>
      {shown && flags.length > 0 && (
        <>
          <p className={muted + " mt-1"}>What agents chose on their own. Each is accepted after 15 days unless you object.</p>
          <div className="mt-2 space-y-2">
            {flags.map((f) => (
              <FlagCard key={f.id} f={f} now={now} onChange={onChange} />
            ))}
          </div>
        </>
      )}
    </section>
  );
}

type FlagView = Omit<FlagSummary, "objection"> & { objection: { identity: string; at: string; comment?: string } | null };

function FlagCard({ f, now, onChange }: { f: FlagView; now: number; onChange: (next?: Flag) => void }) {
  const [writing, setWriting] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const cErr = commentError(comment, COMMENT_MAX);
  const confirm = async () => {
    setBusy(true);
    setErr(null);
    try {
      const next = await decisionsApi.object(f.id, comment, f.sha256 || undefined);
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
        <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-sm font-medium">{f.chosen}</span>
      </div>
      <p className="whitespace-pre-wrap break-words text-sm text-slate-700 dark:text-slate-300">{f.why}</p>
      <p className={muted + " break-words"}>
        <Folder folder={f.folder} /> · {f.asked_by.phase} · {f.asked_by.step} · {formatWhen(f.created, now)}
        {f.status === "open" && ` · ${expiresText(f.expires, now)}`}
        {f.status === "objected" && f.objection && ` · you objected ${formatWhen(f.objection.at, now)}, as ${f.objection.identity}`}
      </p>
      {f.objection?.comment && <p className="whitespace-pre-wrap break-words rounded bg-rose-50 p-2 text-sm dark:bg-rose-950/40">{f.objection.comment}</p>}
      {f.status === "unverified" && <p className="text-xs text-amber-800 dark:text-amber-200">An objection is on file, but the panel could not confirm it against its audit log, so it does not count.</p>}
      {f.status === "open" && !writing && (
        <button className="btn" onClick={() => setWriting(true)}>
          Object
        </button>
      )}
      {f.status === "open" && writing && (
        <div className="space-y-2 border-t border-slate-200 pt-2 dark:border-slate-800">
          <label className="block">
            <span className="label">Comment for the agent (optional)</span>
            <textarea className="input min-h-[4rem] w-full" value={comment} onChange={(e) => setComment(e.target.value)} disabled={busy} />
          </label>
          {cErr && <p className="text-xs text-red-600 dark:text-red-400">{cErr}</p>}
          {!confirming ? (
            <div className="flex flex-wrap gap-2">
              <button className="btn-primary" onClick={() => setConfirming(true)} disabled={!!cErr}>
                Object
              </button>
              <button className="btn" onClick={() => setWriting(false)}>
                Cancel
              </button>
            </div>
          ) : (
            <div className="rounded-md border border-rose-400 bg-rose-50 p-3 text-sm dark:border-rose-700 dark:bg-rose-950/40">
              <p className="break-words">
                You object to this flag{comment.trim() ? ", with your comment." : ", without a comment."} It cannot be changed here afterwards.
              </p>
              <div className="mt-2 flex gap-2">
                <button className="btn-primary" onClick={() => void confirm()} disabled={busy || !!cErr}>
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

/** A flag opened by its id (?id=): the same card, with "All decisions" above it. */
function FlagPage({ f, reload, header }: { f: Flag; reload: (next?: Flag) => void; header: React.ReactNode }) {
  const now = useTicker(60_000) * 1000;
  return (
    <>
      {header}
      <FlagCard f={{ ...f, sha256: f.sha256 ?? "" }} now={now} onChange={reload} />
    </>
  );
}

function Points({ items, sign, cls }: { items: string[]; sign: string; cls: string }) {
  if (items.length === 0) return null;
  return (
    <ul className="mt-1 space-y-0.5 text-sm">
      {items.map((t, i) => (
        <li key={i} className="flex gap-1.5">
          <span className={"shrink-0 font-bold " + cls} aria-hidden>
            {sign}
          </span>
          <span className="min-w-0 whitespace-pre-wrap break-words">{t}</span>
        </li>
      ))}
    </ul>
  );
}

function Text({ label, text }: { label: string; text: string }) {
  if (!text.trim()) return null;
  return (
    <section>
      <h3 className="label">{label}</h3>
      <p className="whitespace-pre-wrap break-words text-sm">{text}</p>
    </section>
  );
}

function DecisionPage({ id }: { id: string }) {
  const search = useSearch();
  const now = useTicker(60_000) * 1000;
  const [d, setD] = useState<Decision | Flag | null>(null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [comment, setComment] = useState("");
  const [pick, setPick] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setD(await decisionsApi.get(id));
      setLoadErr(null);
    } catch (e) {
      setLoadErr(errorText(e));
    }
  }, [id]);
  useEffect(() => void load(), [load]);

  const back = hrefOf(search, null);
  const header = (
    <a href={back} onClick={(e) => linkClick(e, back)} className="inline-flex items-center gap-1 text-sm text-sky-700 hover:underline dark:text-sky-400">
      <ArrowLeft size={15} /> All decisions
    </a>
  );
  if (!d) return <>{header}<div className="py-20 text-center text-sm text-slate-500">{loadErr ? `Could not load the decision: ${loadErr}` : "Loading…"}</div></>;
  if (isFlag(d))
    return (
      <FlagPage
        f={d}
        header={header}
        reload={(next) => {
          if (next) setD(next);
          else void load();
          void refreshDecisions();
        }}
      />
    );

  const labelOf = (key: string) => d.options.find((o) => o.key === key)?.label ?? key;
  const cErr = commentError(comment, COMMENT_MAX);
  const confirm = async () => {
    if (!pick) return;
    setBusy(true);
    setErr(null);
    try {
      setD(await decisionsApi.answer(d.id, pick, comment, d.sha256));
      setPick(null);
    } catch (e) {
      setErr(errorText(e));
      setPick(null); // pick again after reading the reloaded decision
      void load(); // 409: answered meanwhile, or the decision changed; show the current one
    } finally {
      setBusy(false);
      void refreshDecisions();
    }
  };

  return (
    <>
      {header}
      <article className={card + " space-y-4 p-3 sm:p-4"}>
        <div>
          <div className="flex items-start gap-2">
            <Chip status={d.status} />
            <RiskMark kind={d.kind} />
            <p className={muted + " break-words"}>
              <Folder folder={d.folder} /> · {d.asked_by.phase} · {d.asked_by.step} · {formatWhen(d.created, now)}
            </p>
          </div>
          <h2 className="mt-2 whitespace-pre-wrap break-words text-base font-semibold">{d.question}</h2>
        </div>
        <Text label="Context" text={d.context} />
        {d.kind === "risk" && (
          <div className="space-y-3 rounded-md border border-amber-300 p-2.5 dark:border-amber-800" data-risk-fields>
            <Text label="What was accepted, and when" text={d.accepted ?? ""} />
            <Text label="What it could affect" text={d.could_affect ?? ""} />
            <Text label="What protects today" text={d.protected_by ?? ""} />
          </div>
        )}
        <section>
          <h3 className="label">Options</h3>
          <div className="space-y-2">
            {d.options.map((o) => {
              const rec = o.key === d.recommendation;
              const chosen = d.answer?.option === o.key;
              return (
                <div key={o.key} className={"rounded-md border p-2.5 " + (chosen ? "border-emerald-500 dark:border-emerald-600" : rec ? "border-sky-400 dark:border-sky-700" : "border-slate-200 dark:border-slate-800")}>
                  <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                    <span className="min-w-0 break-words font-medium">{o.label}</span>
                    {rec && <span className="rounded bg-sky-600 px-1.5 text-[11px] font-semibold text-white">Recommended</span>}
                    {chosen && <span className="rounded bg-emerald-600 px-1.5 text-[11px] font-semibold text-white">Your answer</span>}
                  </div>
                  <Points items={o.pluses} sign="+" cls="text-emerald-600 dark:text-emerald-400" />
                  <Points items={o.minuses} sign="−" cls="text-red-600 dark:text-red-400" />
                </div>
              );
            })}
          </div>
        </section>
        <Text label={`Why “${labelOf(d.recommendation)}” is recommended`} text={d.why} />
        <Text label="Why you might choose otherwise" text={d.why_otherwise} />

        {d.status === "answered" && d.answer && (
          <section className="rounded-md bg-emerald-50 p-3 text-sm dark:bg-emerald-950/40">
            <p className="flex items-start gap-1.5 font-medium">
              <Check size={16} className="mt-0.5 shrink-0 text-emerald-600" />
              <span className="min-w-0 break-words">
                Answered: {d.answer.label ?? labelOf(d.answer.option)} · by {d.answer.identity} · {formatWhen(d.answer.at, now)}
              </span>
            </p>
            {d.answer.comment && <p className="mt-2 whitespace-pre-wrap break-words">{d.answer.comment}</p>}
          </section>
        )}
        {d.status === "unverified" && (
          <section className="rounded-md bg-amber-50 p-3 text-sm text-amber-950 dark:bg-amber-950/40 dark:text-amber-100" role="alert">
            <p className="flex items-start gap-1.5 font-medium">
              <AlertTriangle size={16} className="mt-0.5 shrink-0" />
              <span className="min-w-0 break-words">
                An answer is on file, but the panel could not confirm it against its audit log, so it does not count.
                {d.answer ? ` It says: ${d.answer.label ?? labelOf(d.answer.option)}, by ${d.answer.identity}, ${formatWhen(d.answer.at, now)}.` : " The answer file cannot be read."}
              </span>
            </p>
            {d.answer?.comment && <p className="mt-2 whitespace-pre-wrap break-words">{d.answer.comment}</p>}
            <p className="mt-2">Tell the agent directly, or ask it to post the decision again.</p>
          </section>
        )}

        {d.status === "open" && (
          <section className="space-y-2 border-t border-slate-200 pt-3 dark:border-slate-800">
            <label className="block">
              <span className="label">Comment for the agent (optional)</span>
              <textarea className="input min-h-[5rem] w-full" value={comment} onChange={(e) => setComment(e.target.value)} disabled={busy} />
            </label>
            {cErr && <p className="text-xs text-red-600 dark:text-red-400">{cErr}</p>}
            {pick === null ? (
              <>
                <p className={muted}>Pick one. You confirm in the next step; after that the answer is final.</p>
                <div className="flex flex-col gap-2 sm:flex-row sm:flex-wrap">
                  {d.options.map((o) => (
                    <button key={o.key} className={o.key === d.recommendation ? "btn-primary" : "btn"} onClick={() => setPick(o.key)} disabled={!!cErr}>
                      <span className="break-words text-left">{o.label}</span>
                    </button>
                  ))}
                </div>
              </>
            ) : (
              <div className="rounded-md border border-sky-400 bg-sky-50 p-3 text-sm dark:border-sky-700 dark:bg-sky-950/40">
                <p className="break-words">
                  Your answer: <b>{labelOf(pick)}</b>
                  {comment.trim() ? ", with your comment." : ", without a comment."} It cannot be changed here afterwards.
                </p>
                <div className="mt-2 flex gap-2">
                  <button className="btn-primary" onClick={() => void confirm()} disabled={busy || !!cErr}>
                    {busy ? "Saving…" : "Confirm"}
                  </button>
                  <button className="btn" onClick={() => setPick(null)} disabled={busy}>
                    Back
                  </button>
                </div>
              </div>
            )}
          </section>
        )}
        {err && (
          <p className="flex items-start gap-1.5 rounded-md bg-red-50 p-2 text-sm text-red-700 dark:bg-red-950/50 dark:text-red-300" role="alert">
            <AlertTriangle size={16} className="mt-0.5 shrink-0" /> {err}
          </p>
        )}
      </article>
    </>
  );
}
