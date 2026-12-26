// A hub's page of all its machines: one card each, the hub first. The numbers are what each machine told the
// hub (GET /api/machines/summary); a machine that does not answer shows its state and no numbers. Every name
// and text from a machine is a React text node, and links are built from the machine's checked name.
import { useCallback, useEffect, useRef, useState } from "react";
import { BellOff, BellRing, RefreshCw } from "lucide-react";
import { errorText } from "../../api/client";
import { machineHref } from "../../api/machines";
import { overviewApi, type Summary, type SummaryRow } from "../../api/overview";
import { useTabVisible, useTicker } from "../../hooks/useTabVisible";
import { stickyQuery, useSearch, VIEW_PATH, type View } from "../../router";
import { useShell } from "../../shell";
import { MUTE_CHOICES, muteUntilText, type MuteDuration } from "../../state/alarms";
import { alarmsText, cardState, cpuText, diskShare, diskText, gpusText, gpuText, headline, memoryText, nextPoll, refusesText, sessionsText, share, type Tone } from "../../state/overview";

const MAX_GPUS = 8;
const MAX_DISKS = 3;
const muted = "text-xs text-slate-500 dark:text-slate-400";

type Got = { rows: SummaryRow[]; at: number };

/** The cards, asked again every 10 s while the tab is visible (every 2 s while a machine is being asked). */
function useSummaries(): { got: Got | null; error: string | null; refresh: () => Promise<void> } {
  const [got, setGot] = useState<Got | null>(null);
  const [error, setError] = useState<string | null>(null);
  const visible = useTabVisible();
  const seq = useRef(0);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const last = useRef<SummaryRow[] | null>(null);
  const live = useRef(false); // open and visible: a mute that ends after that must not start the polls again
  const refresh = useCallback(async () => {
    if (!live.current) return;
    const n = ++seq.current;
    clearTimeout(timer.current);
    try {
      const rows = await overviewApi.summary();
      if (n !== seq.current) return;
      last.current = rows;
      setGot({ rows, at: Date.now() / 1000 });
      setError(null);
    } catch (e) {
      if (n !== seq.current) return;
      setError(errorText(e));
    }
    timer.current = setTimeout(() => void refresh(), nextPoll(last.current));
  }, []);
  useEffect(() => {
    if (!visible) return;
    live.current = true;
    void refresh();
    return () => {
      live.current = false;
      seq.current++;
      clearTimeout(timer.current);
    };
  }, [visible, refresh]);
  return { got, error, refresh };
}

export default function MachinesView() {
  const { health } = useShell();
  const { got, error, refresh } = useSummaries();
  const now = useTicker(5_000);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    document.title = "Machines · Panescope";
    return () => {
      document.title = "Panescope";
    };
  }, []);
  const held = got ? Math.max(0, now - got.at) : 0;
  const again = () => {
    setBusy(true);
    void refresh().finally(() => setBusy(false));
  };
  return (
    <main className={"mx-auto max-w-[1920px] space-y-3 px-3 py-3 sm:px-4 " + (health.state === "unreachable" ? "opacity-40 grayscale" : "")}>
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">Machines</h2>
          {got && <p className={muted}>{headline(got.rows, held)}</p>}
        </div>
        <button className="icon-btn" onClick={again} title="Refresh now" aria-label="Refresh">
          <RefreshCw size={17} className={busy ? "animate-spin" : ""} />
        </button>
      </div>
      {error && got && <p className="text-xs text-red-600 dark:text-red-400" role="alert">Refresh failed: {error}</p>}
      {!got ? (
        <div className="py-20 text-center text-sm text-slate-500">{error ? `Could not load the machines: ${error}` : "Loading…"}</div>
      ) : (
        <div className="grid grid-cols-1 items-start gap-3 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
          {got.rows.map((r) => (
            <MachineCard key={(r.self ? "" : "/") + r.name} r={r} held={held} now={now} onChanged={refresh} />
          ))}
        </div>
      )}
      {got && got.rows.length === 1 && (
        <p className="text-sm text-slate-500">
          No other machine has joined this hub yet. <code>panescope hub invite NAME</code> on this machine prints the command that joins one.
        </p>
      )}
    </main>
  );
}

const PILL: Record<Tone, string> = {
  ok: "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200",
  wait: "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300",
  warn: "bg-amber-100 text-amber-900 dark:bg-amber-900/50 dark:text-amber-200",
  bad: "bg-red-100 text-red-800 dark:bg-red-900/50 dark:text-red-200",
};
const TEXT: Record<Tone, string> = { ok: "", wait: "text-slate-500 dark:text-slate-400", warn: "font-medium text-amber-700 dark:text-amber-300", bad: "font-semibold text-red-700 dark:text-red-300" };

export function MachineCard({ r, held, now, onChanged }: { r: SummaryRow; held: number; now: number; onChanged: () => Promise<void> }) {
  const search = stickyQuery(useSearch());
  const c = cardState(r, held, now);
  const href = (v: View) => machineHref({ ...r, base: "", online: true, update_needed: false }, VIEW_PATH[v]) + search;
  const link = (v: View, text: string) => (
    <a className="text-sky-700 hover:underline dark:text-sky-400" href={href(v)}>
      {text}
    </a>
  );
  const s = c.summary;
  return (
    <article
      className={"space-y-2.5 rounded-lg border bg-white p-3 dark:bg-slate-900 " + (c.trouble ? "border-red-400 dark:border-red-700" : "border-slate-200 dark:border-slate-800")}
      data-card={r.name}
      data-state={r.state}
    >
      <div className="flex items-center gap-2">
        <h3 className="min-w-0 truncate font-mono text-base font-semibold" title={r.name}>
          {c.open ? (
            <a className="hover:underline" href={href("system")}>
              {r.name}
            </a>
          ) : (
            r.name
          )}
        </h3>
        {r.self && <span className={muted + " shrink-0"}>this hub</span>}
        <span className={"ml-auto shrink-0 rounded px-1.5 py-0.5 text-[11px] font-semibold " + PILL[c.tone]}>{c.label}</span>
      </div>
      {c.detail && <p className="break-words text-sm text-slate-600 dark:text-slate-400">{c.detail}</p>}
      {s && <Numbers s={s} />}
      {c.open && (
        <p className="flex flex-wrap gap-x-3 gap-y-1 border-t border-slate-100 pt-2 text-sm dark:border-slate-800">
          {!s?.refuses.includes("sessions") && link("sessions", "Sessions")}
          {link("system", "System")}
          {link("storage", "Storage")}
          {link("projects", "Projects")}
        </p>
      )}
      {r.mute !== undefined && <MuteControl r={r} mute={r.mute} onChanged={onChanged} />}
    </article>
  );
}

function Bar({ p }: { p: number | null }) {
  if (p === null) return null;
  return (
    <span className="mt-1 block h-1.5 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-700" aria-hidden>
      <span className={"block h-full rounded-full " + (p >= 95 ? "bg-red-500" : p >= 85 ? "bg-amber-500" : "bg-sky-500")} style={{ width: `${p}%` }} />
    </span>
  );
}

/** One line of a card: what it is, its value, a bar when it is a share. */
function Line({ label, children, bar = null, tone = "ok" }: { label: string; children: React.ReactNode; bar?: number | null; tone?: Tone }) {
  return (
    <div className="flex gap-2 text-sm">
      <dt className="w-[5.5rem] shrink-0 text-slate-500 dark:text-slate-400">{label}</dt>
      <dd className={"min-w-0 flex-1 break-words " + TEXT[tone]}>
        {children}
        <Bar p={bar} />
      </dd>
    </div>
  );
}

/** A GPU's or a disk's own row: its name cut to one line, its numbers whole (below it when both do not fit). */
function Item({ name, text, bar, short = false }: { name: string; text: string; bar: number | null; short?: boolean }) {
  return (
    <div className="mt-1.5 text-xs">
      <div className="flex flex-wrap gap-x-2">
        <span className={"flex-1 truncate font-mono " + (short ? "min-w-[1.5rem]" : "min-w-[6rem]")} title={name}>
          {name}
        </span>
        <span className="tabular-nums text-slate-600 dark:text-slate-300">{text}</span>
      </div>
      <Bar p={bar} />
    </div>
  );
}

// Rows are keyed by their place: were two GPUs or disks named alike, keys made of the names would leave old rows behind.
function Numbers({ s }: { s: Summary }) {
  const gpus = s.gpus ?? [];
  const oneName = gpus.every((g) => g.name === gpus[0]!.name);
  const disks = s.disks?.fullest ?? [];
  const alarms = alarmsText(s.alarms);
  const refuses = refusesText(s.refuses);
  return (
    <dl className="space-y-2">
      <Line label="Processor" bar={s.cpu?.percent ?? null}>
        {cpuText(s.cpu)}
      </Line>
      <Line label="Memory" bar={s.memory && share(s.memory.used, s.memory.total)}>
        {memoryText(s.memory)}
      </Line>
      <Line label="GPUs" tone={gpus.length ? "ok" : "wait"}>
        {gpusText(s.gpus)}
        {gpus.slice(0, MAX_GPUS).map((g, i) => (
          <Item key={i} short={oneName} name={oneName ? `#${g.index}` : `#${g.index} ${g.name}`} text={gpuText(g)} bar={share(g.mem_used, g.mem_total)} />
        ))}
        {gpus.length > MAX_GPUS && <span className={muted}>and {gpus.length - MAX_GPUS} more</span>}
      </Line>
      <Line label="Disks">
        {!s.disks ? "cannot be read now" : s.disks.count > MAX_DISKS ? `${s.disks.count}, the fullest:` : s.disks.count || "none"}
        {disks.slice(0, MAX_DISKS).map((d, i) => (
          <Item key={i} name={d.mount} text={diskText(d, s.ts)} bar={diskShare(d)} />
        ))}
        {!!s.disks?.silent.length && (
          <span className="mt-1 block text-xs text-amber-700 dark:text-amber-300" data-silent>
            Does not answer: <bdi className="break-all font-mono">{s.disks.silent.slice(0, 5).join(", ")}</bdi>
            {s.disks.silent.length > 5 && ` and ${s.disks.silent.length - 5} more`}
          </span>
        )}
      </Line>
      <Line label="Alarms" tone={alarms.tone}>
        {alarms.text}
      </Line>
      <Line label="Sessions" tone={s.sessions == null ? "wait" : "ok"}>
        {sessionsText(s)}
      </Line>
      {refuses && (
        <Line label="Refuses" tone="wait">
          {refuses}
        </Line>
      )}
    </dl>
  );
}

const SMALL_BTN = "inline-flex shrink-0 items-center gap-1 rounded border border-slate-300 px-1.5 py-0.5 text-xs hover:bg-slate-100 disabled:opacity-50 dark:border-slate-600 dark:hover:bg-slate-800";

/** Phone pushes about this machine, off for a while; only on a hub that offers it (api/overview.ts). */
function MuteControl({ r, mute, onChanged }: { r: SummaryRow; mute: { until: number | null } | null; onChanged: () => Promise<void> }) {
  const [choosing, setChoosing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const act = async (call: () => Promise<unknown>) => {
    setBusy(true);
    setErr(null);
    try {
      await call();
      setChoosing(false);
      await onChanged();
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  };
  const set = (d: MuteDuration) => act(() => overviewApi.mute(r, d));
  return (
    <div className="space-y-1.5 text-xs" data-mute={mute ? "on" : "off"}>
      <div className="flex flex-wrap items-center gap-2">
        {mute ? (
          <>
            <span className="text-slate-500 dark:text-slate-400">Phone pushes muted {muteUntilText(mute.until)}</span>
            <button className={SMALL_BTN} disabled={busy} onClick={() => void act(() => overviewApi.unmute(r))}>
              <BellRing size={12} /> Unmute
            </button>
          </>
        ) : (
          <button className={SMALL_BTN} disabled={busy} onClick={() => setChoosing(!choosing)} aria-expanded={choosing} title="No phone push about this machine; its card still shows the trouble">
            <BellOff size={12} /> Mute phone pushes
          </button>
        )}
      </div>
      {!mute && choosing && (
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Mute for">
          {MUTE_CHOICES.map((c) => (
            <button key={c.label} className={SMALL_BTN} disabled={busy} onClick={() => void set(c.duration)}>
              {c.label}
            </button>
          ))}
        </div>
      )}
      {err && (
        <p className="text-red-600 dark:text-red-400" role="alert">
          Not changed: {err}
        </p>
      )}
    </div>
  );
}
