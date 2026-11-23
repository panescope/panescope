// The Word (.docx) viewer, its own lazy chunk "docx": the file is read through /download (at most
// 20 MiB) and handed whole to the Word worker (docx.worker.ts, read.ts), which unpacks, parses
// and converts it there into a bounded document. The page ends the worker past its time or size
// budget (sheet/guard.ts) and then says it cannot show the file. All the page does is check the
// worker's answer against the same limits, write it as markup of its own (docxModel.ts
// renderDoc) and show it in a frame built from a string with an empty sandbox and its own CSP:
// no script, form, link or fetch can act on the panel. An old .doc comes here as the server's
// converted copy (convert/, through `source`).
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../../api/client";
import { fileErrorText, filesApi } from "../../../api/files";
import { useShell } from "../../../shell";
import { CannotShowPanel, Info, type ViewerProps } from "../CannotShow";
import type { CannotShow } from "../filesModel";
import { guarded, WORK_MS, type Guarded } from "../sheet/guard";
import { ANSWER_BYTES, DOCX_MAX, DocxError, framePage, renderDoc, UNPACK_MAX, type Answer, type Page } from "./docxModel";

type State = { s: "loading" } | { s: "cannot"; c: CannotShow } | { s: "error"; text: string } | { s: "ready"; page: Page; cut: boolean };

const breathe = () => new Promise((r) => setTimeout(r, 0));

export default function DocxViewer({ rel, name, size, download, onFail, source }: ViewerProps) {
  const { dark } = useShell();
  const [st, setSt] = useState<State>({ s: "loading" });
  const listed = useRef(size);
  listed.current = size;
  const failed = useRef(onFail);
  failed.current = onFail;
  const read = useRef(source);
  read.current = source;
  const tooLarge = size != null && size > DOCX_MAX;

  // One worker per file, made here and ended once it has answered (or on a budget, or on leaving).
  useEffect(() => {
    let stop = false;
    let ended = false; // the page ended the worker past a budget
    let client: Guarded<ArrayBuffer> | null = null;
    const ctl = new AbortController();
    const cannot = (c: CannotShow) => {
      if (stop) return;
      setSt({ s: "cannot", c });
      failed.current();
    };
    if (tooLarge) return cannot({ why: "too-large", limit: DOCX_MAX, size: listed.current });
    if (listed.current === 0) return cannot({ why: "broken-file" }); // no document (and /download answers a range on it with 416)
    setSt({ s: "loading" });
    (read.current ?? ((limit: number, signal: AbortSignal) => filesApi.head(rel, limit, signal)))(DOCX_MAX + 1, ctl.signal)
      .then(async ({ bytes, total }) => {
        if (stop) return;
        if (total > DOCX_MAX) return cannot({ why: "too-large", limit: DOCX_MAX, size: total });
        if (total === 0) return cannot({ why: "broken-file" });
        const c = (client = guarded<ArrayBuffer>(
          () => new Worker(new URL("./docx.worker.ts", import.meta.url), { type: "module" }),
          () => import("./read").then((m) => m.readDocx),
          (why) => {
            ended = true;
            cannot({ why: "stopped", slow: why === "slow" });
          },
          { ms: WORK_MS, bytes: ANSWER_BYTES },
          { transfer: (b) => [b] },
        ));
        const a = (await c.ask(bytes)) as Answer;
        c.close();
        if (stop) return;
        if (!a || typeof a !== "object" || !a.ok) {
          const w = (a as Extract<Answer, { ok: false }> | null)?.why;
          return cannot(w === "unpacks-too-large" ? { why: "unpacks-too-large", limit: UNPACK_MAX } : w === "too-large" ? { why: "page-too-large", what: typeof a.what === "string" ? a.what.slice(0, 120) : undefined } : { why: "broken-file" });
        }
        await breathe(); // the answer was read in the last step; the markup is written in the next
        if (stop) return;
        const page = renderDoc(a.doc);
        await breathe();
        if (!stop) setSt({ s: "ready", page, cut: !!a.doc.cut });
      })
      .catch((e) => {
        if (stop || ended) return;
        if (e instanceof DocxError) cannot({ why: "page-too-large" });
        else if (e instanceof ApiError && e.status === 416) cannot({ why: "broken-file" });
        else setSt({ s: "error", text: fileErrorText(e) });
      });
    return () => {
      stop = true;
      ctl.abort();
      client?.close();
    };
  }, [rel, tooLarge]);

  if (st.s === "cannot") return <CannotShowPanel c={st.c} download={download} />;
  if (st.s === "error") return <Info title="Cannot read this document" text={st.text} tone="bad" action={download} />;
  if (st.s === "loading") return <p className="p-4 text-sm text-slate-500">Reading the document…</p>;
  return (
    <div className="flex h-full min-h-0 flex-col">
      {st.cut && (
        <p className="shrink-0 border-b border-amber-200 bg-amber-50 px-3 py-1.5 text-xs text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200" data-docx-cut>
          Only part of this document is shown: it holds more than the panel shows at once. {download}
        </p>
      )}
      <iframe data-viewer="docx" title={name} sandbox="" referrerPolicy="no-referrer" srcDoc={framePage(st.page, dark)} className="block min-h-0 w-full flex-1 border-0" />
    </div>
  );
}
