// PDFs, its own lazy chunk. The page never reads a PDF: the server (GET /api/files/pdf, poppler's
// pdfinfo in a sandbox) gives the page count and the first page's size, and each page arrives as a
// PNG picture drawn on the server (GET /api/files/pdf/page, pdftoppm in the sandbox), at a size from
// a short list. Only the pages near the view ask for their picture, at most two at a time, and a
// page that leaves the view cancels its request (the server then ends its drawing). Scripts, links
// and forms inside a PDF never reach the page: it gets pixels only. Without the sandbox or poppler on
// the server the page names what to install and offers the download. "Open original" opens the PDF
// itself in a tab of its own, where the browser's own viewer shows it (no opener, no referrer; the
// server's headers and the API's cross-site refusal hold the rest); a browser without a viewer
// downloads it.
import { ChevronLeft, ChevronRight, ExternalLink, MoveHorizontal, ZoomIn, ZoomOut } from "lucide-react";
import type { ReactNode } from "react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiError, looksLikeSignIn, readJson } from "../../../api/client";
import { fileErrorText, filesApi } from "../../../api/files";
import { transport } from "../../../api/transport";
import { MissingDep } from "../../../components/MissingDep";
import { urlRoot } from "../../../lib/roots";
import { formatBytes } from "../../../lib/format";
import { Info, type ViewerProps } from "../CannotShow";
import {
  clampWidth, currentPage, fitWidth, Layout, Limiter, PAD, PDF_MAX, pageFailText, parsePage, pdfFailText,
  pictureSize, slotAspect, zoomPercent, zoomStep, type PdfInfo, type PdfWhy,
} from "./pdfModel";
import { addr, pageMachine } from "../../../api/address";
import { NotPassed } from "../../../components/Machines";

const OPEN_TITLE = "Open the original PDF in a new tab, in the browser's own viewer (a browser without one downloads it)";

/** The PDF itself in a new tab, for the browser's own viewer: no opener, no referrer. */
function OpenOriginal({ rel, short }: { rel: string; short?: boolean }) {
  // Through a hub the PDF comes with the hub's sandbox policy, which stops the browser's viewer.
  if (pageMachine()) return <NotPassed what="Open original" className={short ? "hidden sm:inline" : ""} />;
  return (
    <a
      className={"btn px-2 text-xs " + (short ? "h-7" : "h-8")}
      href={filesApi.pdfOpenUrl(rel)}
      target="_blank"
      rel="noopener noreferrer"
      title={OPEN_TITLE}
      aria-label="Open original"
      data-pdf-open
    >
      <ExternalLink size={14} /> <span className={short ? "hidden sm:inline" : ""}>Open original</span>
    </a>
  );
}

/** The frame's download beside "Open original", for the viewer's own "cannot show" states. */
const withOpen = (download: ReactNode, rel: string) => (
  <div className="flex flex-wrap items-center justify-center gap-2">
    {download}
    <OpenOriginal rel={rel} />
  </div>
);

type Refusal = { ok: false; why: PdfWhy; detail: string; missing?: "bwrap" | "poppler"; limit?: number };

const query = (params: Record<string, string>) => {
  const root = urlRoot();
  return "?" + new URLSearchParams(root ? { ...params, root } : params).toString();
};

async function get(path: string, signal: AbortSignal, cache?: RequestCache): Promise<Response> {
  try {
    return await transport().fetch(path, cache ? { signal, cache } : { signal });
  } catch (e) {
    if (signal.aborted) throw e;
    throw new ApiError(`Network error: ${(e as Error).message ?? e}`, 0, "network");
  }
}

/** A refusal with a reason (`why`) is a result; anything else throws the usual ApiError. */
async function refusal(r: Response): Promise<Refusal> {
  if ((r.headers.get("content-type") ?? "").includes("json")) {
    const b = (await r.clone().json().catch(() => null)) as Record<string, unknown> | null;
    if (b && typeof b.why === "string") {
      return {
        ok: false,
        why: b.why as PdfWhy,
        detail: typeof b.detail === "string" ? b.detail.slice(0, 300) : "",
        missing: b.missing === "bwrap" || b.missing === "poppler" ? b.missing : undefined,
        limit: typeof b.limit === "number" ? b.limit : undefined,
      };
    }
  }
  await readJson<unknown>(r);
  throw new ApiError(`HTTP ${r.status}`, r.status, "http");
}

async function getInfo(rel: string, signal: AbortSignal): Promise<{ ok: true; info: PdfInfo } | Refusal> {
  const r = await get(addr("/api/files/pdf") + query({ path: rel }), signal);
  if (!r.ok || looksLikeSignIn(r)) return refusal(r);
  const b = await readJson<Partial<PdfInfo>>(r);
  const pages = Number(b.pages);
  if (!Number.isInteger(pages) || pages < 1) return { ok: false, why: "broken", detail: "no page count" };
  return { ok: true, info: { pages, width: Number(b.width), height: Number(b.height) } };
}

async function getPage(rel: string, n: number, size: number, signal: AbortSignal): Promise<{ ok: true; blob: Blob } | Refusal> {
  const r = await get(addr("/api/files/pdf/page") + query({ path: rel, page: String(n), size: String(size) }), signal, "default");
  if (!r.ok || looksLikeSignIn(r)) return refusal(r);
  if (!(r.headers.get("content-type") ?? "").startsWith("image/png")) return { ok: false, why: "broken", detail: "not a picture" };
  return { ok: true, blob: await r.blob() };
}

const wait = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => (clearTimeout(t), reject(new DOMException("aborted", "AbortError"))));
  });
const BUSY_TRIES = 6;
const BUSY_WAIT = 1500;

type State = { s: "loading" } | { s: "error"; text: string } | ({ s: "refused" } & Refusal) | { s: "ready"; info: PdfInfo };

export default function PdfViewer({ rel, name, size, download: downloadOnly, onFail }: ViewerProps) {
  const download = withOpen(downloadOnly, rel);
  const [st, setSt] = useState<State>({ s: "loading" });
  const failed = useRef(onFail);
  failed.current = onFail;
  const tooLarge = size != null && size > PDF_MAX;

  useEffect(() => {
    const ctl = new AbortController();
    const set = (s: State) => {
      if (ctl.signal.aborted) return;
      setSt(s);
      if (s.s === "refused" || s.s === "error") failed.current();
    };
    if (tooLarge) {
      set({ s: "refused", ok: false, why: "too-large", detail: "", limit: PDF_MAX });
      return;
    }
    setSt({ s: "loading" });
    (async () => {
      for (let i = 0; ; i++) {
        const r = await getInfo(rel, ctl.signal);
        if (r.ok) return set({ s: "ready", info: r.info });
        if (r.why !== "busy" || i >= BUSY_TRIES) return set({ s: "refused", ...r });
        await wait(BUSY_WAIT, ctl.signal);
      }
    })().catch((e) => !ctl.signal.aborted && set({ s: "error", text: fileErrorText(e) }));
    return () => ctl.abort(); // the server ends pdfinfo when the request goes away
  }, [rel, tooLarge]);

  if (st.s === "loading")
    return (
      <p className="p-4 text-sm text-slate-500" data-pdf-loading>
        Reading the PDF on the server{size != null ? ` (${formatBytes(size)})` : ""}…
      </p>
    );
  if (st.s === "error") return <Info title="Cannot show this PDF" text={st.text} tone="bad" action={download} />;
  if (st.s === "refused") {
    if (st.why === "missing")
      return (
        <div className="mx-auto flex max-w-xl flex-col gap-3 px-4 py-10" data-viewer-state="cannot-show">
          <p className="text-sm font-semibold">Cannot show this PDF here</p>
          <p className="text-sm text-slate-500 dark:text-slate-400">
            PDFs are drawn page by page on the server with poppler, inside a sandbox. The server lacks what that needs.
          </p>
          <MissingDep feature={st.missing ?? "bwrap"} detail={st.detail || null} />
          <div>{download}</div>
        </div>
      );
    const { title, text } = pdfFailText(st.why, st.limit);
    return <Info title={title} text={text} action={download} />;
  }
  return <Pages key={rel} rel={rel} name={name} info={st.info} />;
}

function Pages({ rel, name, info }: { rel: string; name: string; info: PdfInfo }) {
  const count = info.pages;
  const aspect = slotAspect(info);
  const [pane, setPane] = useState<HTMLDivElement | null>(null);
  const [fit, setFit] = useState(true);
  const [width, setWidth] = useState(() => clampWidth(600, aspect));
  const slotH = Math.max(1, Math.round(width * aspect));
  const L = useMemo(() => new Layout(count, slotH), [count, slotH]);
  const [start, setStart] = useState(1);
  const [view, setView] = useState({ y: 0, h: 0 });
  const [page, setPage] = useState(1);
  const [pageText, setPageText] = useState("1");
  const limiter = useMemo(() => new Limiter(), []);
  // Where the view should land once the layout or the band changes: a page and how far into it.
  const anchor = useRef<{ n: number; frac: number } | null>(null);
  const live = useRef({ L, start });
  live.current = { L, start };

  const showPage = (p: number) => {
    setPage(p);
    setPageText(String(p));
  };
  const anchorNow = () => {
    if (!pane || anchor.current) return;
    const { L: l, start: s } = live.current;
    const y = Math.max(0, pane.scrollTop - PAD);
    const n = l.at(s, y);
    anchor.current = { n, frac: Math.min(1, Math.max(0, (y - l.top(s, n)) / l.step)) };
  };

  useLayoutEffect(() => {
    const a = anchor.current;
    if (!pane || !a) return;
    const s = L.keep(start, a.n);
    if (s !== start) return setStart(s); // runs again with the new band
    anchor.current = null;
    pane.scrollTop = PAD + L.top(s, a.n) + a.frac * L.step;
    setView({ y: pane.scrollTop, h: pane.clientHeight });
  }, [L, start, pane]);

  // Fit to width: follows the pane's width until the user zooms.
  useEffect(() => {
    if (!pane) return;
    const apply = () => {
      setView({ y: pane.scrollTop, h: pane.clientHeight });
      if (fit) {
        const w = fitWidth(pane.clientWidth, aspect);
        if (w !== width) {
          anchorNow();
          setWidth(w);
        }
      }
    };
    apply();
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(apply);
    ro?.observe(pane);
    return () => ro?.disconnect();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pane, fit, aspect, width]);

  const zoom = (w: number) => {
    setFit(false);
    if (w === width) return;
    anchorNow();
    setWidth(w);
  };

  const onScroll = () => {
    if (!pane) return;
    const y = Math.max(0, pane.scrollTop - PAD);
    setView({ y: pane.scrollTop, h: pane.clientHeight });
    const atEnd = pane.scrollTop + pane.clientHeight >= pane.scrollHeight - 1;
    const p = currentPage(L, start, y, pane.clientHeight, pane.scrollTop <= 0, atEnd);
    if (p !== page) showPage(p);
    const s = L.keep(start, L.at(start, y));
    if (s !== start && !anchor.current) {
      const n = L.at(start, y);
      anchor.current = { n, frac: Math.min(1, Math.max(0, (y - L.top(start, n)) / L.step)) };
      setStart(s);
    }
  };

  const goTo = (n: number) => {
    showPage(n);
    if (!pane) return;
    const s = L.keep(start, n);
    if (s !== start) {
      anchor.current = { n, frac: 0 };
      setStart(s);
    } else pane.scrollTop = PAD + L.top(s, n);
  };

  const dpr = typeof window === "undefined" ? 1 : window.devicePixelRatio || 1;
  const px = pictureSize(width, slotH, dpr);
  // No picture is asked for before the pane is measured (its first width would be thrown away).
  // While the view waits to land on an anchor (after a jump, a zoom or a new band), the pages are
  // those around where it will land, so no picture is asked for the place it is leaving.
  const pages: number[] = [];
  if (view.h > 0) {
    const a = anchor.current;
    const y = a && L.keep(start, a.n) === start ? L.top(start, a.n) + a.frac * L.step : Math.max(0, view.y - PAD);
    const [first, last] = L.window(start, y, view.h);
    for (let n = first; n <= last; n++) pages.push(n);
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-viewer="pdf" data-pages={count} data-band={`${start}-${L.end(start)}`}>
      <div className="flex shrink-0 flex-wrap items-center gap-1 border-b border-slate-200 bg-slate-50 px-2 py-1 text-xs dark:border-slate-800 dark:bg-slate-900">
        <button className="icon-btn hidden h-7 w-7 sm:inline-flex" onClick={() => goTo(Math.max(1, page - 1))} disabled={page <= 1} aria-label="Previous page" title="Previous page">
          <ChevronLeft size={15} />
        </button>
        <form
          className="flex items-center gap-1"
          onSubmit={(e) => {
            e.preventDefault();
            const n = parsePage(pageText, count);
            if (n) goTo(n);
            else setPageText(String(page));
          }}
        >
          <input
            style={{ width: `${Math.max(3, String(count).length) + 2}ch` }}
            className="h-7 rounded border border-slate-300 bg-white px-1 text-center tabular-nums dark:border-slate-700 dark:bg-slate-950"
            inputMode="numeric"
            value={pageText}
            onChange={(e) => setPageText(e.target.value)}
            onBlur={() => setPageText(String(page))}
            aria-label="Page"
          />
          <span className="whitespace-nowrap text-slate-500 dark:text-slate-400" aria-label="Page count">
            of {count.toLocaleString("en-US")}
          </span>
        </form>
        <button className="icon-btn hidden h-7 w-7 sm:inline-flex" onClick={() => goTo(Math.min(count, page + 1))} disabled={page >= count} aria-label="Next page" title="Next page">
          <ChevronRight size={15} />
        </button>
        <span className="flex-1" />
        <button className="icon-btn h-7 w-7" onClick={() => zoom(zoomStep(width, -1, aspect))} aria-label="Zoom out" title="Zoom out">
          <ZoomOut size={15} />
        </button>
        <span className="w-12 text-center tabular-nums" aria-label="Zoom">
          {zoomPercent(width, info.width)}%
        </span>
        <button className="icon-btn h-7 w-7" onClick={() => zoom(zoomStep(width, 1, aspect))} aria-label="Zoom in" title="Zoom in">
          <ZoomIn size={15} />
        </button>
        <button
          className={"btn h-7 px-2 text-xs " + (fit ? "text-sky-600 dark:text-sky-400" : "")}
          onClick={() => setFit(true)}
          aria-pressed={fit}
          aria-label="Fit to width"
          title="Fit to width"
        >
          <MoveHorizontal size={14} /> <span className="hidden sm:inline">Fit width</span>
        </button>
        <OpenOriginal rel={rel} short />
      </div>
      <div ref={setPane} className="relative min-h-0 flex-1 overflow-auto bg-slate-200 dark:bg-slate-800" onScroll={onScroll} data-pdf-pane>
        <div className="relative mx-auto" style={{ width: width + 2 * PAD, height: L.height(start) + 2 * PAD }}>
          {pages.map((n) => (
            <PageSlot key={n} rel={rel} name={name} n={n} size={px} limiter={limiter} top={PAD + L.top(start, n)} w={width} h={slotH} />
          ))}
        </div>
      </div>
    </div>
  );
}

/** One page's slot: asks for its picture while it is mounted, cancels the request when it is not. */
function PageSlot({ rel, name, n, size, limiter, top, w, h }: { rel: string; name: string; n: number; size: number; limiter: Limiter; top: number; w: number; h: number }) {
  const [src, setSrc] = useState<string | null>(null);
  const [fail, setFail] = useState<PdfWhy | null>(null);
  const url = useRef<string | null>(null);
  const swap = useCallback((next: string | null) => {
    if (url.current) URL.revokeObjectURL(url.current);
    url.current = next;
    setSrc(next);
  }, []);
  useEffect(() => () => swap(null), [swap]);

  useEffect(() => {
    const ctl = new AbortController();
    setFail(null);
    (async () => {
      for (let i = 0; ; i++) {
        const r = await limiter.run(() => getPage(rel, n, size, ctl.signal), ctl.signal);
        if (ctl.signal.aborted) return;
        if (r.ok) return swap(URL.createObjectURL(r.blob));
        if (r.why !== "busy" || i >= BUSY_TRIES) return setFail(r.why);
        await wait(BUSY_WAIT, ctl.signal);
      }
    })().catch(() => !ctl.signal.aborted && setFail("broken"));
    return () => ctl.abort();
  }, [rel, n, size, limiter, swap]);

  return (
    <div
      className="absolute flex items-center justify-center overflow-hidden bg-white shadow dark:bg-slate-100"
      style={{ top, left: PAD, width: w, height: h }}
      data-page-slot={n}
      data-page-state={fail ? "failed" : src ? "shown" : "loading"}
    >
      {src && <img src={src} alt={`${name}, page ${n}`} className="h-full w-full object-contain" draggable={false} decoding="async" />}
      {!src && !fail && <span className="text-xs text-slate-400">Page {n.toLocaleString("en-US")}</span>}
      {fail && <span className="px-3 text-center text-xs text-slate-500">Page {n.toLocaleString("en-US")}: {pageFailText(fail)}</span>}
    </div>
  );
}
