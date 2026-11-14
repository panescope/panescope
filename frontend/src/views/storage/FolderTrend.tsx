// Size trend of the viewed folder (D45: dir_sizes, depth ≤ 4 and ≥ 128 MiB).
import type { TrendPoint } from "../../api/storage";
import { formatBytes } from "../../lib/format";
import { Sparkline } from "../system/Sparkline";
import { formatDelta } from "./storageModel";

const dateText = (ts: number) => new Date(ts * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });

export function FolderTrend({ points, loading, error }: { points: TrendPoint[] | null; loading: boolean; error: string | null }) {
  const pts = points ?? [];
  if (error) return <p className="text-xs text-red-600 dark:text-red-400">Trend: {error}</p>;
  if (pts.length < 2) {
    return (
      <p className="text-xs text-slate-500 dark:text-slate-400">
        {loading && !points ? "Loading trend…" : "No size history for this folder (only folders ≥ 128 MiB, up to 4 levels below the mount, are tracked)."}
      </p>
    );
  }
  const first = pts[0]!;
  const last = pts[pts.length - 1]!;
  const d = formatDelta(last.size - first.size);
  return (
    <div className="min-w-0">
      <div className="mb-0.5 flex items-baseline gap-2 text-[11px] text-slate-500 dark:text-slate-400">
        <span>Size since {dateText(first.ts)}</span>
        <span className="ml-auto tabular-nums">
          {formatBytes(first.size)} → <b className="font-medium text-slate-700 dark:text-slate-200">{formatBytes(last.size)}</b>
          {d && d.tone !== "flat" && <span className={d.tone === "up" ? " text-amber-700 dark:text-amber-400" : " text-emerald-700 dark:text-emerald-400"}> ({d.text})</span>}
        </span>
      </div>
      <Sparkline values={pts.map((p) => p.size)} width={600} height={36} color={0} fluid fit />
    </div>
  );
}
