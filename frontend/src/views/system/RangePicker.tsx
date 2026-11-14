import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Clock, RotateCcw } from "lucide-react";
import { fromLocalInput, isLive, MIN_ABS, presetOf, PRESETS, rangeLabel, toLocalInput, type PresetKey, type Range } from "./range";

type Props = { range: Range; onChange: (r: Range) => void };

/** Global range picker: presets as rows, custom range behind a hairline, Reset when zoomed. */
export function RangePicker({ range, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const now = Math.floor(Date.now() / 1000);
  const [from, setFrom] = useState(() => toLocalInput(range.abs?.after ?? now - 3600));
  const [to, setTo] = useState(() => toLocalInput(range.abs?.before ?? now));

  useEffect(() => {
    if (!open) return;
    const n = Math.floor(Date.now() / 1000);
    setFrom(toLocalInput(range.abs?.after ?? n - presetOf(range.preset).secs));
    setTo(toLocalInput(range.abs?.before ?? n));
    const onDown = (e: Event) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("pointerdown", onDown, true);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown, true);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const live = isLive(range);
  const a = fromLocalInput(from);
  const b = fromLocalInput(to);
  const customOk = a !== null && b !== null && a >= MIN_ABS && b > a;
  const pick = (k: PresetKey) => {
    onChange({ preset: k, abs: null });
    setOpen(false);
  };

  return (
    <div ref={ref} className="relative flex shrink-0 items-center gap-1">
      <button
        className={
          "inline-flex h-8 items-center gap-1.5 rounded-md border px-2 text-xs font-medium " +
          (live
            ? "border-slate-300 bg-white text-slate-800 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-100"
            : "border-sky-500 bg-sky-50 text-sky-900 dark:bg-sky-950/60 dark:text-sky-100")
        }
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={rangeLabel(range)}
      >
        {live ? (
          <span className={"h-2 w-2 rounded-full " + (range.preset === "15m" ? "animate-pulse bg-emerald-500" : "bg-emerald-500/70")} aria-hidden />
        ) : (
          <Clock size={13} />
        )}
        <span className="max-w-[9.5rem] truncate">{live ? presetOf(range.preset).short : rangeLabel(range)}</span>
        <ChevronDown size={13} className="opacity-60" />
      </button>
      {!live && (
        <button
          className="inline-flex h-8 items-center gap-1 rounded-md px-1.5 text-xs font-medium text-sky-700 hover:bg-sky-50 dark:text-sky-300 dark:hover:bg-sky-950"
          onClick={() => onChange({ preset: range.preset, abs: null })}
          title={`Back to ${presetOf(range.preset).label}`}
        >
          <RotateCcw size={13} /> Reset
        </button>
      )}
      {open && (
        <div role="dialog" aria-label="Time range" className="absolute left-0 top-full z-40 mt-1 w-64 rounded-lg border border-slate-200 bg-white py-1 text-sm shadow-xl dark:border-slate-700 dark:bg-slate-900">
          {PRESETS.map((p) => {
            const on = live && range.preset === p.key;
            return (
              <button
                key={p.key}
                className="flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-slate-100 dark:hover:bg-slate-800"
                onClick={() => pick(p.key)}
              >
                <span className="inline-flex w-4 justify-center">{on && <Check size={16} strokeWidth={3} />}</span>
                <span className={on ? "font-semibold" : ""}>{p.label}</span>
              </button>
            );
          })}
          <div className="mt-1 border-t border-slate-200 px-3 pb-2 pt-2 dark:border-slate-800">
            <div className="mb-1 text-xs font-medium text-slate-500">Custom range</div>
            <label className="mb-1 flex items-center gap-2 text-xs">
              <span className="w-8 text-slate-500">from</span>
              <input type="datetime-local" className="input min-w-0 flex-1 px-1.5 py-1 text-xs sm:text-xs" value={from} onChange={(e) => setFrom(e.target.value)} />
            </label>
            <label className="mb-2 flex items-center gap-2 text-xs">
              <span className="w-8 text-slate-500">to</span>
              <input type="datetime-local" className="input min-w-0 flex-1 px-1.5 py-1 text-xs sm:text-xs" value={to} onChange={(e) => setTo(e.target.value)} />
            </label>
            <button
              className="btn-primary h-8 w-full text-xs"
              disabled={!customOk}
              onClick={() => {
                if (!customOk) return;
                onChange({ preset: range.preset, abs: { after: a!, before: Math.min(b!, Math.floor(Date.now() / 1000)) } });
                setOpen(false);
              }}
            >
              Apply
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
