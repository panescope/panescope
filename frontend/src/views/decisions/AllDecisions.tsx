// A hub's Decisions page: the open decisions, risks and flags of all its machines in one list. Each names the
// machine that stores it (the hub knows that) and is read and answered there; ids are made by each machine,
// so an entry is always named by its machine and its id. A machine whose entries are not here is named.
import { useEffect, useState } from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";
import { page } from "../../api/address";
import { machineHref, seenText } from "../../api/machines";
import type { AllDecisions, DecisionsRow, OpenEntry } from "../../api/overview";
import { Said } from "../../components/Said";
import { useTabVisible, useTicker } from "../../hooks/useTabVisible";
import { linkClick, stickyQuery, useSearch, VIEW_PATH, withQuery } from "../../router";
import { countAll, formatWhen, refreshDecisions, rowOfEntry, settled, useDecisionCount } from "../../state/decisions";
import { card, FlagCard, Folder, muted, NotifyOffer, RiskMark, type Target } from "./parts";

const POLL_MS = 10_000;

export const targetOf = (e: OpenEntry): Target => ({ machine: e.self ? null : e.stored_on, name: e.stored_on, answerable: e.answerable });

const entryHref = (search: string, e: OpenEntry) => page("/decisions") + withQuery(stickyQuery(search), { on: e.self ? null : e.stored_on, id: e.id });

/** Why a machine's entries are not in the list, or null when they are. */
export function missingText(m: DecisionsRow, now = Date.now() / 1000): string | null {
  switch (m.state) {
    case "ok":
      return null;
    case "asking":
      return "being asked now";
    case "offline":
      return `offline, ${seenText(m.last_seen, now)}`;
    case "no-answer":
      return "it did not answer in time";
    case "bad-answer":
      return m.self ? "its own decisions cannot be read" : "the hub could not accept its answer";
    case "update-needed":
      return `it needs an update (runs ${m.version ?? "an unknown version"}, the hub ${m.hub_version})`;
    case "update":
      return `it runs ${m.version ?? "an older version"}, which does not send its list yet; open its own page`;
    default:
      return "its state is not known";
  }
}

/** On a card kept only for the text in it (`mergeAll`); null while its machine answers or is being asked. */
function awayText(all: AllDecisions, e: OpenEntry, now: number): string | null {
  const m = rowOfEntry(all, e);
  const why = !m || m.state === "asking" ? null : missingText(m, now);
  return why && `${e.stored_on} is not answering now: ${why}. What you typed stays here and is not sent yet.`;
}

/** The two lists a hub has: everyone's open entries, or the hub's own with the answered ones. */
export function Scope({ search, only, hub }: { search: string; only: boolean; hub: string }) {
  const tab = (on: boolean, own: boolean, text: string) => {
    const url = page("/decisions") + withQuery(stickyQuery(search), { only: own ? "hub" : null });
    return (
      <a
        href={url}
        onClick={(e) => linkClick(e, url)}
        aria-current={on ? "true" : undefined}
        className={"rounded-md px-2.5 py-1 text-sm " + (on ? "bg-white font-medium shadow-sm dark:bg-slate-950" : "text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100")}
      >
        {text}
      </a>
    );
  };
  return (
    <nav className="inline-flex max-w-full flex-wrap gap-0.5 rounded-lg bg-slate-200/70 p-0.5 dark:bg-slate-800/70" aria-label="Which decisions">
      {tab(!only, false, "Open everywhere")}
      {tab(only, true, `All on ${hub}`)}
    </nav>
  );
}

function Missing({ all, now }: { all: AllDecisions; now: number }) {
  const search = stickyQuery(useSearch());
  const gaps = all.machines.map((m) => ({ m, why: missingText(m, now) })).filter((g) => g.why !== null);
  const cut = all.machines.filter((m) => m.state === "ok" && m.more > 0);
  if (gaps.length === 0 && cut.length === 0) return null;
  const waiting = gaps.every((g) => g.m.state === "asking") && cut.length === 0;
  return (
    <div
      className={"rounded-lg border px-3 py-2 text-sm " + (waiting ? "border-slate-200 text-slate-500 dark:border-slate-800" : "border-amber-300 bg-amber-50 text-amber-950 dark:border-amber-900/70 dark:bg-amber-950/30 dark:text-amber-100")}
      role="status"
      data-missing-machines
    >
      <p className="font-medium">{waiting ? "Still asking:" : "This list is not complete:"}</p>
      <ul className="mt-0.5 space-y-0.5">
        {gaps.map(({ m, why }) => (
          <li key={(m.self ? "" : "/") + m.name} className="break-words" data-missing-machine={m.name}>
            <span className="font-mono">{m.name}</span>: {why}
          </li>
        ))}
        {cut.map((m) => (
          <li key={"more/" + (m.self ? "" : "/") + m.name} className="break-words" data-more={m.name}>
            <span className="font-mono">{m.name}</span>: {m.more} more open there.{" "}
            <a className="underline underline-offset-2" href={machineHref({ ...m, base: "", online: true, update_needed: false }, VIEW_PATH.decisions) + (m.self ? withQuery(search, { only: "hub" }) : search)}>
              See all of them
            </a>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function AllDecisionsList() {
  const search = useSearch();
  const { all, error } = useDecisionCount();
  const now = useTicker(60_000) * 1000;
  const visible = useTabVisible();
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  // The header's count asks every 30 s; this page more often.
  useEffect(() => {
    if (!visible) return;
    void refreshDecisions();
    const t = setInterval(() => void refreshDecisions(), POLL_MS);
    return () => clearInterval(t);
  }, [visible]);
  const refresh = () => {
    setBusy(true);
    void refreshDecisions().finally(() => setBusy(false));
  };
  const questions = (all?.entries ?? []).flatMap((e) => (e.kind === "flag" ? [] : [e]));
  const flags = (all?.entries ?? []).flatMap((e) => (e.kind === "flag" ? [e] : []));
  const waiting = all ? countAll(all) : 0;
  const complete = !!all && all.machines.every((m) => m.state === "ok" && m.more === 0);
  return (
    <>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Decisions of all machines</h2>
          {all && <p className={muted}>{waiting === 0 ? (complete ? "Nothing waits for you." : "Nothing waits on the machines that answered.") : `${waiting} waiting for you`}</p>}
        </div>
        <button className="icon-btn" onClick={refresh} title="Refresh now" aria-label="Refresh">
          <RefreshCw size={17} className={busy ? "animate-spin" : ""} />
        </button>
      </div>
      <NotifyOffer />
      {error && (
        <p className="flex items-start gap-1.5 text-sm text-red-600 dark:text-red-400" role="alert">
          <AlertTriangle size={16} className="mt-0.5 shrink-0" />
          {all ? `Refresh failed, so this list may be old: ${error}` : `Could not load decisions: ${error}`}
        </p>
      )}
      {note && <p className="text-sm text-emerald-700 dark:text-emerald-300" role="status">{note}</p>}
      {!all && !error && <div className="py-20 text-center text-sm text-slate-500">Loading…</div>}
      {all && (
        <>
          <Missing all={all} now={now / 1000} />
          {questions.length > 0 && (
            <div className={card + " divide-y divide-slate-100 overflow-hidden dark:divide-slate-800/70"}>
              {questions.map((e) => {
                const url = entryHref(search, e);
                return (
                  <a key={e.key} href={url} onClick={(ev) => linkClick(ev, url)} className="block px-3 py-2.5 hover:bg-slate-50 dark:hover:bg-slate-800/50" data-entry={e.key}>
                    <div className="flex items-start gap-2">
                      <RiskMark kind={e.kind} />
                      <span className="min-w-0 flex-1 break-words text-sm font-semibold">{e.question}</span>
                    </div>
                    <p className={muted + " mt-1 break-words"}>
                      <Folder folder={e.folder} machine={e.posted_by} target={targetOf(e)} /> · <Said>{e.asked_by.phase}</Said> · <Said>{e.asked_by.step}</Said> · {formatWhen(e.created, now)}
                      {!e.answerable && " · cannot be answered through the hub"}
                    </p>
                  </a>
                );
              })}
            </div>
          )}
          {flags.length > 0 && (
            <section className="pt-2" data-flags>
              <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
                Flags <span className={muted + " font-normal normal-case tracking-normal"}>· {flags.length} open</span>
              </h2>
              <p className={muted + " mt-1"}>What agents chose on their own. Each is accepted after 15 days unless you object.</p>
              <div className="mt-2 space-y-2">
                {flags.map((e) => (
                  <FlagCard
                    key={e.key}
                    f={{ ...e, machine: e.posted_by, status: "open", objection: null }}
                    now={now}
                    target={targetOf(e)}
                    away={awayText(all, e, now / 1000)}
                    onChange={(next) => {
                      if (!next) return void refreshDecisions();
                      setNote(`Your objection is stored on ${e.stored_on}.`);
                      settled(e.self ? null : e.stored_on, e.id);
                    }}
                  />
                ))}
              </div>
            </section>
          )}
        </>
      )}
    </>
  );
}
