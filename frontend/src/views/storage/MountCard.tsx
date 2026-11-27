// One card per mount (D46): used/total bar split into scanned · docker ·
// unaccounted · reserved · free, 30-day Netdata usage sparkline, last scan or
// live progress, Rescan / Cancel.
import { useRef } from "react";
import { CircleAlert, LoaderCircle, Pause, RefreshCw, Unplug, X } from "lucide-react";
import type { Mount, SlowRound } from "../../api/storage";
import { formatAge, formatBytes } from "../../lib/format";
import { useShell } from "../../shell";
import { PALETTE, staleText } from "../system/chartModel";
import { Sparkline } from "../system/Sparkline";
import { formatCount, formatDuration, isActive, mountNotice, mountSegments, roundText, scanRate, SEGMENT_LABEL, sizesAgeText, slowPhase, type Notice, type SegmentKey } from "./storageModel";
import type { Spark } from "./useStorage";

const NOTICE_TONE: Record<Notice["tone"], string> = {
  bad: "bg-red-50 text-red-800 dark:bg-red-950/50 dark:text-red-200",
  info: "bg-sky-50 text-sky-900 dark:bg-sky-950/50 dark:text-sky-200",
  muted: "bg-slate-100 text-slate-600 dark:bg-slate-800/70 dark:text-slate-300",
};

function NoticeBox({ n }: { n: Notice }) {
  const Icon = n.tone === "muted" ? Unplug : CircleAlert;
  return (
    <div className={"mt-2 flex items-start gap-2 rounded-md px-2 py-1.5 text-xs " + NOTICE_TONE[n.tone]} role={n.tone === "bad" ? "status" : undefined}>
      <Icon size={14} className="mt-px shrink-0" />
      <span className="min-w-0">
        <b className="font-semibold">{n.title}</b>
        {n.text && <span className="block opacity-90">{n.text}</span>}
      </span>
    </div>
  );
}

/** A marked drive's partial scan: what the lane does now, level, folders read and left, gave up. */
function RoundLine({ r, state, now }: { r: SlowRound; state: string; now: number }) {
  const reading = state === "reading" || state === "joining";
  const phase = slowPhase(state);
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-x-2 text-slate-700 dark:text-slate-200">
        {reading ? <LoaderCircle size={13} className="shrink-0 animate-spin text-sky-600 dark:text-sky-400" /> : <Pause size={13} className="shrink-0 text-slate-500" />}
        <span className="font-medium">Partial scan</span>
        {phase && <span className={state === "not answering" ? "text-red-700 dark:text-red-300" : "text-slate-500 dark:text-slate-400"}>{phase}</span>}
        <span className="tabular-nums text-slate-500 dark:text-slate-400">{formatDuration(now - r.started)}</span>
      </div>
      <div className={"mt-0.5 tabular-nums " + (r.gave_up ? "text-amber-700 dark:text-amber-400" : "")}>{roundText(r)}</div>
    </div>
  );
}

/** Segment colours: palette blue for what the scan saw, violet for docker, amber for the gap. */
export function segmentColor(key: SegmentKey, dark: boolean): string {
  const pal = dark ? PALETTE.dark : PALETTE.light;
  switch (key) {
    case "scanned":
      return pal[0];
    case "docker":
      return pal[6];
    case "unaccounted":
      return pal[3];
    case "unscanned":
      return dark ? "#64748b" : "#94a3b8";
    case "reserved":
      return dark ? "#334155" : "#cbd5e1";
    case "free":
      return "transparent";
  }
}

export function SegmentBar({ m, dark, height = 10 }: { m: Pick<Mount, "df" | "last_ok" | "mount">; dark: boolean; height?: number }) {
  const seg = mountSegments(m);
  if (!seg) return null;
  return (
    <div
      className="flex w-full overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800"
      style={{ height }}
      role="meter"
      aria-valuenow={Math.round(seg.pct)}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-label={`${m.mount} used ${Math.round(seg.pct)}%`}
    >
      {seg.segments
        .filter((s) => s.key !== "free")
        .map((s) => (
          <div
            key={s.key}
            title={`${SEGMENT_LABEL[s.key]} ${formatBytes(s.bytes)}`}
            className="h-full border-r border-white/60 last:border-r-0 dark:border-slate-950/60"
            style={{ width: `${s.frac * 100}%`, background: segmentColor(s.key, dark), minWidth: s.frac > 0.002 ? 2 : 0 }}
          />
        ))}
    </div>
  );
}

function Legend({ m, dark }: { m: Mount; dark: boolean }) {
  const seg = mountSegments(m);
  if (!seg) return null;
  return (
    <div className="flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-slate-500 dark:text-slate-400">
      {seg.segments.map((s) => (
        <span key={s.key} className="inline-flex items-center gap-1 whitespace-nowrap">
          <span
            className={"inline-block h-2 w-2 rounded-sm " + (s.key === "free" ? "border border-slate-300 dark:border-slate-600" : "")}
            style={{ background: segmentColor(s.key, dark) }}
          />
          {SEGMENT_LABEL[s.key]} <b className="font-medium tabular-nums text-slate-700 dark:text-slate-200">{formatBytes(s.bytes)}</b>
        </span>
      ))}
    </div>
  );
}

type Props = {
  m: Mount;
  selected: boolean;
  compact: boolean;
  spark: Spark | undefined;
  now: number;
  busy: boolean;
  onSelect: () => void;
  onRescan: () => void;
  onCancel: () => void;
};

/** Drop Netdata's leading nulls (history shorter than 30 d) and label the real span. */
export function trimSpark(values: (number | null)[] | undefined, days = 30): { values: (number | null)[]; label: string } | null {
  if (!values) return null;
  const i = values.findIndex((v) => v != null);
  if (i < 0) return null;
  const rest = values.slice(i);
  const span = (rest.length / values.length) * days;
  const label = span >= 1.5 ? `${Math.round(span)} d` : `${Math.max(1, Math.round(span * 24))} h`;
  return { values: rest, label };
}

export function MountCard({ m, selected, compact, spark: rawSpark, now, busy, onSelect, onRescan, onCancel }: Props) {
  const sp = trimSpark(rawSpark?.values);
  const spark = sp?.values;
  // the line stays (it is history), its label says when the numbers stopped
  const sparkStale = staleText(rawSpark, now);
  const sparkLabel = sparkStale ?? sp?.label;
  const notice = mountNotice(m, now);
  const marked = m.schedule === "slow";
  const age = sizesAgeText(m, now);
  const { dark, narrow } = useShell();
  const seg = mountSegments(m);
  const s = m.scan;
  const active = isActive(s);
  // files/s between two polls of a running scan
  const prev = useRef<{ files: number; at: number } | null>(null);
  const last = useRef<{ files: number; at: number } | null>(null);
  let rate: number | null = null;
  if (s.state === "running") {
    if (!last.current || last.current.files !== s.files) {
      prev.current = last.current;
      last.current = { files: s.files, at: now };
    }
    rate = scanRate({ files: s.files, at: last.current.at, started: s.started }, prev.current);
  } else {
    prev.current = last.current = null;
  }
  const absent = !m.present;
  const lastScan = m.last;
  const pctTone = seg && seg.pct >= 95 ? "text-red-600 dark:text-red-400" : seg && seg.pct >= 90 ? "text-amber-700 dark:text-amber-400" : "";

  return (
    <div
      className={
        "min-w-0 rounded-lg border bg-white p-2.5 dark:bg-slate-900 " +
        (selected ? "border-sky-500 ring-1 ring-sky-500/40 dark:border-sky-500" : "border-slate-200 dark:border-slate-800")
      }
    >
      <div className="flex min-w-0 items-start gap-2">
        <button className="min-w-0 flex-1 text-left" onClick={onSelect} aria-pressed={selected} title={`Browse ${m.mount}`}>
          <div className="flex min-w-0 items-baseline gap-1.5">
            <span className="truncate font-mono text-sm font-semibold">{m.mount}</span>
            {m.schedule !== "daily" && (
              <span className="shrink-0 rounded bg-slate-100 px-1 text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400" title={marked ? "Marked as slow: scanned in small parts, the panel never waits for it" : undefined}>
                {m.schedule}
              </span>
            )}
            {seg && <span className={"ml-auto shrink-0 text-sm font-semibold tabular-nums " + pctTone}>{Math.round(seg.pct)}%</span>}
          </div>
          <div className="mt-0.5 truncate text-xs tabular-nums text-slate-500 dark:text-slate-400">
            {seg ? (
              <>
                {formatBytes(seg.used)} of {formatBytes(seg.total)} · <span className="text-slate-700 dark:text-slate-200">{formatBytes(m.df!.free)} free</span>
                {age && !narrow && <> · {age}</>}
              </>
            ) : absent ? (
              "not mounted"
            ) : (
              "no size info"
            )}
          </div>
          {age && narrow && seg && <div className="text-[11px] text-slate-500 dark:text-slate-400">sizes {age}</div>}
        </button>
        {!compact && !narrow && spark && spark.some((v) => v != null) && (
          <div className="w-20 shrink-0 pt-0.5" title={`Used space, last ${sp?.label ?? "30 d"} (Netdata)${sparkStale ? `: ${sparkStale}` : ""}`}>
            <Sparkline values={spark} width={80} height={28} color={0} fit />
            <div className={"text-right text-[10px] leading-none " + (sparkStale ? "leading-tight text-amber-700 dark:text-amber-400" : "text-slate-400")}>{sparkLabel}</div>
          </div>
        )}
        {active ? (
          <button className="btn h-8 shrink-0 px-2 text-xs" onClick={onCancel} disabled={busy} title={`Cancel the ${s.state} scan of ${m.mount}`}>
            <X size={14} /> Cancel
          </button>
        ) : (
          <button
            className="btn h-8 shrink-0 px-2 text-xs"
            onClick={onRescan}
            disabled={busy || absent}
            title={absent ? `${m.mount} is not attached` : `Rescan ${m.mount} now`}
            aria-label={`Rescan ${m.mount}`}
          >
            <RefreshCw size={14} className={busy ? "animate-spin" : ""} />
            <span className={compact ? "sr-only" : ""}>Rescan</span>
          </button>
        )}
      </div>

      {absent && marked ? null : absent ? (
        <div className="mt-2 flex items-center gap-2 rounded-md bg-slate-100 px-2 py-1.5 text-xs text-slate-600 dark:bg-slate-800/70 dark:text-slate-300">
          <Unplug size={14} className="shrink-0" />
          <span className="min-w-0">
            <b className="font-semibold">HDD not attached</b>
            {lastScan?.status === "skipped" && <span className="text-slate-500 dark:text-slate-400"> · weekly scan skipped {formatAge(now - lastScan.started)} ago</span>}
          </span>
        </div>
      ) : (
        <div className="mt-2">
          <SegmentBar m={m} dark={dark} />
        </div>
      )}
      {notice && <NoticeBox n={notice} />}
      {!compact && !absent && (
        <div className="mt-1.5">
          <Legend m={m} dark={dark} />
        </div>
      )}
      {!compact && narrow && spark && spark.some((v) => v != null) && (
        <div className="mt-1.5 flex items-center gap-2" title={`Used space, last ${sp?.label ?? "30 d"} (Netdata)`}>
          <span className={"shrink-0 text-[10px] " + (sparkStale ? "text-amber-700 dark:text-amber-400" : "text-slate-400")}>{sparkStale ?? `used, ${sp?.label}`}</span>
          <div className="min-w-0 flex-1">
            <Sparkline values={spark} width={300} height={22} color={0} fluid fit />
          </div>
        </div>
      )}

      <div className="mt-1.5 min-w-0 text-xs text-slate-500 dark:text-slate-400">
        {marked && m.slow?.round ? (
          <RoundLine r={m.slow.round} state={m.slow.state} now={now} />
        ) : s.state === "running" ? (
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-x-2 text-slate-700 dark:text-slate-200">
              <LoaderCircle size={13} className="shrink-0 animate-spin text-sky-600 dark:text-sky-400" />
              <span className="font-medium">Scanning</span>
              <span className="tabular-nums">{formatCount(s.files)} files</span>
              <span className="tabular-nums">{formatBytes(s.bytes)}</span>
              {rate != null && <span className="tabular-nums">{formatCount(rate)}/s</span>}
              <span className="tabular-nums text-slate-500 dark:text-slate-400">{formatDuration(now - s.started)}</span>
            </div>
            {/* RTL trick: the end of a long path stays visible, the ellipsis eats its start. */}
            <div className="mt-0.5 overflow-hidden text-ellipsis whitespace-nowrap font-mono text-[11px]" style={{ direction: "rtl", textAlign: "left" }} title={s.path}>
              <bdi>{s.path}</bdi>
            </div>
          </div>
        ) : s.state === "queued" ? (
          <span className="inline-flex items-center gap-1.5 text-slate-700 dark:text-slate-200">
            <span className="h-2 w-2 rounded-full bg-sky-500" aria-hidden /> Queued{s.position > 0 ? ` (#${s.position})` : ""}
            {s.by !== "schedule" && <span className="text-slate-500 dark:text-slate-400">· by {s.by}</span>}
          </span>
        ) : (
          <LastScanLine m={m} now={now} compact={compact} />
        )}
      </div>
    </div>
  );
}

function LastScanLine({ m, now, compact }: { m: Mount; now: number; compact: boolean }) {
  const ok = m.last_ok;
  const last = m.last;
  const failed = last && last.status !== "ok" && last.status !== "skipped" && last.id !== ok?.id;
  if (!ok && !last) return <span>Not scanned yet</span>;
  return (
    <div className="flex min-w-0 flex-wrap gap-x-2">
      {ok ? (
        <span className="whitespace-nowrap">
          Scanned {formatAge(now - (ok.finished ?? ok.started))} ago
          {!compact && ok.wall_s != null && <> · took {formatDuration(ok.wall_s)}</>}
          {!compact && ok.files != null && <> · {formatCount(ok.files)} files</>}
        </span>
      ) : (
        <span>No successful scan</span>
      )}
      {!compact && ok?.denied ? <span className="whitespace-nowrap text-amber-700 dark:text-amber-400">{formatCount(ok.denied)} {ok.denied === 1 ? "dir" : "dirs"} no access</span> : null}
      {!compact && ok?.reason ? <span className="whitespace-nowrap text-amber-700 dark:text-amber-400">{ok.reason}</span> : null}
      {!compact && m.slow?.next_round && m.slow.next_round > now ? <span className="whitespace-nowrap">next scan in {formatAge(m.slow.next_round - now)}</span> : null}
      {failed && (
        <span className={"min-w-0 " + (last.status === "failed" ? "text-red-600 dark:text-red-400" : "text-slate-600 dark:text-slate-300")}>
          last {last.status} {formatAge(now - last.started)} ago{last.reason && !compact ? `: ${last.reason}` : ""}
        </span>
      )}
    </div>
  );
}
