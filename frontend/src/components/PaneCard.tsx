import { memo, useEffect, useRef, useState } from "react";
import { useSortable } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import {
  EyeOff, GitBranch, GripVertical, Keyboard, Maximize2, Monitor, MoreVertical, Pencil, Pin, PinOff, Skull, SquareTerminal, Trash2,
} from "lucide-react";
import type { Pane } from "../api/types";
import { formatAge, formatBytes, formatCpu, tildify } from "../lib/format";
import { HEIGHT_STEPS, sizeOf, toggleIn, type CardSize, type HeightStep, type Span } from "../state/layout";
import type { PaneRef } from "../state/model";
import { useNow } from "../hooks/useNow";
import { useApp } from "./context";
import { lastText, PreviewTerm } from "./PreviewTerm";
import { StatusChip } from "./StatusChip";
import { QuickInput } from "./QuickInput";
import { Menu, MenuItem, MenuSep } from "./Menu";

const H_LABEL: Record<HeightStep, string> = { 1: "S", 2: "M", 3: "L", 4: "XL" };

function Ago({ ts, offset }: { ts: number | null; offset: number }) {
  const now = useNow();
  if (ts == null) return null;
  const s = now / 1000 + offset - ts;
  return (
    <span className="tabular-nums" title={new Date(ts * 1000).toLocaleString()}>
      {formatAge(s)} ago
    </span>
  );
}

function Placeholder({ paneId, dead }: { paneId: string; dead: boolean }) {
  const text = lastText.get(paneId);
  return (
    <div className="absolute inset-0 overflow-hidden p-2">
      {text ? (
        <pre className="whitespace-pre font-mono text-[9px] leading-[11px] text-slate-500">{text}</pre>
      ) : (
        <div className="flex h-full items-center justify-center text-xs text-slate-500">{dead ? "pane exited" : ""}</div>
      )}
    </div>
  );
}

function Resources({ pane }: { pane: Pane }) {
  const p = pane.proc;
  if (!p) return <span className="text-slate-400">no process</span>;
  return (
    <span className="flex min-w-0 items-center gap-2">
      <span className="truncate font-mono font-medium text-slate-700 dark:text-slate-200" title={p.cmdline}>
        {p.name}
      </span>
      <span className="shrink-0 tabular-nums" title="CPU (% of one core, incl. children)">{formatCpu(p.cpu)}</span>
      <span className="shrink-0 tabular-nums" title="RAM (RSS, incl. children)">{formatBytes(p.rss)}</span>
      {p.gpu_mem != null && p.gpu_mem > 0 && (
        <span className="shrink-0 tabular-nums text-violet-700 dark:text-violet-300" title="GPU memory">
          GPU {formatBytes(p.gpu_mem)}
        </span>
      )}
    </span>
  );
}

type Props = {
  id: string;
  pane: Pane;
  paneRef: PaneRef | undefined;
  pinned: boolean;
  size: CardSize;
  attached: number;
  clockOffset: number;
};

function PaneCardInner({ id, pane, paneRef, pinned, size: savedSize, attached, clockOffset }: Props) {
  const { streams, watcher, visible, updateLayout, openTerminal, openDialog, mode, grid, previewZoom } = useApp();
  const { attributes, listeners, setNodeRef, setActivatorNodeRef, transform, transition, isDragging } = useSortable({ id });
  const bodyRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement | null>(null);
  const [inView, setInView] = useState(false);
  const [qi, setQi] = useState<boolean | null>(null);
  const [draft, setDraft] = useState<CardSize | null>(null);
  const size = draft ?? savedSize;
  const isGrid = mode === "grid";
  const span = isGrid ? Math.min(size.span, grid.cols) : 1;
  const showQi = qi ?? pane.status === "waiting";
  const waiting = pane.status === "waiting";

  useEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    const un = watcher.observe(el, (v) => {
      setInView(v);
      visible.set(id, v);
    });
    return () => {
      un();
      visible.set(id, false);
    };
  }, [id, watcher, visible]);

  const setSize = (s: Partial<CardSize>) =>
    updateLayout((l) => ({ ...l, sizes: { ...l.sizes, [id]: { ...sizeOf(l, id), ...s } } }));

  // Corner drag-resize that snaps to column spans and height steps.
  function onResizeDown(e: React.PointerEvent) {
    e.preventDefault();
    e.stopPropagation();
    const card = cardRef.current;
    const body = bodyRef.current;
    if (!card || !body) return;
    const startX = e.clientX;
    const startY = e.clientY;
    const startW = card.getBoundingClientRect().width;
    const startH = body.getBoundingClientRect().height;
    const target = e.currentTarget as HTMLElement;
    target.setPointerCapture(e.pointerId);
    let cur: CardSize = savedSize;
    const steps = Object.entries(HEIGHT_STEPS).map(([k, v]) => [Number(k) as HeightStep, v] as const);
    const move = (ev: PointerEvent) => {
      const w = startW + (ev.clientX - startX);
      const h = startH + (ev.clientY - startY);
      let sp: Span = cur.span;
      if (isGrid && grid.cols > 1) {
        sp = Math.max(1, Math.min(3, grid.cols, Math.round((w + grid.gap) / (grid.colWidth + grid.gap)))) as Span;
      }
      let best = steps[0]!;
      for (const s of steps) if (Math.abs(s[1] - h) < Math.abs(best[1] - h)) best = s;
      cur = { span: sp, h: best[0] };
      setDraft(cur);
    };
    const up = () => {
      target.removeEventListener("pointermove", move);
      target.removeEventListener("pointerup", up);
      target.removeEventListener("pointercancel", up);
      setDraft(null);
      updateLayout((l) => ({ ...l, sizes: { ...l.sizes, [id]: cur } }));
    };
    target.addEventListener("pointermove", move);
    target.addEventListener("pointerup", up);
    target.addEventListener("pointercancel", up);
  }

  const style: React.CSSProperties = {
    transform: CSS.Translate.toString(transform),
    transition,
    gridColumn: isGrid ? `span ${span} / span ${span}` : undefined,
    zIndex: isDragging ? 20 : undefined,
    opacity: isDragging ? 0.85 : undefined,
  };

  return (
    <div
      ref={(el) => {
        setNodeRef(el);
        cardRef.current = el;
      }}
      style={style}
      className={
        "card group relative flex min-w-0 flex-col rounded-xl border bg-white shadow-sm dark:bg-slate-900 " +
        (waiting
          ? "border-amber-400 ring-2 ring-amber-400/70 dark:border-amber-500 "
          : pane.status === "exited"
            ? "border-red-300/70 opacity-80 dark:border-red-900 "
            : "border-slate-200 dark:border-slate-800 ") +
        (isDragging ? "shadow-2xl" : "")
      }
      data-pane={pane.id}
    >
      <header className={"rounded-t-xl px-2 pb-1.5 pt-1.5 " + (waiting ? "bg-amber-50 dark:bg-amber-950/40" : "")}>
        <div className="flex items-center gap-1.5">
          <button
            ref={setActivatorNodeRef}
            {...attributes}
            {...listeners}
            className="drag-handle -ml-1 inline-flex h-8 w-6 shrink-0 cursor-grab touch-none items-center justify-center rounded text-slate-400 hover:text-slate-600 active:cursor-grabbing dark:hover:text-slate-200"
            aria-label={`Drag ${pane.target}`}
            title="Drag to reorder (long-press on touch)"
          >
            <GripVertical size={16} />
          </button>
          <StatusChip pane={pane} />
          <button
            className="min-w-0 truncate text-left font-mono text-sm font-semibold hover:underline"
            onClick={() => openTerminal(pane.id)}
            title={`${pane.target} (${pane.id}) — open terminal`}
          >
            {pane.target}
          </button>
          {pinned && <Pin size={13} className="shrink-0 text-sky-600 dark:text-sky-400" aria-label="pinned" />}
          <span className="ml-auto shrink-0 text-[11px] text-slate-500">
            <Ago ts={pane.last_output} offset={clockOffset} />
          </span>
          <Menu label={`Actions for ${pane.target}`} button={<MoreVertical size={16} />}>
            {(close) => {
              const act = (fn: () => void) => () => {
                close();
                fn();
              };
              return (
                <>
                  <MenuItem icon={<SquareTerminal size={15} />} onClick={act(() => openTerminal(pane.id))}>
                    Open terminal
                  </MenuItem>
                  <MenuItem icon={<Keyboard size={15} />} onClick={act(() => setQi(!showQi))}>
                    {showQi ? "Hide quick input" : "Quick input"}
                  </MenuItem>
                  <MenuItem
                    icon={pinned ? <PinOff size={15} /> : <Pin size={15} />}
                    onClick={act(() => updateLayout((l) => ({ ...l, pinned: toggleIn(l.pinned, id) })))}
                  >
                    {pinned ? "Unpin" : "Pin to top"}
                  </MenuItem>
                  <MenuItem icon={<EyeOff size={15} />} onClick={act(() => updateLayout((l) => ({ ...l, hidden: [...l.hidden, id] })))}>
                    Hide
                  </MenuItem>
                  <MenuSep />
                  <div className="px-3 py-1.5">
                    {isGrid && grid.cols > 1 && (
                      <div className="mb-1.5 flex items-center gap-1">
                        <span className="w-12 text-xs text-slate-500">Width</span>
                        {([1, 2, 3] as Span[]).filter((s) => s <= grid.cols).map((s) => (
                          <button key={s} className={"size-btn " + (savedSize.span === s ? "size-btn-on" : "")} onClick={() => setSize({ span: s })}>
                            {s}
                          </button>
                        ))}
                      </div>
                    )}
                    <div className="flex items-center gap-1">
                      <span className="w-12 text-xs text-slate-500">Height</span>
                      {([1, 2, 3, 4] as HeightStep[]).map((h) => (
                        <button key={h} className={"size-btn " + (savedSize.h === h ? "size-btn-on" : "")} onClick={() => setSize({ h })}>
                          {H_LABEL[h]}
                        </button>
                      ))}
                    </div>
                  </div>
                  <MenuSep />
                  {paneRef && (
                    <>
                      <MenuItem
                        icon={<Pencil size={15} />}
                        onClick={act(() => openDialog({ kind: "rename", target: "window", id: paneRef.windowId, name: paneRef.windowName }))}
                      >
                        Rename window
                      </MenuItem>
                      <MenuItem
                        icon={<Pencil size={15} />}
                        onClick={act(() => openDialog({ kind: "rename", target: "session", id: paneRef.sessionId, name: paneRef.sessionName }))}
                      >
                        Rename session
                      </MenuItem>
                      <MenuSep />
                      <MenuItem danger icon={<Trash2 size={15} />} onClick={act(() => openDialog({ kind: "kill", target: "pane", id: pane.id, label: pane.target }))}>
                        Kill pane…
                      </MenuItem>
                      <MenuItem
                        danger
                        icon={<Trash2 size={15} />}
                        onClick={act(() =>
                          openDialog({ kind: "kill", target: "window", id: paneRef.windowId, label: `${paneRef.sessionName}:${pane.window_index} (${paneRef.windowName})` }),
                        )}
                      >
                        Kill window…
                      </MenuItem>
                      <MenuItem
                        danger
                        icon={<Skull size={15} />}
                        onClick={act(() =>
                          openDialog({ kind: "kill", target: "session", id: paneRef.sessionId, label: paneRef.sessionName, confirmName: paneRef.sessionName }),
                        )}
                      >
                        Kill session…
                      </MenuItem>
                    </>
                  )}
                </>
              );
            }}
          </Menu>
        </div>
        <div className="mt-0.5 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 pl-5 text-xs text-slate-500 dark:text-slate-400">
          <span className="flex min-w-0 items-center gap-1" title={tildify(pane.cwd)}>
            <span className="truncate font-medium text-slate-600 dark:text-slate-300">{pane.project?.name ?? tildify(pane.cwd)}</span>
            {pane.branch && (
              <span className="flex min-w-0 items-center gap-0.5">
                <GitBranch size={11} className="shrink-0" />
                <span className="max-w-[10rem] truncate font-mono">{pane.branch}</span>
              </span>
            )}
          </span>
          <Resources pane={pane} />
          {attached > 0 && (
            <span className="flex items-center gap-0.5" title="user clients attached to this session">
              <Monitor size={11} /> {attached}
            </span>
          )}
        </div>
        {pane.status_detail && (
          <div className={"mt-0.5 truncate pl-5 text-xs " + (waiting ? "font-semibold text-amber-800 dark:text-amber-300" : "text-slate-500")}>
            {pane.status_detail}
          </div>
        )}
      </header>
      <div
        ref={bodyRef}
        role="button"
        tabIndex={0}
        aria-label={`Open terminal for ${pane.target}`}
        onClick={() => openTerminal(pane.id)}
        onKeyDown={(e) => {
          if (e.key === "Enter") openTerminal(pane.id);
        }}
        className="preview relative cursor-pointer overflow-hidden bg-[#0b0f14] transition-[height] duration-150"
        style={{ height: HEIGHT_STEPS[size.h] }}
      >
        {inView ? (
          <PreviewTerm key={`${pane.width}x${pane.height}`} paneId={pane.id} cols={pane.width} rows={pane.height} streams={streams} zoom={previewZoom} />
        ) : (
          <Placeholder paneId={pane.id} dead={pane.dead} />
        )}
        <span className="pointer-events-none absolute right-1.5 top-1.5 rounded bg-black/50 px-1 text-[10px] text-slate-300 opacity-0 transition group-hover:opacity-100">
          <Maximize2 size={10} className="mr-0.5 inline" />
          {pane.width}×{pane.height}
        </span>
      </div>
      {showQi && (
        <div className="border-t border-slate-200 p-2 dark:border-slate-800">
          <QuickInput paneId={pane.id} />
        </div>
      )}
      <div
        onPointerDown={onResizeDown}
        className="resize-handle absolute bottom-0 right-0 z-10 h-6 w-6 cursor-nwse-resize touch-none"
        title="Drag to resize (snaps)"
        aria-hidden="true"
      >
        <svg viewBox="0 0 12 12" className="absolute bottom-1 right-1 h-3 w-3 text-slate-400 opacity-60 group-hover:opacity-100">
          <path d="M11 4 L4 11 M11 8 L8 11" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
      </div>
      {draft && (
        <div className="pointer-events-none absolute bottom-2 right-8 rounded bg-sky-600 px-1.5 py-0.5 text-[11px] font-semibold text-white">
          {isGrid && grid.cols > 1 ? `${draft.span} col · ` : ""}
          {H_LABEL[draft.h]}
        </div>
      )}
    </div>
  );
}

export const PaneCard = memo(PaneCardInner);
