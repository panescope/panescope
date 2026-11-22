// The Excel (.xlsx) viewer, its own lazy chunk "sheet": the workbook is read in the sheet worker
// (sheet.worker.ts, xlsx.ts) and shown one sheet at a time, a tab per sheet, in the same table
// as a CSV (table/). Up to 20 MiB, and its zip's directory must add up to at most 200 MiB.
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { ApiError } from "../../../api/client";
import { fileErrorText, filesApi } from "../../../api/files";
import { useShell } from "../../../shell";
import { CannotShowPanel, Info, type ViewerProps } from "../CannotShow";
import { SHEET_MAX, UNPACK_MAX, type CannotShow } from "../filesModel";
import type { TableClient } from "../table/client";
import type { Book } from "../table/protocol";

const TableViewer = lazy(() => import("../table/table"));

type State = { s: "loading" } | { s: "cannot"; c: CannotShow } | { s: "error"; text: string } | { s: "ready"; sheets: Extract<Book, { ok: true }>["sheets"]; client: TableClient };

export default function SheetViewer({ rel, size, download, onFail }: ViewerProps) {
  const { dark } = useShell();
  const [st, setSt] = useState<State>({ s: "loading" });
  const [index, setIndex] = useState(0);
  const [header, setHeader] = useState(true);
  const tooLarge = size != null && size > SHEET_MAX;
  const listed = useRef(size);
  listed.current = size;
  const failed = useRef(onFail);
  failed.current = onFail;

  // One worker per file, made and ended here (a remount makes a new one).
  useEffect(() => {
    let stop = false;
    const ctl = new AbortController();
    const cannot = (c: CannotShow) => {
      if (stop) return;
      setSt({ s: "cannot", c });
      failed.current();
    };
    setIndex(0);
    if (tooLarge) {
      cannot({ why: "too-large", limit: SHEET_MAX, size: listed.current });
      return;
    }
    // An empty file is no workbook (and its download answers a range request with 416).
    if (listed.current === 0) {
      cannot({ why: "broken-file" });
      return;
    }
    setSt({ s: "loading" });
    let client: TableClient | null = null;
    // The client comes with the table's chunk, which the sheet needs anyway; the reader is in the worker.
    Promise.all([import("../table/table"), filesApi.head(rel, SHEET_MAX + 1, ctl.signal)])
      .then(([t, { bytes, total }]) => {
        if (stop) return;
        if (total > SHEET_MAX) return cannot({ why: "too-large", limit: SHEET_MAX, size: total });
        if (total === 0) return cannot({ why: "broken-file" });
        const c = (client = t.workerClient(
          () => new Worker(new URL("./sheet.worker.ts", import.meta.url), { type: "module" }),
          () => import("./book").then((m) => m.sheetHandler()),
        ));
        return c.ask({ t: "book", bytes }).then((b) => {
          if (stop) return;
          if (!b.ok) cannot(b.why === "unpacks-too-large" ? { why: "unpacks-too-large", limit: UNPACK_MAX } : { why: "broken-file" });
          else setSt({ s: "ready", sheets: b.sheets, client: c });
        });
      })
      .catch((e) => (e instanceof ApiError && e.status === 416 ? cannot({ why: "broken-file" }) : !stop && setSt({ s: "error", text: fileErrorText(e) })));
    return () => {
      stop = true;
      ctl.abort();
      client?.close();
    };
  }, [rel, tooLarge]);

  if (st.s === "cannot") return <CannotShowPanel c={st.c} download={download} />;
  if (st.s === "error") return <Info title="Cannot read this workbook" text={st.text} tone="bad" action={download} />;
  if (st.s === "loading") return <p className="p-4 text-sm text-slate-500">Reading the workbook…</p>;
  return (
    <div className="flex h-full min-h-0 flex-col" data-viewer="sheet" data-sheets={st.sheets.length}>
      <div className="flex shrink-0 gap-1 overflow-x-auto border-b border-slate-200 px-2 py-1 dark:border-slate-800" role="tablist" aria-label="Sheets">
        {st.sheets.map((sh, i) => (
          <button
            key={i}
            role="tab"
            aria-selected={i === index}
            className={"h-7 shrink-0 whitespace-pre rounded px-2 text-xs " + (i === index ? "bg-slate-900 text-white dark:bg-slate-100 dark:text-slate-900" : "text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800") + (sh.hidden ? " italic" : "")}
            onClick={() => setIndex(i)}
            title={sh.hidden ? `${sh.name} (hidden in the workbook)` : sh.name}
          >
            {sh.name}
            {sh.hidden && " (hidden)"}
          </button>
        ))}
      </div>
      <div className="min-h-0 flex-1">
        <Suspense fallback={<p className="p-4 text-sm text-slate-500">Loading table…</p>}>
          <TableViewer
            key={index}
            rel={rel}
            text={null}
            dark={dark}
            download={download}
            delim={null}
            header={header}
            fallback=","
            onConfig={(c) => setHeader(c.header)}
            onDetected={() => undefined}
            sheet={{ client: st.client, index }}
          />
        </Suspense>
      </div>
    </div>
  );
}
