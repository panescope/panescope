import { Eye, LayoutGrid, List, Plus, X, ZoomIn, ZoomOut } from "lucide-react";
import { STATUSES, type PaneStatus } from "../api/types";
import { previewZoom, type Layout, type PreviewMode } from "../state/layout";
import { STATUS_STYLE } from "./StatusChip";
import { Menu } from "./Menu";

// Sessions-view controls (the original header), rendered by SessionsView into the
// shell's header slots: icon actions in the top row (in the toolbar row on
// phones), status/session filters in the toolbar row. The theme toggle moved to
// the shell (App.tsx) because every view has it.

type ActionProps = {
  layout: Layout;
  hidden: { id: string; label: string }[];
  updateLayout: (fn: (l: Layout) => Layout) => void;
  onNewSession: () => void;
  /** Why a new session can only be refused now (the machine shown is offline, …); null: it can be made. */
  refused?: string | null;
};

type FilterProps = {
  counts: Record<string, number>;
  total: number;
  layout: Layout;
  sessions: string[];
  updateLayout: (fn: (l: Layout) => Layout) => void;
};
const PREVIEW_LABEL: Record<PreviewMode, string> = {
  auto: "Previews: auto (zoomed on phones)",
  whole: "Previews: whole pane",
  zoom: "Previews: zoomed to a readable font",
};

export function SessionsActions({ layout, hidden, updateLayout, onNewSession, refused = null }: ActionProps) {
  const zoomed = previewZoom(layout.preview, typeof window !== "undefined" ? window.innerWidth : 1024);
  return (
        <div className="flex shrink-0 items-center gap-0.5">
          {hidden.length > 0 && (
            <Menu
              label={`Hidden panes (${hidden.length})`}
              button={
                <span className="inline-flex items-center gap-1 text-xs">
                  <Eye size={15} />
                  {hidden.length}
                </span>
              }
            >
              {(close) => (
                <div className="max-h-[60vh] overflow-y-auto">
                  <div className="px-3 py-1.5 text-xs font-semibold text-slate-500">Hidden ({hidden.length})</div>
                  {hidden.map((h) => (
                    <button
                      key={h.id}
                      className="flex w-full items-center justify-between gap-3 px-3 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800"
                      onClick={() => updateLayout((l) => ({ ...l, hidden: l.hidden.filter((x) => x !== h.id) }))}
                    >
                      <span className="font-mono text-sm">{h.label}</span>
                      <span className="text-xs text-sky-600 dark:text-sky-400">show</span>
                    </button>
                  ))}
                  <button
                    className="w-full border-t border-slate-200 px-3 py-2 text-left text-sm text-sky-700 hover:bg-slate-100 dark:border-slate-800 dark:text-sky-400 dark:hover:bg-slate-800"
                    onClick={() => {
                      updateLayout((l) => ({ ...l, hidden: [] }));
                      close();
                    }}
                  >
                    Show all
                  </button>
                </div>
              )}
            </Menu>
          )}
          <button
            className="icon-btn"
            onClick={() => updateLayout((l) => ({ ...l, mode: l.mode === "grid" ? "list" : "grid" }))}
            title={layout.mode === "grid" ? "Switch to list" : "Switch to grid"}
            aria-label={layout.mode === "grid" ? "Switch to list" : "Switch to grid"}
          >
            {layout.mode === "grid" ? <List size={18} /> : <LayoutGrid size={18} />}
          </button>
          <button
            className="icon-btn"
            // Toggle against what is shown now; the explicit choice then sticks on this device.
            onClick={() => updateLayout((l) => ({ ...l, preview: zoomed ? "whole" : "zoom" }))}
            title={`${PREVIEW_LABEL[layout.preview]} — click to switch`}
            aria-label={PREVIEW_LABEL[layout.preview]}
            aria-pressed={zoomed}
          >
            {zoomed ? <ZoomOut size={18} /> : <ZoomIn size={18} />}
          </button>
          <button className="btn-primary ml-1 h-9 px-2.5 sm:px-3" onClick={onNewSession} disabled={!!refused} title={refused ?? "New tmux session"} aria-label="New session">
            <Plus size={16} />
            <span className="hidden sm:inline">New session</span>
          </button>
        </div>
  );
}

export function SessionsFilters({ counts, total, layout, sessions, updateLayout }: FilterProps) {
  const toggleStatus = (s: PaneStatus) =>
    updateLayout((l) => ({
      ...l,
      statusFilter: l.statusFilter.includes(s) ? l.statusFilter.filter((x) => x !== s) : [...l.statusFilter, s],
    }));
  const filtered = layout.statusFilter.length > 0 || !!layout.sessionFilter;
  return (
      <div className="no-scrollbar flex min-w-0 flex-1 items-center gap-1.5 overflow-x-auto py-1">
        <span className="shrink-0 text-xs text-slate-500">{total} panes</span>
        {STATUSES.filter((s) => counts[s]).map((s) => {
          const on = layout.statusFilter.includes(s);
          const st = STATUS_STYLE[s];
          return (
            <button
              key={s}
              onClick={() => toggleStatus(s)}
              aria-pressed={on}
              title={on ? `Showing only ${s} — click to remove filter` : `Show only ${s}`}
              className={
                "shrink-0 rounded-full px-2 py-0.5 text-xs " +
                (s === "waiting" ? "bg-amber-400 font-bold text-amber-950 " : st.cls.replace(/animate-\S+|ring-\S+/g, "") + " ") +
                (on ? "outline outline-2 outline-offset-1 outline-sky-500" : filtered ? "opacity-60" : "")
              }
            >
              {counts[s]} {s}
            </button>
          );
        })}
        {sessions.length > 1 && (
          <select
            className="ml-1 shrink-0 rounded-md border border-slate-300 bg-transparent px-1.5 py-0.5 text-xs dark:border-slate-700"
            value={layout.sessionFilter ?? ""}
            onChange={(e) => updateLayout((l) => ({ ...l, sessionFilter: e.target.value || null }))}
            aria-label="Filter by session"
          >
            <option value="">all sessions</option>
            {sessions.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        )}
        {filtered && (
          <button
            className="inline-flex shrink-0 items-center gap-0.5 rounded px-1.5 py-0.5 text-xs text-sky-700 hover:bg-sky-50 dark:text-sky-400 dark:hover:bg-sky-950"
            onClick={() => updateLayout((l) => ({ ...l, statusFilter: [], sessionFilter: null }))}
          >
            <X size={12} /> clear filters
          </button>
        )}
      </div>
  );
}
