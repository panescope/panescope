// Old Office files (.doc, .xls), its own lazy chunk: the server converts them with LibreOffice in a
// sandbox (GET /api/files/convert) into .docx or .xlsx, and the page shows the converted copy in the
// Word or sheet viewer, which treat it as the untrusted file it is (a worker, a sandboxed frame).
// Without the sandbox or LibreOffice on the server the page names what to install and offers the
// download; nothing is ever converted outside the sandbox.
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { fileErrorText, filesApi, type ConvertResult } from "../../../api/files";
import { MissingDep } from "../../../components/MissingDep";
import { formatBytes } from "../../../lib/format";
import { CannotShowPanel, Info, type ViewerProps } from "../CannotShow";
import { CONVERT_INPUT_MAX, CONVERTED, fileKind, SHEET_MAX, WORD_MAX, type CannotShow } from "../filesModel";

const DocxViewer = lazy(() => import("../docx/docx"));
const SheetViewer = lazy(() => import("../sheet/sheet"));

type State =
  | { s: "loading" }
  | { s: "cannot"; c: CannotShow }
  | { s: "missing"; feature: "bwrap" | "libreoffice"; detail: string }
  | { s: "error"; text: string }
  | { s: "ready"; bytes: ArrayBuffer };

export default function ConvertedViewer(props: ViewerProps) {
  const { rel, name, size, download, onFail } = props;
  const conv = CONVERTED[fileKind(name)];
  const limit = conv?.to === "sheet" ? SHEET_MAX : WORD_MAX;
  const [st, setSt] = useState<State>({ s: "loading" });
  const failed = useRef(onFail);
  failed.current = onFail;
  const tooLarge = size != null && size > CONVERT_INPUT_MAX;

  useEffect(() => {
    let stop = false;
    const ctl = new AbortController();
    const set = (s: State) => {
      if (stop) return;
      setSt(s);
      if (s.s !== "ready" && s.s !== "loading") failed.current();
    };
    if (tooLarge) {
      set({ s: "cannot", c: { why: "too-large", limit: CONVERT_INPUT_MAX, size } });
      return;
    }
    setSt({ s: "loading" });
    filesApi.convert(rel, limit, ctl.signal).then(
      (r: ConvertResult) => {
        if (r.ok) return set({ s: "ready", bytes: r.bytes });
        if (r.why === "missing") return set({ s: "missing", feature: r.missing ?? "bwrap", detail: r.detail });
        if (r.why === "too-large") return set({ s: "cannot", c: { why: "too-large", limit: r.limit ?? CONVERT_INPUT_MAX, size } });
        if (r.why === "kind") return set({ s: "cannot", c: { why: "kind", name } });
        set({ s: "cannot", c: { why: "convert", what: r.why, limit: r.limit } });
      },
      (e) => !ctl.signal.aborted && set({ s: "error", text: fileErrorText(e) }),
    );
    return () => {
      stop = true;
      ctl.abort(); // the server kills the conversion when the request goes away
    };
    // `size` is read once per file: the listing's size does not restart a conversion
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rel, limit, tooLarge, name]);

  if (!conv) return <CannotShowPanel c={{ why: "kind", name }} download={download} />;
  if (st.s === "loading")
    return (
      <p className="p-4 text-sm text-slate-500" data-converting>
        Converting on the server{size != null ? ` (${formatBytes(size)})` : ""}…
      </p>
    );
  if (st.s === "cannot") return <CannotShowPanel c={st.c} download={download} />;
  if (st.s === "error") return <Info title="Cannot convert this file" text={st.text} tone="bad" action={download} />;
  if (st.s === "missing")
    return (
      <div className="mx-auto flex max-w-xl flex-col gap-3 px-4 py-10" data-viewer-state="cannot-show">
        <p className="text-sm font-semibold">Cannot show this file here</p>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          {conv.what} are shown by converting them on the server with LibreOffice{st.feature === "libreoffice" ? ` (its ${conv.part})` : ""}, inside a sandbox. The server lacks what that needs.
        </p>
        <MissingDep feature={st.feature} detail={st.detail || null} title={st.feature === "libreoffice" ? `LibreOffice ${conv.part}` : undefined} />
        <div>{download}</div>
      </div>
    );
  const bytes = st.bytes;
  // Each viewer hands the bytes to its worker (transferred), so every read gets its own copy.
  const source = () => Promise.resolve({ bytes: bytes.slice(0), total: bytes.byteLength });
  const View = conv.to === "sheet" ? SheetViewer : DocxViewer;
  return (
    <Suspense fallback={<p className="p-4 text-sm text-slate-500">Loading viewer…</p>}>
      <div className="flex h-full min-h-0 flex-col" data-converted={conv.to}>
        <View {...props} size={bytes.byteLength} source={source} />
      </div>
    </Suspense>
  );
}
