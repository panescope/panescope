// The table view of a CSV or TSV file, or of an Excel sheet (sheet/): parsed, sorted, filtered
// and searched in a worker (client.ts), each column in its own colour, in pages of 100, 500 or
// 1 000 rows, with the header row and the row numbers fixed while the table scrolls. Per column:
// a filter, statistics on demand, hiding; one search over all columns; a cell can be selected
// and copied. A file over 64 MiB is read in part (its first 64 MiB), with a notice. The frame
// (FileViewer) holds the delimiter and header choices, so the text view colours the same columns.
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent, type MouseEvent, type ReactNode } from "react";
import { AlertTriangle, ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight, Columns3, Copy, ListFilter, Plus, Search, Sigma, X } from "lucide-react";
import { filesApi, fileErrorText } from "../../../api/files";
import { formatBytes } from "../../../lib/format";
import { storageGet, storageSet } from "../../../lib/storage";
import { CannotShowPanel, Info } from "../CannotShow";
import { TABLE_MAX, type CannotShow } from "../filesModel";
import { tableClient, type TableClient } from "./client";
import { columnColour, DELIMS, delimLabel, FILTER_OPS, needsValue, perPage, type Delim, type Filter, type FilterOp, type Page, type Shape, type Sort, type Stats, type View } from "./tableModel";

// For the text view's colours (rainbow.ts gets them from here, so the model stays in this chunk).
export { COLUMN_COLOURS, detectDelimiter, fieldSpans, respan } from "./tableModel";
// For the sheet viewer (sheet/), whose own chunk stays small.
export { workerClient } from "./client";

export const PAGE_SIZES = [100, 500, 1000] as const;
const PAGE_KEY = "panescope.files.tablepage";
const fmt = (n: number) => n.toLocaleString("en-US");
const fmtNum = (x: number) => (x === 0 || Math.abs(x) >= 1e-3 ? x.toLocaleString("en-US", { maximumFractionDigits: 4 }) : x.toPrecision(4));

/** Put text on the clipboard; the old way when the browser refuses the new one. */
async function copyText(t: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(t);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = t;
    ta.style.cssText = "position:fixed;opacity:0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand?.("copy") ?? false;
    ta.remove();
    return ok;
  }
}

type Props = {
  rel: string;
  /** The file's text when the text route gave it; null: the table reads the bytes itself. */
  text: string | null;
  dark: boolean;
  download: ReactNode;
  delim: Delim | null;
  header: boolean;
  fallback: Delim;
  onConfig: (c: { delim: Delim | null; header: boolean }) => void;
  onDetected: (d: Delim) => void;
  /** Shown above the table: why the text view is off. */
  note?: string | null;
  /** The file is not text: the frame hides its view switch. */
  onFail?: () => void;
  /** An Excel sheet instead of a CSV: the sheet worker holding the workbook (its owner closes it) and which sheet. */
  sheet?: { client: TableClient; index: number };
};

type State = { s: "loading" } | { s: "error"; text: string } | { s: "cannot"; c: CannotShow } | { s: "ready"; gen: number };
type Query = { filters: Filter[]; search: string };
/** `long`: the page carries the cell shortened; copy asks the worker for all of it. */
type Sel = { num: number; col: number; value: string; long: boolean };

export default function TableViewer({ rel, text, dark, download, delim, header, fallback, onConfig, onDetected, note, onFail, sheet }: Props) {
  const client = useRef<TableClient | null>(null);
  const [st, setSt] = useState<State>({ s: "loading" });
  const [partOf, setPartOf] = useState<number | null>(null); // the whole size, when only its start is read
  const [wide, setWide] = useState<number | null>(null); // a sheet's width, when only its first columns are held
  const book = sheet?.client ?? null;
  const sheetNo = sheet?.index ?? -1;
  const [shape, setShape] = useState<Shape | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [offset, setOffset] = useState(0);
  const [size_, setSize] = useState<number>(() => {
    const v = Number(storageGet(PAGE_KEY));
    return (PAGE_SIZES as readonly number[]).includes(v) ? v : 100;
  });
  const [sort, setSort] = useState<Sort>(null);
  const [filters, setFilters] = useState<Filter[]>([]);
  const [search, setSearch] = useState("");
  const [q, setQ] = useState<Query>({ filters: [], search: "" });
  const [panel, setPanel] = useState<"filters" | "columns" | null>(null);
  const [hidden, setHidden] = useState<ReadonlySet<number>>(new Set());
  const [statsCol, setStatsCol] = useState<number | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);
  const [sel, setSel] = useState<Sel | null>(null);
  const [copied, setCopied] = useState<"ok" | "failed" | null>(null);
  const [goto, setGoto] = useState("");
  const [gotoMsg, setGotoMsg] = useState<string | null>(null);
  const [mark, setMark] = useState<number | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const loads = useRef(0);
  const detected = useRef(onDetected);
  detected.current = onDetected;
  const failed = useRef(onFail);
  failed.current = onFail;

  useEffect(() => {
    if (book) {
      client.current = book;
      return;
    }
    const c = tableClient();
    client.current = c;
    return () => {
      c.close();
      client.current = null;
    };
  }, [book]);

  // The source: the text the frame read, the bytes through /download (the first 64 MiB), or a sheet.
  useEffect(() => {
    const c = client.current!;
    let stop = false;
    const ctl = new AbortController();
    setSt({ s: "loading" });
    setShape(null);
    setPage(null);
    setPartOf(null);
    setWide(null);
    const loaded = book
      ? c.ask({ t: "sheet", index: sheetNo })
      : (text !== null
          ? Promise.resolve({ text })
          : filesApi.head(rel, TABLE_MAX, ctl.signal).then(({ bytes, total }) => {
              const partial = total > bytes.byteLength;
              if (!stop) setPartOf(partial ? total : null);
              return { bytes, partial };
            })
        ).then((s) => c.ask({ t: "load", ...s }));
    loaded.then(
      (r) => {
        if (stop) return;
        if (r.binary || r.broken) {
          setSt({ s: "cannot", c: { why: r.broken ? "broken-file" : "binary" } });
          failed.current?.();
        } else {
          setWide(r.wide ?? null);
          setSt({ s: "ready", gen: ++loads.current });
        }
      },
      (e) => !stop && setSt({ s: "error", text: fileErrorText(e) }),
    );
    return () => {
      stop = true;
      ctl.abort();
    };
  }, [rel, text, book, sheetNo]);

  const gen = st.s === "ready" ? st.gen : 0;
  useEffect(() => {
    if (!gen) return;
    let stop = false;
    client.current!.ask({ t: "configure", config: { delim, header, fallback } }).then(
      (sh) => {
        if (stop) return;
        const w = sh.width;
        setShape(sh);
        setOffset(0);
        setMark(null);
        setSel(null);
        setSort((s) => (s && s.col < w ? s : null));
        setFilters((fs) => (fs.every((f) => f.col < w) ? fs : fs.filter((f) => f.col < w)));
        setHidden((h) => ([...h].every((c) => c < w) ? h : new Set([...h].filter((c) => c < w))));
        setStatsCol((c) => (c !== null && c < w ? c : null));
        detected.current(sh.detected);
      },
      (e) => !stop && setSt({ s: "error", text: String((e as Error).message ?? e) }),
    );
    return () => {
      stop = true;
    };
  }, [gen, delim, header, fallback]);

  // Filters and the search reach the worker a moment after the last change.
  useEffect(() => {
    const t = setTimeout(() => {
      const next = { filters, search };
      setQ((prev) => (JSON.stringify(prev) === JSON.stringify(next) ? prev : next));
    }, 250);
    return () => clearTimeout(t);
  }, [filters, search]);
  const view = useMemo<View>(() => ({ sort, filters: q.filters, search: q.search }), [sort, q]);
  const firstQ = useRef(true);
  useEffect(() => {
    if (firstQ.current) {
      firstQ.current = false;
      return;
    }
    setOffset(0);
    setMark(null);
  }, [q]);

  useEffect(() => {
    if (!shape) return;
    let stop = false;
    client.current!.ask({ t: "page", offset, limit: size_, view }).then(
      (p) => !stop && setPage(p),
      (e) => !stop && setSt({ s: "error", text: String((e as Error).message ?? e) }),
    );
    return () => {
      stop = true;
    };
  }, [shape, offset, size_, view]);

  useEffect(() => {
    if (!shape || statsCol === null) return;
    let stop = false;
    client.current!.ask({ t: "stats", col: statsCol, view }).then(
      (s) => !stop && setStats(s),
      () => undefined,
    );
    return () => {
      stop = true;
    };
  }, [shape, statsCol, view]);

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

  useEffect(() => {
    if (!copied) return;
    const t = setTimeout(() => setCopied(null), 1500);
    return () => clearTimeout(t);
  }, [copied]);

  const width = shape?.width ?? 0;
  const names = useMemo(() => Array.from({ length: width }, (_, i) => shape?.header?.[i] ?? `Column ${i + 1}`), [shape, width]);
  const cols = useMemo(() => names.map((_, i) => i).filter((i) => !hidden.has(i)), [names, hidden]);

  // The rows of the page; drawn again only when the page, the columns or the marked row change
  // (a selected cell is marked by a style rule, so selecting does not redraw 1 000 rows).
  const body = useMemo(
    () =>
      page?.rows.map((r, k) => {
        const num = page.nums[k]!;
        const hit = num === mark;
        return (
          <tr key={num} data-row={num} className={hit ? "outline outline-2 -outline-offset-2 outline-amber-500" : ""}>
            <td className={"sticky left-0 z-[5] border-b border-r border-slate-200 px-2 py-0.5 text-right dark:border-slate-700 " + (hit ? "bg-amber-100 text-slate-800 dark:bg-amber-900 dark:text-amber-100" : "bg-slate-50 text-slate-500 dark:bg-slate-800 dark:text-slate-400")}>{fmt(num)}</td>
            {cols.map((i) => {
              const v = r[i] ?? (book ? "" : undefined); // a sheet's row ends at its last cell
              if (v === undefined) return <td key={i} data-c={i} className="border-b border-r border-slate-200 bg-slate-50/60 dark:border-slate-800 dark:bg-slate-800/40" title="No value in this row" />;
              const shown = /[\r\n]/.test(v) ? v.replace(/\r\n|\r|\n/g, " ↵ ") : v;
              return (
                <td key={i} data-c={i} className="max-w-[20rem] cursor-default truncate whitespace-pre border-b border-r border-slate-200 px-2 py-0.5 dark:border-slate-800" style={{ color: columnColour(i, dark) }} title={shown !== v || v.length > 40 ? v : undefined}>
                  {shown}
                </td>
              );
            })}
          </tr>
        );
      }),
    [page, cols, dark, mark, book],
  );

  if (st.s === "cannot") return <CannotShowPanel c={st.c} download={download} />;
  if (st.s === "error") return <Info title="Cannot read this table" text={st.text} tone="bad" action={download} />;
  if (st.s === "loading" || !shape || !page) return <p className="p-4 text-sm text-slate-500">Reading the table…</p>;

  const total = page.total;
  const all = page.all;
  const narrowed = q.search.trim() !== "" || q.filters.some((f) => !needsValue(f.op) || f.value.trim() !== "");
  const per = perPage(size_, shape.width, shape.cells); // the rows the worker sends a page (a sheet: fewer when it is wide)
  const last = Math.max(0, Math.floor((total - 1) / per) * per);
  const cycle = (col: number) => {
    setMark(null);
    setOffset(0);
    setSort((s) => (!s || s.col !== col ? { col, dir: "asc" } : s.dir === "asc" ? { col, dir: "desc" } : null));
  };
  const go = async (e: FormEvent) => {
    e.preventDefault();
    const num = Number(goto.trim());
    const pos = await client.current!.ask({ t: "find", num, view });
    if (pos < 0) {
      setGotoMsg(pos === -2 ? `Row ${fmt(num)} is hidden by the filters or the search.` : all ? `Rows are numbered 1 to ${fmt(all)}.` : "There are no rows.");
      return;
    }
    setGotoMsg(null);
    setMark(num);
    setOffset(Math.floor(pos / per) * per);
  };
  const setFilter = (k: number, f: Partial<Filter>) => setFilters((fs) => fs.map((x, j) => (j === k ? { ...x, ...f } : x)));
  const addFilter = () => setFilters((fs) => [...fs, { col: cols[0] ?? 0, op: "contains", value: "" }]);
  const togglePanel = (p: "filters" | "columns") => {
    if (p === "filters" && panel !== p && !filters.length) addFilter();
    setPanel(panel === p ? null : p);
  };
  const pick = (e: MouseEvent) => {
    const td = (e.target as Element).closest<HTMLElement>("td[data-c]");
    const num = Number(td?.parentElement?.dataset.row);
    if (!td || !num) return;
    const col = Number(td.dataset.c);
    const k = page.nums.indexOf(num);
    const value = page.rows[k]?.[col] ?? "";
    let long = false;
    for (let j = 0; j < page.cut.length && !long; j += 2) long = page.cut[j] === k && page.cut[j + 1] === col;
    setSel((s) => (s && s.num === num && s.col === col ? null : { num, col, value, long }));
  };
  const copy = async () => {
    if (!sel) return;
    let text = sel.value;
    if (sel.long) {
      try {
        text = await client.current!.ask({ t: "cell", num: sel.num, col: sel.col });
      } catch {
        return setCopied("failed");
      }
    }
    setCopied((await copyText(text)) ? "ok" : "failed");
  };
  const onKey = (e: KeyboardEvent) => {
    if (!sel) return;
    if (e.key === "Escape") setSel(null);
    else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c" && !window.getSelection()?.toString()) {
      e.preventDefault();
      void copy();
    }
  };
  const nFilters = filters.filter((f) => !needsValue(f.op) || f.value.trim() !== "").length;
  const partial =
    [
      shape.cut ? `only the first ${fmt(all)} rows are loaded` : partOf !== null ? `only the first ${TABLE_MAX / 1048576} MiB of ${formatBytes(partOf)} are loaded (${fmt(all)} ${all === 1 ? "row" : "rows"})` : null,
      wide !== null ? `only the first ${fmt(shape.width)} of ${fmt(wide)} columns are shown` : null,
    ]
      .filter(Boolean)
      .join("; ") || null;

  const ctl = "h-8 rounded-md border border-slate-300 bg-white px-1.5 text-xs dark:border-slate-700 dark:bg-slate-900";
  const bar = "flex flex-wrap items-center gap-x-3 gap-y-1.5 border-b border-slate-200 px-2 py-1.5 text-xs dark:border-slate-800";
  const toggle = (on: boolean) => "btn h-8 px-2 text-xs" + (on ? " bg-slate-200 dark:bg-slate-700" : "");
  return (
    <div className="flex h-full min-h-0 flex-col" data-viewer="table" data-rows={all} data-shown={total} data-cols={shape.width} data-delim={book ? undefined : shape.delim}>
      <div className={bar}>
        {!book && (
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
        )}
        <label className="inline-flex items-center gap-1.5">
          <input type="checkbox" checked={header} onChange={(e) => onConfig({ delim, header: e.target.checked })} />
          First row is the header
        </label>
        <span className="text-slate-500 dark:text-slate-400" data-table-count>
          {narrowed ? `${fmt(total)} of ${fmt(all)} rows` : `${fmt(all)} ${all === 1 ? "row" : "rows"}`} · {fmt(shape.width)} {shape.width === 1 ? "column" : "columns"}
        </span>
        {note && <span className="text-slate-500 dark:text-slate-400">{note}</span>}
        {shape.unclosed && (
          <span className="inline-flex items-center gap-1 text-amber-700 dark:text-amber-300">
            <AlertTriangle size={13} /> A quote is never closed: the rest of the file is one field.
          </span>
        )}
      </div>
      <div className={bar}>
        <label className="inline-flex min-w-0 items-center gap-1">
          <Search size={14} className="shrink-0 text-slate-500" />
          <input className={ctl + " w-44 sm:w-56"} type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search all columns" aria-label="Search all columns" />
        </label>
        <button className={toggle(panel === "filters")} onClick={() => togglePanel("filters")} aria-pressed={panel === "filters"}>
          <ListFilter size={14} /> Filters{nFilters ? ` (${nFilters})` : ""}
        </button>
        <button className={toggle(panel === "columns")} onClick={() => togglePanel("columns")} aria-pressed={panel === "columns"}>
          <Columns3 size={14} /> Columns{hidden.size ? ` (${hidden.size} hidden)` : ""}
        </button>
      </div>
      {panel === "filters" && (
        <div className={bar + " max-h-40 overflow-auto"} data-table-filters>
          {filters.map((f, k) => (
            <div key={k} className="inline-flex flex-wrap items-center gap-1" data-filter={k}>
              <select className={ctl + " max-w-[10rem]"} value={f.col} onChange={(e) => setFilter(k, { col: Number(e.target.value) })} aria-label="Filter column">
                {names.map((nm, i) => (
                  <option key={i} value={i}>
                    {nm}
                  </option>
                ))}
              </select>
              <select className={ctl} value={f.op} onChange={(e) => setFilter(k, { op: e.target.value as FilterOp })} aria-label="Filter test">
                {FILTER_OPS.map((o) => (
                  <option key={o.op} value={o.op}>
                    {o.label}
                  </option>
                ))}
              </select>
              {needsValue(f.op) && <input className={ctl + " w-28"} value={f.value} onChange={(e) => setFilter(k, { value: e.target.value })} aria-label="Filter value" placeholder="Value" />}
              <button className="icon-btn h-8 w-8" onClick={() => setFilters((fs) => fs.filter((_, j) => j !== k))} aria-label="Remove filter" title="Remove filter">
                <X size={14} />
              </button>
            </div>
          ))}
          <button className="btn h-8 px-2 text-xs" onClick={addFilter}>
            <Plus size={14} /> Add a filter
          </button>
          {filters.length > 0 && (
            <button className="btn h-8 px-2 text-xs" onClick={() => setFilters([])}>
              Clear filters
            </button>
          )}
        </div>
      )}
      {panel === "columns" && (
        <div className={bar + " max-h-40 overflow-auto"} data-table-columns>
          {names.map((nm, i) => (
            <label key={i} className="inline-flex items-center gap-1">
              <input type="checkbox" checked={!hidden.has(i)} onChange={() => setHidden((h) => (h.has(i) ? new Set([...h].filter((c) => c !== i)) : new Set([...h, i])))} aria-label={`Show ${nm}`} />
              <span style={{ color: columnColour(i, dark) }}>{nm}</span>
            </label>
          ))}
          {hidden.size > 0 && (
            <button className="btn h-8 px-2 text-xs" onClick={() => setHidden(new Set())}>
              Show all
            </button>
          )}
        </div>
      )}
      {partial && (
        <div className="flex items-start gap-1 border-b border-amber-200 bg-amber-50 px-2 py-1.5 text-xs text-amber-800 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200" data-table-partial role="status">
          <AlertTriangle size={13} className="mt-0.5 shrink-0" />
          <span>Partial table: {partial}. Sort, filters, search and statistics cover these rows only; download the file for all of it.</span>
        </div>
      )}
      {statsCol !== null && (
        <div className={bar} data-table-stats>
          <span className="font-semibold" style={{ color: columnColour(statsCol, dark) }}>
            {names[statsCol]}
          </span>
          {stats && stats.col === statsCol ? (
            <>
              <span>
                {fmt(stats.rows)} {narrowed ? "rows shown" : "rows"}
              </span>
              <span>{fmt(stats.filled)} filled</span>
              <span>{fmt(stats.empty)} empty</span>
              <span>{fmt(stats.distinct)} distinct</span>
              {stats.numbers > 0 && (
                <>
                  <span>{fmt(stats.numbers)} numbers</span>
                  <span>min {fmtNum(stats.min!)}</span>
                  <span>max {fmtNum(stats.max!)}</span>
                  <span>mean {fmtNum(stats.mean!)}</span>
                </>
              )}
            </>
          ) : (
            <span className="text-slate-500">Counting…</span>
          )}
          <button className="icon-btn ml-auto h-7 w-7" onClick={() => setStatsCol(null)} aria-label="Close statistics">
            <X size={14} />
          </button>
        </div>
      )}
      {sel && (
        <div className="flex min-w-0 items-center gap-2 border-b border-slate-200 px-2 py-1 text-xs dark:border-slate-800" data-table-cell>
          <span className="shrink-0 text-slate-500 dark:text-slate-400">
            Row {fmt(sel.num)} · {names[sel.col]}
          </span>
          <span className="min-w-0 flex-1 truncate font-mono" style={{ color: columnColour(sel.col, dark) }} title={sel.value}>
            {sel.value || <span className="text-slate-400">(empty)</span>}
          </span>
          {sel.long && <span className="shrink-0 text-slate-500 dark:text-slate-400">shortened here; Copy takes all of it</span>}
          <button className="btn h-7 shrink-0 px-2 text-xs" onClick={() => void copy()}>
            <Copy size={13} /> {copied === "ok" ? "Copied" : copied === "failed" ? "Copy failed" : "Copy"}
          </button>
          <button className="icon-btn h-7 w-7 shrink-0" onClick={() => setSel(null)} aria-label="Clear the selection">
            <X size={14} />
          </button>
        </div>
      )}

      {all === 0 && !shape.header ? (
        <Info title={book ? "Empty sheet" : "Empty table"} text={book ? "This sheet has no cells with a value." : "This file has no rows."} />
      ) : (
        <div ref={scroller} className="min-h-0 flex-1 overflow-auto outline-none" tabIndex={0} onKeyDown={onKey}>
          {sel && <style>{`[data-viewer=table] tr[data-row="${sel.num}"] > td[data-c="${sel.col}"]{outline:2px solid #0ea5e9;outline-offset:-2px}`}</style>}
          <table className="border-separate border-spacing-0 font-mono text-xs">
            <thead>
              <tr>
                <th className="sticky left-0 top-0 z-20 border-b border-r border-slate-200 bg-slate-50 px-2 py-1 text-right font-normal text-slate-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400">#</th>
                {cols.map((i) => {
                  const nm = names[i]!;
                  return (
                    <th
                      key={i}
                      className="sticky top-0 z-10 border-b border-r border-slate-200 bg-slate-50 p-0 text-left dark:border-slate-700 dark:bg-slate-800"
                      aria-sort={sort?.col === i ? (sort.dir === "asc" ? "ascending" : "descending") : "none"}
                    >
                      <div className="flex max-w-[20rem] items-center">
                        <button className="flex min-w-0 flex-1 items-center gap-1 py-1 pl-2 font-semibold" style={{ color: columnColour(i, dark) }} onClick={() => cycle(i)} title={`Sort by ${nm}`}>
                          <span className="truncate">{nm}</span>
                          {sort?.col === i ? sort.dir === "asc" ? <ArrowUp size={12} className="shrink-0" /> : <ArrowDown size={12} className="shrink-0" /> : <ArrowUpDown size={12} className="shrink-0 opacity-40" />}
                        </button>
                        <button
                          className={"shrink-0 px-1.5 py-1 " + (statsCol === i ? "text-sky-600 dark:text-sky-400" : "text-slate-400 hover:text-slate-700 dark:hover:text-slate-200")}
                          onClick={() => setStatsCol(statsCol === i ? null : i)}
                          aria-label={`Statistics of ${nm}`}
                          title={`Statistics of ${nm}`}
                          aria-pressed={statsCol === i}
                        >
                          <Sigma size={12} />
                        </button>
                      </div>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody onClick={pick}>{body}</tbody>
          </table>
          {total === 0 && <p className="p-4 text-sm text-slate-500">{all ? "No rows match the filters or the search." : "No rows below the header."}</p>}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-slate-200 px-2 py-1.5 text-xs dark:border-slate-800">
        <div className="inline-flex items-center gap-1">
          <button className="icon-btn h-8 w-8" onClick={() => (setMark(null), setOffset(Math.max(0, offset - per)))} disabled={offset === 0} aria-label="Previous page">
            <ChevronLeft size={16} />
          </button>
          <span data-table-range>{total ? `${fmt(offset + 1)}–${fmt(Math.min(total, offset + per))} of ${fmt(total)}` : "0 of 0"}</span>
          <button className="icon-btn h-8 w-8" onClick={() => (setMark(null), setOffset(Math.min(last, offset + per)))} disabled={offset >= last} aria-label="Next page">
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
              const p = perPage(n, shape.width, shape.cells);
              setOffset(Math.floor(offset / p) * p);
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
        {per < size_ && (
          <span className="text-slate-500 dark:text-slate-400" data-table-per>
            {fmt(per)} {per === 1 ? "row" : "rows"} a page at this width
          </span>
        )}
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
