import { Bell, CircleDashed, CircleOff, Loader2, Moon, Play } from "lucide-react";
import type { Pane, PaneStatus } from "../api/types";

export const STATUS_STYLE: Record<PaneStatus, { cls: string; label: string }> = {
  waiting: { cls: "bg-amber-400 text-amber-950 ring-2 ring-amber-500/60 font-bold animate-wait-pulse", label: "waiting" },
  working: { cls: "bg-sky-100 text-sky-800 dark:bg-sky-900/50 dark:text-sky-200", label: "working" },
  running: { cls: "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300", label: "running" },
  idle: { cls: "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300", label: "idle" },
  exited: { cls: "bg-red-100 text-red-800 dark:bg-red-950/60 dark:text-red-300", label: "exited" },
  unknown: { cls: "bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400 border border-dashed border-slate-400/60", label: "unknown" },
};

function Icon({ status }: { status: PaneStatus }) {
  const p = { size: 12, strokeWidth: 2.5, "aria-hidden": true } as const;
  switch (status) {
    case "waiting":
      return <Bell {...p} />;
    case "working":
      return <Loader2 {...p} className="animate-spin" />;
    case "running":
      return <Play {...p} />;
    case "idle":
      return <Moon {...p} />;
    case "exited":
      return <CircleOff {...p} />;
    default:
      return <CircleDashed {...p} />;
  }
}

export function StatusChip({ pane, compact }: { pane: Pick<Pane, "status" | "status_detail">; compact?: boolean }) {
  const st = STATUS_STYLE[pane.status] ?? STATUS_STYLE.unknown;
  const tip = pane.status_detail ? `${st.label}: ${pane.status_detail}` : st.label;
  return (
    <span
      title={tip}
      className={"inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] uppercase leading-4 tracking-wide " + st.cls}
    >
      <Icon status={pane.status} />
      {(!compact || pane.status === "waiting") && st.label}
    </span>
  );
}
