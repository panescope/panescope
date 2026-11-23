// The Word (.docx) viewer, its own lazy chunk "docx": the file is read through /download (at most
// 20 MiB), checked and converted in the browser (convert.ts), and shown in a frame built from a
// string with an empty sandbox and its own CSP (docxModel.ts framePage): no script, form, link or
// fetch of the document can act on the panel. The old .doc goes elsewhere.
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../../api/client";
import { fileErrorText, filesApi } from "../../../api/files";
import { useShell } from "../../../shell";
import { CannotShowPanel, Info, type ViewerProps } from "../CannotShow";
import type { CannotShow } from "../filesModel";
import { convertDocx } from "./convert";
import { DOCX_MAX, DocxError, framePage, UNPACK_MAX } from "./docxModel";

type State = { s: "loading" } | { s: "cannot"; c: CannotShow } | { s: "error"; text: string } | { s: "ready"; body: string };

const why = (e: DocxError): CannotShow =>
  e.why === "unpacks-too-large" ? { why: "unpacks-too-large", limit: UNPACK_MAX } : e.why === "broken" ? { why: "broken-file" } : { why: "page-too-large", what: e.what };

export default function DocxViewer({ rel, name, size, download, onFail }: ViewerProps) {
  const { dark } = useShell();
  const [st, setSt] = useState<State>({ s: "loading" });
  const listed = useRef(size);
  listed.current = size;
  const failed = useRef(onFail);
  failed.current = onFail;
  const tooLarge = size != null && size > DOCX_MAX;

  useEffect(() => {
    let stop = false;
    const ctl = new AbortController();
    const cannot = (c: CannotShow) => {
      if (stop) return;
      setSt({ s: "cannot", c });
      failed.current();
    };
    if (tooLarge) return cannot({ why: "too-large", limit: DOCX_MAX, size: listed.current });
    if (listed.current === 0) return cannot({ why: "broken-file" }); // no document (and /download answers a range on it with 416)
    setSt({ s: "loading" });
    filesApi
      .head(rel, DOCX_MAX + 1, ctl.signal)
      .then(async ({ bytes, total }) => {
        if (stop) return;
        if (total > DOCX_MAX) return cannot({ why: "too-large", limit: DOCX_MAX, size: total });
        if (total === 0) return cannot({ why: "broken-file" });
        const body = await convertDocx(bytes);
        if (!stop) setSt({ s: "ready", body });
      })
      .catch((e) => {
        if (stop) return;
        if (e instanceof DocxError) cannot(why(e));
        else if (e instanceof ApiError && e.status === 416) cannot({ why: "broken-file" });
        else setSt({ s: "error", text: fileErrorText(e) });
      });
    return () => {
      stop = true;
      ctl.abort();
    };
  }, [rel, tooLarge]);

  if (st.s === "cannot") return <CannotShowPanel c={st.c} download={download} />;
  if (st.s === "error") return <Info title="Cannot read this document" text={st.text} tone="bad" action={download} />;
  if (st.s === "loading") return <p className="p-4 text-sm text-slate-500">Reading the document…</p>;
  return (
    <iframe
      data-viewer="docx"
      title={name}
      sandbox=""
      referrerPolicy="no-referrer"
      srcDoc={framePage(st.body, dark)}
      className="block h-full w-full border-0"
    />
  );
}
