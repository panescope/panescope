// Decisions: what agents asked the user, open
// ones first; one decision is the same route with ?id=<id>. Every field comes from
// a file an agent wrote, so it is rendered as plain text only (React text nodes,
// never HTML). An answer is final: one button per option, then a confirm step.
// Risks carry a "Risk" marker and three more fields; flags (what an agent
// chose and why) sit in their own group below and take one final "Object".
// Every card names its folder; the folder menu narrows the list through ?folder= and is
// remembered in this browser; the tab's count still counts every open decision.
// A post from another machine (its decisions certificate) names that machine beside the folder;
// the menu then groups folders by machine and keeps machines apart (?machine=). An answer or
// objection given with such a certificate is marked as the machine's, never shown as the user's.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ArrowLeft, Bell, Bot, Check, ChevronRight, RefreshCw } from "lucide-react";
import { COMMENT_MAX, decisionsApi, isFlag, machineAnswer, type Decision, type DecisionList, type DecisionStatus, type Flag, type FlagStatus, type FlagSummary } from "../../api/decisions";
import { errorText } from "../../api/client";
import { useTicker } from "../../hooks/useTabVisible";
import { linkClick, qget, stickyQuery, useSearch, withQuery } from "../../router";
import { page } from "../../api/address";
import { useShell } from "../../shell";
import { commentError, expiresText, FLAG_STATUS_TEXT, formatWhen, notifyPermission, refreshDecisions, STATUS_TEXT, useDecisionCount } from "../../state/decisions";
import { useInstance } from "../../state/instance";
import { folderText, folderTree, machinesOf, narrow, parsePlace, placeValue, storedPlace, storePlace, type FolderNode, type Place } from "./folderTree";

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

const hrefOf = (search: string, id: string | null) => page("/decisions") + withQuery(stickyQuery(search), { id });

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
function Folder({ folder, machine }: { folder?: string | null; machine?: string | null }) {
  const home = useInstance()?.home ?? null;
  return (
    <>
      <MachineName machine={machine} />
      <span className="font-mono" title={folder ?? undefined} data-folder>
        {folderText(folder, machine ? null : home)}
      </span>
    </>
  );
}

/** "Machine's answer": an answer or objection given with a machine's decisions certificate. */
function MachineMark({ who, what = "answer" }: { who: string | null; what?: "answer" | "objection" }) {
  if (!who) return null;
  return (
    <span className="inline-flex shrink-0 items-center gap-0.5 rounded bg-violet-600 px-1.5 py-0.5 text-[11px] font-semibold text-white" title={`Given by the machine ${who}, not by you`} data-machine-answer>
      <Bot size={12} aria-hidden /> {`Machine's ${what}`}
    </span>
  );
}

/** The menu: "All folders", then the tree (projects by name), each with its count. With posts from other
 * machines, one group per machine (this server first), each with its own "All folders" and tree. */
function PlaceMenu({ all, value, onChange }: { all: DecisionList | null; value: Place | null; onChange: (p: Place | null) => void }) {
  const inst = useInstance();
  const home = inst?.home ?? null;
  const entries = useMemo(() => [...(all?.decisions ?? []), ...(all?.flags ?? [])], [all]);
  const machines = useMemo(() => machinesOf(entries), [entries]);
  const groups = useMemo(() => {
    const server = entries.filter((e) => !e.machine);
    const out = [{ machine: null as string | null, label: `${inst?.name ?? "This server"} (this server)`, count: server.length, nodes: folderTree(server.map((e) => e.folder), inst?.roots ?? [], home) }];
    for (const m of machines) {
      const own = entries.filter((e) => e.machine === m.name);
      out.push({ machine: m.name, label: m.name, count: m.count, nodes: folderTree(own.map((e) => e.folder), [], null) });
    }
    return out;
  }, [entries, machines, inst, home]);
  if (machines.length === 0 && groups[0]!.nodes.length === 0 && value === null) return null;
  const v = placeValue(value);
  const values = new Set([""]);
  const options = (g: (typeof groups)[number]) =>
    g.nodes.map((n) => {
      const pv = placeValue({ machine: g.machine, folder: n.path });
      values.add(pv);
      return (
        <option key={pv} value={pv} title={n.path}>
          {nodeText(n)}
        </option>
      );
    });
  let body: React.ReactNode;
  if (machines.length === 0) {
    body = (
      <>
        <option value="">All folders</option>
        {options(groups[0]!)}
      </>
    );
  } else {
    body = (
      <>
        <option value="">All machines and folders</option>
        {groups.map((g) => {
          const allOf = placeValue({ machine: g.machine, folder: null });
          values.add(allOf);
          return (
            <optgroup key={g.machine ?? ""} label={g.label}>
              <option value={allOf}>{`All folders${g.machine ? ` on ${g.machine}` : " here"} · ${g.count}`}</option>
              {options(g)}
            </optgroup>
          );
        })}
      </>
    );
  }
  const stale = value !== null && !values.has(v);
  return (
    <label className="flex min-w-0 items-center gap-2 text-sm">
      <span className={muted + " shrink-0"}>{machines.length ? "Machine, folder" : "Folder"}</span>
      <select className="input min-w-0 max-w-full flex-1 py-1 sm:flex-none" value={v} onChange={(e) => onChange(parsePlace(e.target.value))} aria-label="Show decisions of folder" data-folder-menu>
        {body}
        {stale && value && (
          <option value={v}>
            {(value.machine ? `${value.machine}: ` : "") + (value.folder ? folderText(value.folder, value.machine ? null : home) : "all folders")} · none now
          </option>
        )}
      </select>
    </label>
  );
}

const nodeText = (n: FolderNode) => "\u00a0\u00a0".repeat(n.depth) + n.label + (n.project ? " (project)" : "") + ` · ${n.count}`;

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
  const [place, setPlace] = useState<Place | null>(storedPlace);
  const [all, setAll] = useState<DecisionList | null>(null);
  const [list, setList] = useState<DecisionList | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const seq = useRef(0);
  const home = inst?.home ?? "";
  const load = useCallback(async () => {
    const n = ++seq.current;
    setLoading(true);
    try {
      // every decision feeds the menu; the server narrows the list itself (?folder=, ?machine=), except for
      // this server with all its folders, which the server has no query for
      const ask = place !== null && (place.folder !== null || place.machine !== null);
      const [a, f] = await Promise.all([decisionsApi.list(), ask ? decisionsApi.list(place.folder, place.machine) : null]);
      if (n !== seq.current) return;
      setAll(a);
      setList(f ?? narrow(a, place, home));
      setErr(null);
    } catch (e) {
      if (n === seq.current) setErr(errorText(e));
    } finally {
      if (n === seq.current) setLoading(false);
    }
  }, [place, home]);
  // Reload when the shell's poll sees the open count change, or the place changes.
  useEffect(() => void load(), [load, count.open]);
  const pick = (p: Place | null) => {
    storePlace(p);
    setList(null);
    setPlace(p);
  };
  const where = place === null ? null : place.folder !== null ? "in this folder" : place.machine ? `on ${place.machine}` : "on this server";

  return (
    <>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Decisions</h2>
          {list && (
            <p className={muted}>
              {where
                ? `${list.open} waiting ${where} (${all?.open ?? list.open} in all) · ${list.decisions.length} shown`
                : `${list.open === 0 ? "Nothing waits for you." : `${list.open} waiting for you`} · ${list.decisions.length} in all`}
            </p>
          )}
        </div>
        <button className="icon-btn" onClick={() => void load()} title="Refresh now" aria-label="Refresh">
          <RefreshCw size={17} className={loading ? "animate-spin" : ""} />
        </button>
      </div>
      <PlaceMenu all={all} value={place} onChange={pick} />
      <NotifyOffer />
      {!list ? (
        <div className="py-20 text-center text-sm text-slate-500">{err ? `Could not load decisions: ${err}` : "Loading…"}</div>
      ) : (
        <>
          {err && <p className="text-xs text-red-600 dark:text-red-400">Refresh failed: {err}</p>}
          <div className={card + " divide-y divide-slate-100 overflow-hidden dark:divide-slate-800/70"}>
            {list.decisions.length === 0 && (
              <div className="px-3 py-10 text-center text-sm text-slate-500">
                {where ? `No decisions ${where}.` : <>No decisions yet. Scripts and agents post them with <code>panescope decide</code>.</>}
              </div>
            )}
            {list.decisions.map((d) => {
              const url = hrefOf(search, d.id);
              // whose answer it is comes from its scope, whatever the status: an unverified one stays the machine's
              const bot = machineAnswer(d.answer);
              return (
                <a key={d.id} href={url} onClick={(e) => linkClick(e, url)} className="block px-3 py-2.5 hover:bg-slate-50 dark:hover:bg-slate-800/50">
                  <div className="flex items-start gap-2">
                    <Chip status={d.status} />
                    <MachineMark who={bot} />
                    <RiskMark kind={d.kind} />
                    <span className={"min-w-0 flex-1 break-words text-sm " + (d.status === "open" ? "font-semibold" : "")}>{d.question}</span>
                  </div>
                  <p className={muted + " mt-1 break-words"}>
                    <Folder folder={d.folder} machine={d.machine} /> · {d.asked_by.phase} · {d.asked_by.step} · {formatWhen(d.created, now)}
                    {d.status === "answered" && d.answer && ` · answered “${d.answer.label ?? d.answer.option}” by ${bot ? `the machine ${bot}, not you` : d.answer.identity}`}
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

type FlagView = Omit<FlagSummary, "objection"> & { objection: { identity: string; at: string; comment?: string; scope?: "decisions" } | null };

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
        <MachineMark who={machineAnswer(f.objection)} what="objection" />
        <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-sm font-medium">{f.chosen}</span>
      </div>
      <p className="whitespace-pre-wrap break-words text-sm text-slate-700 dark:text-slate-300">{f.why}</p>
      <p className={muted + " break-words"}>
        <Folder folder={f.folder} machine={f.machine} /> · {f.asked_by.phase} · {f.asked_by.step} · {formatWhen(f.created, now)}
        {f.status === "open" && ` · ${expiresText(f.expires, now)}`}
        {f.status === "objected" && f.objection &&
          (machineAnswer(f.objection)
            ? ` · the machine ${machineAnswer(f.objection)} objected ${formatWhen(f.objection.at, now)}, not you`
            : ` · you objected ${formatWhen(f.objection.at, now)}, as ${f.objection.identity}`)}
      </p>
      {f.objection?.comment && <p className="whitespace-pre-wrap break-words rounded bg-rose-50 p-2 text-sm dark:bg-rose-950/40">{f.objection.comment}</p>}
      {f.status === "unverified" && <p className="text-xs text-amber-800 dark:text-amber-200" data-unverified>An objection is on file, but the panel could not confirm it against its audit log, so it does not count.</p>}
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
  const bot = machineAnswer(d.answer); // from the scope, whatever the status
  const confirmed = d.status === "answered";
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
            <MachineMark who={bot} />
            <p className={muted + " min-w-0 flex-1 break-words"}>
              <Folder folder={d.folder} machine={d.machine} /> · {d.asked_by.phase} · {d.asked_by.step} · {formatWhen(d.created, now)}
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
              const border = chosen && !confirmed ? "border-amber-500 dark:border-amber-600" : chosen && bot ? "border-violet-500 dark:border-violet-600" : chosen ? "border-emerald-500 dark:border-emerald-600" : rec ? "border-sky-400 dark:border-sky-700" : "border-slate-200 dark:border-slate-800";
              return (
                <div key={o.key} className={"rounded-md border p-2.5 " + border}>
                  <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                    <span className="min-w-0 break-words font-medium">{o.label}</span>
                    {rec && <span className="rounded bg-sky-600 px-1.5 text-[11px] font-semibold text-white">Recommended</span>}
                    {chosen && confirmed && !bot && <span className="rounded bg-emerald-600 px-1.5 text-[11px] font-semibold text-white">Your answer</span>}
                    {chosen && confirmed && bot && <span className="rounded bg-violet-600 px-1.5 text-[11px] font-semibold text-white">{`${bot}'s answer`}</span>}
                    {chosen && !confirmed && (
                      <span className="rounded bg-amber-500 px-1.5 text-[11px] font-semibold text-white" data-unconfirmed-choice>
                        {bot ? `${bot}'s answer, not confirmed` : "On file, not confirmed"}
                      </span>
                    )}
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

        {d.status === "answered" && d.answer && bot && (
          <section className="rounded-md border border-violet-400 bg-violet-50 p-3 text-sm dark:border-violet-700 dark:bg-violet-950/40" data-machine-answered>
            <p className="flex items-start gap-1.5 font-medium">
              <Bot size={16} className="mt-0.5 shrink-0 text-violet-600" />
              <span className="min-w-0 break-words">
                Answered by the machine {bot}, not by you: {d.answer.label ?? labelOf(d.answer.option)} · {formatWhen(d.answer.at, now)}
              </span>
            </p>
            <p className="mt-1">An agent answered with that machine's decisions certificate; you did not answer this.</p>
            {d.answer.comment && <p className="mt-2 whitespace-pre-wrap break-words">{d.answer.comment}</p>}
          </section>
        )}
        {d.status === "answered" && d.answer && !bot && (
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
                {d.answer
                  ? ` It says: ${d.answer.label ?? labelOf(d.answer.option)}, by ${bot ? `the machine ${bot}, not you` : d.answer.identity}, ${formatWhen(d.answer.at, now)}.`
                  : " The answer file cannot be read."}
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
