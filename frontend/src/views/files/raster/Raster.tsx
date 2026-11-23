// TIFF and HEIC on a canvas. The file is read through /download (at most PICTURE_MAX), decoded in
// a worker of its kind, and drawn from the ImageBitmap the worker sends. Each answer has a time
// budget (DECODE_MS): a late worker is ended and the page says so, so a hostile file can stall
// only the worker, never the panel's page. A file with several pages gets a page switch.
import { useEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { ApiError } from "../../../api/client";
import { fileErrorText, filesApi } from "../../../api/files";
import { CannotShowPanel, Info, TILES, type ViewerProps } from "../CannotShow";
import { DECODE_MS, PICTURE_MAX, PictureError, type Fail } from "./rasterModel";

type Drawn = { bitmap: ImageBitmap; w: number; h: number };
type View = { t: "loading" } | { t: "too-large"; size: number | null } | { t: "fail"; fail: Fail } | { t: "error"; text: string } | { t: "ready"; pages: number };

function ask<T>(w: Worker, msg: object, transfer: Transferable[] = []): Promise<T> {
  return new Promise((ok, bad) => {
    const end = (f: Fail) => {
      clearTimeout(timer);
      bad(new PictureError(f));
    };
    const timer = setTimeout(() => {
      w.terminate();
      end({ why: "slow" });
    }, DECODE_MS);
    w.onmessage = (e: MessageEvent) => {
      const d = e.data as { fail?: Fail };
      if (d.fail) return end(d.fail);
      clearTimeout(timer);
      ok(d as T);
    };
    w.onerror = () => end({ why: "broken" });
    w.postMessage(msg, transfer);
  });
}

export function Raster({ rel, name, size, download, fit, onFail, format, worker }: ViewerProps & { format: "TIFF" | "HEIC"; worker: () => Worker }) {
  const [view, setView] = useState<View>({ t: "loading" });
  const [page, setPage] = useState(0);
  const [shown, setShown] = useState<{ page: number; w: number; h: number; dw: number; dh: number } | null>(null);
  const w = useRef<Worker | null>(null);
  const canvas = useRef<HTMLCanvasElement>(null);

  const failWith = (fail: Fail | "too-large", total: number | null = size) => {
    setView(fail === "too-large" ? { t: "too-large", size: total } : { t: "fail", fail });
    onFail();
  };
  const caught = (e: unknown) => {
    if (e instanceof ApiError) {
      setView({ t: "error", text: fileErrorText(e) }); // the read failed, not the file
      onFail();
    } else failWith(e instanceof PictureError ? e.fail : { why: "broken" });
  };

  // Read the file and count its pages.
  useEffect(() => {
    setView({ t: "loading" });
    setPage(0);
    setShown(null);
    if (size != null && size > PICTURE_MAX) return failWith("too-large");
    const stop = new AbortController();
    filesApi
      .head(rel, PICTURE_MAX + 1, stop.signal)
      .then(({ bytes, total }) => {
        if (stop.signal.aborted) return;
        if (total > PICTURE_MAX) return failWith("too-large", total);
        const wk = (w.current = worker());
        return ask<{ pages: number }>(wk, { t: "open", bytes }, [bytes]).then((r) => !stop.signal.aborted && setView({ t: "ready", pages: r.pages }));
      })
      .catch((e) => !stop.signal.aborted && caught(e));
    return () => {
      stop.abort();
      w.current?.terminate();
      w.current = null;
    };
    // once per file: the props that change meanwhile (size, fit) do not start a new read
  }, [rel]);

  // Decode and draw the current page.
  const pages = view.t === "ready" ? view.pages : 0;
  useEffect(() => {
    if (!pages || !w.current) return;
    let stop = false;
    ask<Drawn>(w.current, { t: "page", i: page }).then(
      (d) => {
        const c = canvas.current;
        if (stop || !c) return d.bitmap.close();
        c.width = d.bitmap.width;
        c.height = d.bitmap.height;
        c.getContext("bitmaprenderer")!.transferFromImageBitmap(d.bitmap);
        setShown({ page, w: d.w, h: d.h, dw: c.width, dh: c.height });
      },
      (e) => !stop && caught(e),
    );
    return () => {
      stop = true;
    };
    // once per page
  }, [pages, page]);

  if (view.t === "too-large") return <CannotShowPanel c={{ why: "too-large", limit: PICTURE_MAX, size: view.size }} download={download} />;
  if (view.t === "fail") return <CannotShowPanel c={{ why: "picture", fail: view.fail, format }} download={download} />;
  if (view.t === "error") return <Info title="Cannot open" text={view.text} tone="bad" action={download} />;
  const busy = view.t === "loading" || shown?.page !== page;
  const reduced = shown && (shown.dw < shown.w || shown.dh < shown.h);
  const btn = "icon-btn h-8 w-8 disabled:opacity-40";
  return (
    <div className="flex h-full min-h-0 flex-col" data-viewer={format.toLowerCase()} data-fit={fit ? "fit" : "actual"} data-page={shown ? shown.page + 1 : 0} aria-busy={busy}>
      {pages > 1 && (
        <div className="flex shrink-0 items-center justify-center gap-2 border-b border-slate-200 py-1 text-xs dark:border-slate-800" role="group" aria-label="Pages">
          <button className={btn} onClick={() => setPage(page - 1)} disabled={busy || page === 0} aria-label="Previous page" title="Previous page">
            <ChevronLeft size={16} />
          </button>
          <span className="tabular-nums">
            Page {page + 1} of {pages}
          </span>
          <button className={btn} onClick={() => setPage(page + 1)} disabled={busy || page >= pages - 1} aria-label="Next page" title="Next page">
            <ChevronRight size={16} />
          </button>
        </div>
      )}
      <div className={(fit ? "flex items-center justify-center overflow-hidden " : "flex overflow-auto ") + "relative min-h-0 flex-1 p-3 " + TILES}>
        <canvas ref={canvas} className={(fit ? "max-h-full max-w-full object-contain " : "m-auto max-w-none shrink-0 ") + (shown ? "" : "hidden")} role="img" aria-label={name} />
        {busy && <p className="absolute inset-x-0 top-1/2 text-center text-sm text-slate-500">{view.t === "loading" ? "Reading…" : "Drawing…"}</p>}
      </div>
      {reduced && (
        <p className="shrink-0 py-1 text-center text-[11px] text-slate-500 dark:text-slate-400">
          Shown at {shown.dw.toLocaleString("en-US")} × {shown.dh.toLocaleString("en-US")} of {shown.w.toLocaleString("en-US")} × {shown.h.toLocaleString("en-US")} pixels
        </p>
      )}
    </div>
  );
}
