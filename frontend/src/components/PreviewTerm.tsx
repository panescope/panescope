import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Terminal } from "@xterm/xterm";
import type { PaneStreams } from "../state/streams";
import { disposeLater, TERM_FONT, TERM_THEME } from "./termTheme";

/** Last visible text per pane, kept when a preview is disposed (cheap placeholder). */
export const lastText = new Map<string, string>();

type Props = { paneId: string; cols: number; rows: number; streams: PaneStreams; zoom?: boolean };

/**
 * Read-only xterm with exactly the pane's cols×rows (D25), scaled with a CSS
 * transform to fit the box (letterboxed). Fed by PaneStreams (reset + output,
 * batched per animation frame). Recreated when cols/rows change.
 */
export function PreviewTerm({ paneId, cols, rows, streams, zoom = false }: Props) {
  const boxRef = useRef<HTMLDivElement>(null);
  const hostRef = useRef<HTMLDivElement>(null);
  const [natural, setNatural] = useState<{ w: number; h: number } | null>(null);
  const [box, setBox] = useState<{ w: number; h: number } | null>(null);
  const [hasData, setHasData] = useState(() => streams.has(paneId));
  const [cursorRow, setCursorRow] = useState<number | null>(null);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const c = Math.max(2, Math.min(cols || 80, 1000));
    const r = Math.max(1, Math.min(rows || 24, 500));
    const term = new Terminal({
      cols: c,
      rows: r,
      scrollback: 200,
      disableStdin: true,
      cursorBlink: false,
      cursorInactiveStyle: "block",
      fontSize: 12,
      lineHeight: 1,
      fontFamily: TERM_FONT,
      theme: TERM_THEME,
      allowTransparency: false,
      drawBoldTextInBrightColors: true,
      screenReaderMode: false,
    });
    term.open(host);
    term.textarea?.setAttribute("tabindex", "-1");
    term.textarea?.setAttribute("aria-hidden", "true");

    const screen = host.querySelector<HTMLElement>(".xterm-screen");
    const measure = () => {
      const w = screen?.offsetWidth ?? 0;
      const h = screen?.offsetHeight ?? 0;
      if (w > 0 && h > 0) setNatural((p) => (p && p.w === w && p.h === h ? p : { w, h }));
    };
    measure();
    const ro = typeof ResizeObserver !== "undefined" && screen ? new ResizeObserver(measure) : null;
    if (ro && screen) ro.observe(screen);

    let gotData = streams.has(paneId);
    let raf = 0;
    const trackCursor = () => {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        setCursorRow(term.buffer.active.cursorY);
      });
    };
    const detach = streams.attach(paneId, {
      reset(bytes) {
        term.reset();
        term.write(bytes, trackCursor);
        if (!gotData) {
          gotData = true;
          setHasData(true);
        }
      },
      write(bytes) {
        term.write(bytes, trackCursor);
      },
    });

    return () => {
      try {
        const buf = term.buffer.active;
        const lines: string[] = [];
        for (let i = 0; i < term.rows; i++) lines.push(buf.getLine(buf.viewportY + i)?.translateToString(true) ?? "");
        while (lines.length && !lines[lines.length - 1]) lines.pop();
        if (lines.length) lastText.set(paneId, lines.join("\n"));
      } catch {
        /* ignore */
      }
      detach();
      cancelAnimationFrame(raf);
      ro?.disconnect();
      disposeLater(term);
    };
  }, [paneId, cols, rows, streams]);

  useLayoutEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const fn = () => setBox({ w: el.clientWidth, h: el.clientHeight });
    fn();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(fn);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  let style: React.CSSProperties = { visibility: "hidden" };
  if (natural && box && box.w > 0 && box.h > 0) {
    const t = previewTransform(natural, box, rows || 24, cursorRow, zoom);
    style = { transform: `translate(${t.x}px, ${t.y}px) scale(${t.scale})` };
  }

  return (
    <div ref={boxRef} className="preview-box absolute inset-0 overflow-hidden" aria-hidden="true">
      <div ref={hostRef} className="preview-host absolute left-0 top-0 origin-top-left" style={style} />
      {!hasData && (
        <div className="absolute inset-0 flex items-center justify-center text-xs text-slate-500">connecting…</div>
      )}
    </div>
  );
}

/** Font size (px) the preview xterm renders at before scaling. */
export const PREVIEW_FONT = 12;
/** Smallest on-screen font in zoomed previews. */
export const ZOOM_MIN_FONT = 7;

/**
 * Scale + offset of a preview inside its card. Whole: letterboxed fit. Zoomed:
 * never below ZOOM_MIN_FONT; the overflow is cropped, anchored left and so that
 * the cursor row (where prompts and agent input boxes live) sits in the lower
 * part of the card.
 */
export function previewTransform(
  natural: { w: number; h: number },
  box: { w: number; h: number },
  rows: number,
  cursorRow: number | null,
  zoom: boolean,
): { scale: number; x: number; y: number } {
  const fit = Math.min(box.w / natural.w, box.h / natural.h);
  const minScale = ZOOM_MIN_FONT / PREVIEW_FONT;
  if (!zoom || fit >= minScale) {
    return { scale: fit, x: Math.max(0, (box.w - natural.w * fit) / 2), y: Math.max(0, (box.h - natural.h * fit) / 2) };
  }
  const scale = minScale;
  const w = natural.w * scale;
  const h = natural.h * scale;
  const x = w <= box.w ? (box.w - w) / 2 : 0;
  if (h <= box.h) return { scale, x, y: (box.h - h) / 2 };
  const rowH = h / Math.max(1, rows);
  const cy = cursorRow == null ? rows - 1 : cursorRow;
  // Put the cursor row ~80 % down the card, clamped to the content.
  const y = Math.min(0, Math.max(box.h - h, box.h * 0.8 - (cy + 1) * rowH));
  return { scale, x, y };
}
