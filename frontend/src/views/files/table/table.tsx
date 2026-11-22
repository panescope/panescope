// The table view of a CSV or TSV file (and, later, of an Excel sheet): parsed and sorted in a
// worker (client.ts), each column in its own colour, in pages of 100, 500 or 1 000 rows, with
// the header row and the row numbers fixed while the table scrolls. The frame (FileViewer)
// holds the delimiter and header choices, so the text view colours the same columns.
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { AlertTriangle, ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight } from "lucide-react";
import { filesApi, fileErrorText } from "../../../api/files";
import { storageGet, storageSet } from "../../../lib/storage";
import { CannotShowPanel, Info } from "../CannotShow";
import { TABLE_MAX } from "../filesModel";
import { tableClient, type TableClient } from "./client";
import { columnColour, DELIMS, delimLabel, type Delim, type Page, type Shape, type Sort } from "./tableModel";

// For the text view's colours (rainbow.ts gets them from here, so the model stays in this chunk).
export { COLUMN_COLOURS, detectDelimiter, fieldSpans } from "./tableModel";

export const PAGE_SIZES = [100, 500, 1000] as const;
const PAGE_KEY = "panescope.files.tablepage";
const fmt = (n: number) => n.toLocaleString("en-US");

type Props = {
  rel: string;
  /** The file's text when the text route gave it; null: the table reads the bytes itself. */
  text: string | null;
  size: number | null;
  dark: boolean;
  download: ReactNode;
  delim: Delim | null;
  header: boolean;
  fallback: Delim;
  onConfig: (c: { delim: Delim | null; header: boolean }) => void;
  onDetected: (d: Delim) => void;
  /** Shown above the table: why the text view is off. */
  note?: string | null;
};

type State = { s: "loading" } | { s: "error"; text: string } | { s: "too-large" } | { s: "ready"; gen: number };

export default function TableViewer({ rel, text, size, dark, download, delim, header, fallback, onConfig, onDetected, note }: Props) {
  const client = useRef<TableClient | null>(null);
  const [st, setSt] = useState<State>({ s: "loading" });
  const [shape, setShape] = useState<Shape | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [offset, setOffset] = useState(0);
  const [size_, setSize] = useState<number>(() => {
    const v = Number(storageGet(PAGE_KEY));
    return (PAGE_SIZES as readonly number[]).includes(v) ? v : 100;
  });
  const [sort, setSort] = useState<Sort>(null);
  const [goto, setGoto] = useState("");
  const [gotoMsg, setGotoMsg] = useState<string | null>(null);
  const [mark, setMark] = useState<number | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const loads = useRef(0);
  const detected = useRef(onDetected);
  detected.current = onDetected;

  useEffect(() => {
    const c = tableClient();
    client.current = c;
    return () => {
      c.close();
      client.current = null;
    };
  }, []);

  // The source: the text the frame read, or the bytes through /download.
  useEffect(() => {
    const c = client.current!;
    let stop = false;
    const ctl = new AbortController();
    setSt({ s: "loading" });
    setShape(null);
    setPage(null);
    if (text === null && size != null && size > TABLE_MAX) {
      setSt({ s: "too-large" });
      return;
    }
    const src = text !== null ? Promise.resolve({ text }) : filesApi.bytes(rel, ctl.signal).then((bytes) => ({ bytes }));
    src
      .then((s) => c.ask({ t: "load", ...s }))
      .then(
        () => !stop && setSt({ s: "ready", gen: ++loads.current }),
        (e) => !stop && setSt({ s: "error", text: fileErrorText(e) }),
      );
    return () => {
      stop = true;
      ctl.abort();
    };
  }, [rel, text, size]);

  const gen = st.s === "ready" ? st.gen : 0;
  useEffect(() => {
    if (!gen) return;
    let stop = false;
    client.current!.ask({ t: "configure", config: { delim, header, fallback } }).then(
      (sh) => {
        if (stop) return;
        setShape(sh);
        setOffset(0);
        setMark(null);
        setSort((s) => (s && s.col < sh.width ? s : null));
        detected.current(sh.detected);
      },
      (e) => !stop && setSt({ s: "error", text: String((e as Error).message ?? e) }),
    );
    return () => {
      stop = true;
    };
  }, [gen, delim, header, fallback]);

  useEffect(() => {
    if (!shape) return;
    let stop = false;
    client.current!.ask({ t: "page", offset, limit: size_, sort }).then(
      (p) => !stop && setPage(p),
      (e) => !stop && setSt({ s: "error", text: String((e as Error).message ?? e) }),
    );
    return () => {
      stop = true;
    };
  }, [shape, offset, size_, sort]);

  // A new page starts at its top; "go to row" scrolls its row into view.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el || !page) return;
    const row = mark != null ? el.querySelector<HTMLElement>(`tr[data-row="${mark}"]`) : null;
    if (row) {
      const head = el.querySelector("thead")?.getBoundingClientRect().height ?? 0;
      el.scrollTop = Math.max(0, row.offsetTop - head - 8);
    } else el.scrollTop = 0;
  }, [page, mark]);

  if (st.s === "too-large") return <CannotShowPanel c={{ why: "too-large", limit: TABLE_MAX, size }} download={download} />;
  if (st.s === "error") return <Info title="Cannot read this table" text={st.text} tone="bad" />;
  if (st.s === "loading" || !shape || !page) return <p className="p-4 text-sm text-slate-500">Reading the table…</p>;

  const total = page.total;
  const last = Math.max(0, Math.floor((total - 1) / size_) * size_);
  const names = Array.from({ length: shape.width }, (_, i) => shape.header?.[i] ?? `Column ${i + 1}`);
  const cycle = (col: number) => {
    setMark(null);
    setOffset(0);
    setSort((s) => (!s || s.col !== col ? { col, dir: "asc" } : s.dir === "asc" ? { col, dir: "desc" } : null));
  };
  const go = async (e: FormEvent) => {
    e.preventDefault();
    const num = Number(goto.trim());
    const pos = await client.current!.ask({ t: "find", num, sort });
    if (pos < 0) {
      setGotoMsg(total ? `Rows are numbered 1 to ${fmt(total)}.` : "There are no rows.");
      return;
    }
    setGotoMsg(null);
    setMark(num);
    setOffset(Math.floor(pos / size_) * size_);
  };

  const ctl = "h-8 rounded-md border border-slate-300 bg-white px-1.5 text-xs dark:border-slate-700 dark:bg-slate-900";
  return (
    <div className="flex h-full min-h-0 flex-col" data-viewer="table" data-rows={total} data-cols={shape.width} data-delim={shape.delim}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-slate-200 px-2 py-1.5 text-xs dark:border-slate-800">
        <label className="inline-flex items-center gap-1">
          <span className="text-slate-500 dark:text-slate-400">Delimiter</span>
          <select className={ctl} value={delim ?? "auto"} onChange={(e) => onConfig({ delim: e.target.value === "auto" ? null : (e.target.value as Delim), header })} aria-label="Delimiter">
            <option value="auto">Auto ({delimLabel(shape.detected)})</option>
            {DELIMS.map((d) => (
              <option key={d.label} value={d.d}>
                {d.label}
              </option>
            ))}
          </select>
        </label>
        <label className="inline-flex items-center gap-1.5">
          <input type="checkbox" checked={header} onChange={(e) => onConfig({ delim, header: e.target.checked })} />
          First row is the header
        </label>
        <span className="text-slate-500 dark:text-slate-400" data-table-count>
          {fmt(total)} {total === 1 ? "row" : "rows"} · {fmt(shape.width)} {shape.width === 1 ? "column" : "columns"}
        </span>
        {note && <span className="text-slate-500 dark:text-slate-400">{note}</span>}
        {shape.unclosed && (
          <span className="inline-flex items-center gap-1 text-amber-700 dark:text-amber-300">
            <AlertTriangle size={13} /> A quote is never closed: the rest of the file is one field.
          </span>
        )}
      </div>

      {total === 0 && !shape.header ? (
        <Info title="Empty table" text="This file has no rows." />
      ) : (
        <div ref={scroller} className="min-h-0 flex-1 overflow-auto">
          <table className="border-separate border-spacing-0 font-mono text-xs">
            <thead>
              <tr>
                <th className="sticky left-0 top-0 z-20 border-b border-r border-slate-200 bg-slate-50 px-2 py-1 text-right font-normal text-slate-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400">#</th>
                {names.map((nm, i) => (
                  <th
                    key={i}
                    className="sticky top-0 z-10 border-b border-r border-slate-200 bg-slate-50 p-0 text-left dark:border-slate-700 dark:bg-slate-800"
                    aria-sort={sort?.col === i ? (sort.dir === "asc" ? "ascending" : "descending") : "none"}
                  >
                    <button className="flex w-full max-w-[20rem] items-center gap-1 px-2 py-1 font-semibold" style={{ color: columnColour(i, dark) }} onClick={() => cycle(i)} title={`Sort by ${nm}`}>
                      <span className="truncate">{nm}</span>
                      {sort?.col === i ? sort.dir === "asc" ? <ArrowUp size={12} className="shrink-0" /> : <ArrowDown size={12} className="shrink-0" /> : <ArrowUpDown size={12} className="shrink-0 opacity-40" />}
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {page.rows.map((r, k) => {
                const num = page.nums[k]!;
                const hit = num === mark;
                return (
                  <tr key={num} data-row={num} className={hit ? "outline outline-2 -outline-offset-2 outline-amber-500" : ""}>
                    <td className={"sticky left-0 z-[5] border-b border-r border-slate-200 px-2 py-0.5 text-right dark:border-slate-700 " + (hit ? "bg-amber-100 text-slate-800 dark:bg-amber-900 dark:text-amber-100" : "bg-slate-50 text-slate-500 dark:bg-slate-800 dark:text-slate-400")}>{fmt(num)}</td>
                    {names.map((_, i) => {
                      const v = r[i];
                      if (v === undefined) return <td key={i} className="border-b border-r border-slate-200 bg-slate-50/60 dark:border-slate-800 dark:bg-slate-800/40" title="No value in this row" />;
                      const shown = /[\r\n]/.test(v) ? v.replace(/\r\n|\r|\n/g, " ↵ ") : v;
                      return (
                        <td key={i} className="max-w-[20rem] truncate whitespace-pre border-b border-r border-slate-200 px-2 py-0.5 dark:border-slate-800" style={{ color: columnColour(i, dark) }} title={shown !== v || v.length > 40 ? v : undefined}>
                          {shown}
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
          {total === 0 && <p className="p-4 text-sm text-slate-500">No rows below the header.</p>}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-slate-200 px-2 py-1.5 text-xs dark:border-slate-800">
        <div className="inline-flex items-center gap-1">
          <button className="icon-btn h-8 w-8" onClick={() => (setMark(null), setOffset(Math.max(0, offset - size_)))} disabled={offset === 0} aria-label="Previous page">
            <ChevronLeft size={16} />
          </button>
          <span data-table-range>{total ? `${fmt(offset + 1)}–${fmt(Math.min(total, offset + size_))} of ${fmt(total)}` : "0 of 0"}</span>
          <button className="icon-btn h-8 w-8" onClick={() => (setMark(null), setOffset(Math.min(last, offset + size_)))} disabled={offset >= last} aria-label="Next page">
            <ChevronRight size={16} />
          </button>
        </div>
        <label className="inline-flex items-center gap-1">
          <select
            className={ctl}
            value={size_}
            onChange={(e) => {
              const n = Number(e.target.value);
              setSize(n);
              storageSet(PAGE_KEY, String(n));
              setMark(null);
              setOffset(Math.floor(offset / n) * n);
            }}
            aria-label="Rows per page"
          >
            {PAGE_SIZES.map((n) => (
              <option key={n} value={n}>
                {fmt(n)}
              </option>
            ))}
          </select>
          <span className="text-slate-500 dark:text-slate-400">per page</span>
        </label>
        <form className="inline-flex items-center gap-1" onSubmit={(e) => void go(e)}>
          <input className={ctl + " w-24"} inputMode="numeric" value={goto} onChange={(e) => setGoto(e.target.value)} placeholder="Row number" aria-label="Go to row" />
          <button className="btn h-8 px-2 text-xs" type="submit">
            Go
          </button>
        </form>
        {gotoMsg && <span className="text-amber-700 dark:text-amber-300" role="status">{gotoMsg}</span>}
      </div>
    </div>
  );
}
