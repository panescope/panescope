import { useCallback, useEffect, useRef, useState } from "react";
import { getInstance, machineName } from "../state/instance";
import { Terminal } from "@xterm/xterm";
import { ClipboardCopy, ClipboardPaste, Keyboard, Maximize, Maximize2, Minimize2, Minus, MoveHorizontal, Plus, RotateCw, Ruler, ScanLine, X } from "lucide-react";
import { transport, WS_OPEN, type SocketLike } from "../api/transport";
import { lastWhoAmI, type WhoAmI } from "../api/whoami";
import { idNum, serverQuery, splitKey, type Pane, type Session, type TermMsg } from "../api/types";
import { clampGrid, followX, PAN_FONT, PIN_LIMITS, resolveMode, SIZE_PRESETS, type TermMode } from "../lib/termGeometry";
import { cellSize, gridAt, largestFittingFont } from "../lib/cellMeasure";
import { attachSwipeScroll } from "../lib/touchScroll";
import { storageGet, storageSet } from "../lib/storage";
import { NEWLINE, osc52Text, termKeyAction, WORD_BACK, WORD_FWD } from "../lib/termKeys";
import { disposeLater, TERM_FONT, TERM_THEME } from "./termTheme";
export type { TermMode };
import { QuickInput } from "./QuickInput";
import { TermStatusBar } from "./TermStatusBar";
import { StatusChip } from "./StatusChip";
import { addr } from "../api/address";
import { machineCloseText } from "../api/machines";

type ConnState =
  | { s: "connecting" }
  | { s: "ready"; session: string }
  | { s: "closed"; message: string; code: number };

export function closeMessage(code: number, reason: string | null, who: WhoAmI | null = lastWhoAmI()): string {
  const viaHub = machineCloseText(code, reason); // a machine shown through its hub: offline, update needed, …
  if (viaHub) return viaHub;
  switch (code) {
    case 1000:
      return reason || "Terminal closed.";
    case 4404:
      return "This pane no longer exists.";
    case 4403:
      return "Not allowed: panescope-* sessions are off limits, or the limit of 8 concurrent terminals is reached.";
    case 1011:
      return "The backend hit an internal error.";
    case 1008:
      return refusedMessage(who);
    case 1006:
      return `Connection lost (${machineName(getInstance())} or the tunnel unreachable?).`;
    case 4503:
      return "tmux is missing or older than 3.8: terminals are off (see the Sessions view).";
    default:
      return reason || `Connection closed (code ${code}).`;
  }
}

/** 1008 = the auth gate refused or closed the socket: the cause depends on the auth mode. */
function refusedMessage(who: WhoAmI | null): string {
  if (who?.mode !== "standalone") return "Rejected by the backend (secret/origin check). Try signing in again.";
  if (who.via === "google") return "Your Google session ended. Reload to sign in again.";
  return "This device's certificate is no longer accepted (revoked or expired).";
}

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    ta.remove();
    return ok;
  }
}

/** Track the visual viewport (on-screen keyboard) so the terminal stays above it. */
function useVisualViewport(): { height: number; top: number } | null {
  const [vv, setVv] = useState<{ height: number; top: number } | null>(null);
  useEffect(() => {
    const v = window.visualViewport;
    if (!v) return;
    const fn = () => setVv({ height: v.height, top: v.offsetTop });
    fn();
    v.addEventListener("resize", fn);
    v.addEventListener("scroll", fn);
    return () => {
      v.removeEventListener("resize", fn);
      v.removeEventListener("scroll", fn);
    };
  }, []);
  return vv;
}

type Props = {
  pane: Pane;
  /** The pane's own size (Pane.width × Pane.height, live from snapshot/panes events). */
  paneGeo: { cols: number; rows: number };
  mode: TermMode;
  panFont: number | null;
  onMode: (m: TermMode) => void;
  onPanFont: (f: number | null) => void;
  onClose: () => void;
  /** The pane's session (for the status bar) and the backend's hostname. */
  session: Session | null;
  host: string | null;
  /** Switch this terminal to another pane (status-bar window list). */
  onOpenPane: (paneId: string) => void;
};

const isPhone = () => window.innerWidth < 768;
const defaultPanFont = () => (isPhone() ? PAN_FONT.phone : PAN_FONT.desktop);
const NEXT_MODE: Record<TermMode, TermMode> = { auto: "fit", fit: "pan", pan: "auto" };
const MODE_LABEL: Record<TermMode, string> = {
  auto: "Size: auto (fit if readable, else pan)",
  fit: "Size: fit the whole window",
  pan: "Size: readable font, pan/scroll",
};

/**
 * Interactive terminal on exactly one pane over /ws/term/<n> (D23). The browser
 * never sizes tmux: the xterm is exactly the pane's cols × rows (`ready`, then every
 * `size` frame; Pane.width/height before `ready`) and is shown either scaled to fit
 * the box ("fit") or at a readable font in a scroll container that follows the
 * cursor ("pan"). "auto" picks fit when the fitted font is readable (≥ 8 px), else
 * pan — a 200-col pane on a phone pans. Resize frames are still sent (the backend
 * accepts and ignores them); nothing depends on them.
 */
export function FullTerminal({ pane, paneGeo, mode, panFont, onMode, onPanFont, onClose, session, host, onOpenPane }: Props) {
  const hostRef = useRef<HTMLDivElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const termRef = useRef<Terminal | null>(null);
  const wsRef = useRef<SocketLike | null>(null);
  const [conn, setConn] = useState<ConnState>({ s: "connecting" });
  const [gen, setGen] = useState(0); // bump to reconnect
  const [showKeys, setShowKeys] = useState(() => window.matchMedia?.("(pointer: coarse)").matches ?? false);
  const [flash, setFlash] = useState<string | null>(null);
  const [eff, setEff] = useState<"fit" | "pan">("fit");
  // Explicit tmux window size held by this terminal (null = automatic, follows the other tmux clients).
  const [pinned, setPinned] = useState<{ cols: number; rows: number } | null>(null);
  const [showSize, setShowSize] = useState(false);
  const [sizeIn, setSizeIn] = useState({ cols: "", rows: "" });
  const vv = useVisualViewport();
  const isSmall = typeof window !== "undefined" && window.matchMedia?.("(max-width: 767px)").matches;
  const pf = panFont ?? defaultPanFont();
  // The bridge's `ready`/`size` report; the model's Pane size until then.
  const [server, setServer] = useState<{ cols: number; rows: number } | null>(null);
  const geo = termSize(paneGeo, server);
  // A newer size from snapshot/panes events supersedes the bridge's last report.
  useEffect(() => setServer(null), [paneGeo.cols, paneGeo.rows]);
  const cfgRef = useRef({ mode, geo, pf });
  cfgRef.current = { mode, geo, pf };
  const userScrollAt = useRef(0);
  const ourScroll = useRef(false);

  /** Keep the cursor in view in pan mode (unless the user panned in the last 4 s). */
  const follow = useCallback((force = false) => {
    const term = termRef.current;
    const box = boxRef.current;
    const screen = hostRef.current?.querySelector<HTMLElement>(".xterm-screen");
    if (!term || !box || !screen || !term.cols || !term.rows) return;
    if (!force && Date.now() - userScrollAt.current < 4000) return;
    // Hidden cursor (top, htop, …): its position means nothing; leave the view alone.
    // xterm has no public API for DECTCEM; the private one is optional here.
    const core = (term as unknown as { _core?: { coreService?: { isCursorHidden?: boolean } } })._core;
    if (core?.coreService?.isCursorHidden) return;
    const cw = screen.offsetWidth / term.cols;
    const ch = screen.offsetHeight / term.rows;
    const buf = term.buffer.active;
    const x = followX(box.scrollLeft, box.clientWidth, box.scrollWidth, (buf.cursorX + 0.5) * cw, cw * 6);
    const y = followX(box.scrollTop, box.clientHeight, box.scrollHeight, (buf.cursorY + 0.5) * ch, ch * 3);
    if (x == null && y == null) return;
    ourScroll.current = true;
    box.scrollTo({ left: x ?? box.scrollLeft, top: y ?? box.scrollTop });
    requestAnimationFrame(() => (ourScroll.current = false));
  }, []);

  /**
   * Size the xterm to the window, then scale the font (fit) or use a readable one (pan).
   *
   * Fit is *calculated*, not found by trial and error on the live terminal: each
   * candidate font's cell is measured off-screen the way xterm does (lib/cellMeasure),
   * the largest font whose grid fits is set once, and two frames later the rendered
   * size is checked (stepping down 0.2 px only if the measurement was off). Hinted
   * fonts (Consolas on Windows) grow in steps, and the old "estimate, shrink, let the
   * ResizeObserver restart it" loop oscillated forever there (Chrome on
   * Windows). While a layout is being applied, and once it has settled and fits, resize
   * events for the same layout key are ignored: they are our own font change echoing.
   */
  const settledRef = useRef<string | null>(null);
  const busyRef = useRef<string | null>(null);
  const effRef = useRef(eff);
  effRef.current = eff;
  const runRef = useRef(0);
  const relayout = useCallback(() => {
    const term = termRef.current;
    const host = hostRef.current;
    const box = boxRef.current;
    if (!term || !host || !box) return;
    const { geo: g } = cfgRef.current;
    if (g && (term.cols !== g.cols || term.rows !== g.rows)) term.resize(g.cols, g.rows);
    const measure = () => {
      const screen = host.querySelector<HTMLElement>(".xterm-screen");
      return { w: screen?.offsetWidth ?? 0, h: screen?.offsetHeight ?? 0 };
    };
    const avail = { w: box.clientWidth - 8, h: box.clientHeight - 8 };
    const { mode: m, pf: pfont } = cfgRef.current;
    const key = `${term.cols}x${term.rows}|${avail.w}x${avail.h}|${m}|${pfont}`;
    const fits = (sz: { w: number; h: number }) => sz.w <= avail.w + 0.5 && sz.h <= avail.h + 0.5;
    if (busyRef.current === key) return; // being applied right now
    if (settledRef.current === key) {
      const sz = measure();
      if (effRef.current === "pan" || (sz.w && fits(sz))) return; // our own font change echoing back
    }
    if (avail.w <= 0 || avail.h <= 0) return;
    const run = ++runRef.current;
    busyRef.current = key;
    settledRef.current = null;
    const setFont = (f: number) => {
      if (Math.abs((term.options.fontSize ?? 14) - f) >= 0.05) term.options.fontSize = f;
    };
    const family = term.options.fontFamily || TERM_FONT;
    const best = largestFittingFont((f) => cellSize(family, f), { cols: term.cols, rows: term.rows }, avail);
    const e = resolveMode(m, best);
    setEff(e);
    setFont(e === "fit" ? best : pfont);
    let nudges = 0;
    const verify = () => {
      if (run !== runRef.current) return;
      const sz = measure();
      if (e === "fit" && sz.w && !fits(sz) && nudges++ < 6) {
        setFont(Math.max(3, Math.round(((term.options.fontSize ?? 14) - 0.2) * 10) / 10));
        requestAnimationFrame(() => requestAnimationFrame(verify));
        return;
      }
      busyRef.current = null;
      settledRef.current = key;
      if (e === "pan") follow(true);
    };
    requestAnimationFrame(() => requestAnimationFrame(verify));
  }, [follow]);

  const sendCtl = useCallback((obj: object) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WS_OPEN) ws.send(JSON.stringify(obj));
  }, []);
  const setWindowSize = useCallback(
    (cols: number, rows: number) => {
      const g = clampGrid(cols, rows);
      setSizeIn({ cols: String(g.cols), rows: String(g.rows) });
      sendCtl({ t: "set_size", ...g });
    },
    [sendCtl],
  );
  /** "Fit my screen": the cols × rows that fill this terminal box at the readable font. */
  const fitMyScreen = useCallback(() => {
    const term = termRef.current;
    const box = boxRef.current;
    if (!term || !box) return;
    const cell = cellSize(term.options.fontFamily || TERM_FONT, cfgRef.current.pf);
    const g = gridAt(cell, { w: box.clientWidth - 8, h: box.clientHeight - 8 });
    if (g) setWindowSize(g.cols, g.rows);
  }, [setWindowSize]);

  const toast = useCallback((m: string) => {
    setFlash(m);
    setTimeout(() => setFlash((f) => (f === m ? null : f)), 1800);
  }, []);

  const doCopy = useCallback(async () => {
    const sel = termRef.current?.getSelection() ?? "";
    if (!sel) return toast("Select text first");
    toast((await copyText(sel)) ? "Copied" : "Copy failed");
  }, [toast]);

  const doPaste = useCallback(async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) termRef.current?.paste(text);
      termRef.current?.focus();
    } catch {
      toast("Clipboard blocked — use Ctrl+V or the input box");
    }
  }, [toast]);

  // Terminal instance (once).
  useEffect(() => {
    const host = hostRef.current!;
    const term = new Terminal({
      scrollback: 5000,
      cursorBlink: true,
      fontSize: defaultPanFont(),
      fontFamily: TERM_FONT,
      theme: TERM_THEME,
      allowProposedApi: false,
      macOptionIsMeta: true,
      rightClickSelectsWord: true,
    });
    term.open(host);
    termRef.current = term;
    relayout();
    const enc = new TextEncoder();
    const send = (b: Uint8Array) => {
      const ws = wsRef.current;
      if (ws && ws.readyState === WS_OPEN) ws.send(b);
    };
    const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
    // Shift+Enter → newline, Ctrl+Backspace/Delete → delete a word, Ctrl+C with a selection → copy, Ctrl+V → native paste (lib/termKeys).
    term.attachCustomKeyEventHandler((e) => {
      const action = termKeyAction(e, term.hasSelection(), isMac);
      if (!action) return true;
      if (e.type !== "keydown") return action === "paste"; // swallow the keypress of a handled key
      if (action === "newline" || action === "wordBack" || action === "wordFwd") {
        e.preventDefault();
        send(enc.encode(action === "newline" ? NEWLINE : action === "wordBack" ? WORD_BACK : WORD_FWD));
        return false;
      }
      if (action === "copy") {
        e.preventDefault();
        const sel = term.getSelection();
        if (sel) {
          void copyText(sel).then((ok) => toast(ok ? "Copied" : "Copy failed"));
          term.clearSelection();
        }
        return false;
      }
      // paste: let the browser's native paste reach xterm's textarea (bracketed paste).
      return false;
    });
    // Apps (Claude Code, Codex) copy their own mouse selection with OSC 52.
    const osc = term.parser.registerOscHandler(52, (data) => {
      const text = osc52Text(data);
      if (text) void copyText(text).then((ok) => toast(ok ? "Copied" : "Copy blocked by the browser — Shift+drag, then Ctrl+C"));
      return true;
    });
    const d1 = term.onData((d) => send(enc.encode(d)));
    const d2 = term.onBinary((d) => {
      const b = new Uint8Array(d.length);
      for (let i = 0; i < d.length; i++) b[i] = d.charCodeAt(i) & 0xff;
      send(b);
    });
    // Phone: vertical swipes scroll full-screen apps (Claude Code etc.), see touchScroll.ts.
    const detachSwipe = attachSwipeScroll(host, {
      lineHeight: () => {
        const scr = host.querySelector(".xterm-screen");
        return scr ? scr.getBoundingClientRect().height / Math.max(1, term.rows) : 16;
      },
      box: () => boxRef.current,
    });
    term.focus();
    return () => {
      detachSwipe();
      osc.dispose();
      d1.dispose();
      d2.dispose();
      disposeLater(term);
      termRef.current = null;
    };
  }, []);

  // Websocket (re)connect.
  useEffect(() => {
    const term = termRef.current;
    if (!term) return;
    setConn({ s: "connecting" });
    if (gen > 0) term.reset();
    // The bytes are rendered for the pane's exact size: resize the xterm right away
    // (before the next frame is written), then let React/relayout catch up on the font.
    const applySize = (cols: unknown, rows: unknown) => {
      if (typeof cols !== "number" || typeof rows !== "number" || cols < 1 || rows < 1) return;
      const c = Math.min(500, cols);
      const r = Math.min(500, rows);
      if (term.cols !== c || term.rows !== r) term.resize(c, r);
      setServer({ cols: c, rows: r });
    };
    let followTimer: ReturnType<typeof setTimeout> | null = null;
    const scheduleFollow = () => {
      if (followTimer) return;
      followTimer = setTimeout(() => {
        followTimer = null;
        follow();
      }, 250);
    };
    const ws = transport().socket(addr(`/ws/term/${idNum(pane.id)}?cols=${term.cols}&rows=${term.rows}${serverQuery(pane.id, "&")}`));
    ws.binaryType = "arraybuffer";
    wsRef.current = ws;
    let closedByUs = false;
    let exitReason: string | null = null;
    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        let m: TermMsg | null = null;
        try {
          m = JSON.parse(ev.data) as TermMsg;
        } catch {
          return;
        }
        if (m.t === "ready") {
          setConn({ s: "ready", session: m.session });
          applySize(m.cols, m.rows);
          // Re-send our size in case it changed while connecting.
          ws.send(JSON.stringify({ t: "resize", cols: term.cols, rows: term.rows }));
        } else if (m.t === "size") {
          applySize(m.cols, m.rows);
        } else if (m.t === "pinned") {
          setPinned(m.cols != null && m.rows != null ? { cols: m.cols, rows: m.rows } : null);
        } else if (m.t === "error") {
          setFlash(m.msg);
        } else if (m.t === "exit") exitReason = m.reason;
        return;
      }
      const data = ev.data instanceof ArrayBuffer ? new Uint8Array(ev.data) : null;
      if (data) term.write(data, scheduleFollow);
    };
    ws.onclose = (ev) => {
      if (closedByUs) return;
      wsRef.current = null;
      setConn({ s: "closed", code: ev.code, message: exitReason ? `Exited: ${exitReason}` : closeMessage(ev.code, ev.reason) });
    };
    ws.onerror = () => {
      /* onclose follows */
    };
    const sizeSub = term.onResize(({ cols, rows }) => {
      if (ws.readyState === WS_OPEN) ws.send(JSON.stringify({ t: "resize", cols, rows }));
    });
    return () => {
      closedByUs = true;
      if (followTimer) clearTimeout(followTimer);
      sizeSub.dispose();
      ws.onclose = ws.onmessage = ws.onerror = null;
      try {
        ws.close(1000);
      } catch {
        /* ignore */
      }
      if (wsRef.current === ws) wsRef.current = null;
    };
  }, [pane.id, gen, follow]);

  // Follow the pane's size (snapshot/panes events), the mode and the pan font.
  useEffect(() => {
    relayout();
  }, [mode, pf, geo?.cols, geo?.rows, relayout]);

  // Remember manual panning so cursor-follow does not fight the user.
  useEffect(() => {
    const box = boxRef.current;
    if (!box) return;
    const onScroll = () => {
      if (!ourScroll.current) userScrollAt.current = Date.now();
    };
    box.addEventListener("scroll", onScroll, { passive: true });
    return () => box.removeEventListener("scroll", onScroll);
  }, []);

  // Re-layout on container size changes (debounced through rAF).
  useEffect(() => {
    const host = hostRef.current;
    const box = boxRef.current;
    if (!host || !box || typeof ResizeObserver === "undefined") return;
    let raf = 0;
    const ro = new ResizeObserver(() => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(relayout);
    });
    ro.observe(box);
    // The rendered screen changes size on font/cell measurement too (late font load).
    const screen = host.querySelector(".xterm-screen");
    if (screen) ro.observe(screen);
    return () => {
      cancelAnimationFrame(raf);
      ro.disconnect();
    };
  }, [relayout]);

  // Desktop: the dialog can fill the whole browser window (remembered per device).
  // Phones are always full screen. The ResizeObserver above re-fits the terminal.
  const [fullWin, setFullWin] = useState(() => storageGet(FULL_WINDOW_KEY) === "1");
  const toggleFullWin = () =>
    setFullWin((v) => {
      storageSet(FULL_WINDOW_KEY, v ? "0" : "1");
      return !v;
    });

  const containerStyle: React.CSSProperties =
    isSmall && vv ? { height: vv.height, top: vv.top } : {};

  return (
    <div className={"fixed inset-0 z-40 flex items-stretch justify-center bg-black/60 " + (fullWin ? "" : "md:items-center md:p-6")} role="dialog" aria-modal="true" aria-label={`Terminal ${pane.target}`}>
      <div
        className={
          "term-shell fixed inset-x-0 top-0 flex h-[100dvh] flex-col bg-white shadow-2xl dark:bg-slate-900 md:static " +
          (fullWin ? "md:w-full" : "md:h-[88vh] md:w-[min(1400px,94vw)] md:rounded-xl md:border md:border-slate-300 dark:md:border-slate-700")
        }
        data-full-window={fullWin ? "1" : "0"}
        style={containerStyle}
      >
        <div className="flex items-center gap-2 border-b border-slate-200 px-2 py-1.5 dark:border-slate-800">
          <StatusChip pane={pane} compact />
          <div className="min-w-0 flex-1">
            <div className="truncate font-mono text-sm font-semibold">
              {splitKey(pane.id).server && <span className="font-normal opacity-70">{splitKey(pane.id).server} · </span>}
              {pane.target}
            </div>
            <div className="hidden truncate text-[11px] text-slate-500 sm:block">
              {pinned
                ? `This pane only — window size set to ${pinned.cols}×${pinned.rows} from here (other tmux clients see it too) until you close this terminal.`
                : "This pane only — what other tmux clients see is not changed. Keys go to the pane (no C-b …). Shift+Enter = new line · Shift+drag selects, Ctrl+C copies."}
            </div>
          </div>
          <span
            className={
              "hidden rounded px-1.5 py-0.5 text-[11px] sm:inline " +
              (conn.s === "ready"
                ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300"
                : conn.s === "connecting"
                  ? "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300"
                  : "bg-red-100 text-red-800 dark:bg-red-900/40 dark:text-red-300")
            }
          >
            {conn.s === "ready" ? "live" : conn.s === "connecting" ? "connecting…" : "closed"}
          </span>
          <button
            type="button"
            onClick={() => onMode(NEXT_MODE[mode])}
            title={`${MODE_LABEL[mode]} — click to change`}
            aria-label={MODE_LABEL[mode]}
            className="inline-flex h-9 shrink-0 items-center gap-1 rounded-md px-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            {eff === "fit" ? <Maximize size={16} /> : <MoveHorizontal size={16} />}
            <span className="w-7 text-left">{mode === "auto" ? "auto" : eff}</span>
          </button>
          <IconBtn label="Copy selection (Ctrl+C with a selection; Shift+drag to select inside Claude Code/Codex)" onClick={doCopy} className="hidden sm:inline-flex">
            <ClipboardCopy size={18} />
          </IconBtn>
          <IconBtn label="Paste (Ctrl+V)" onClick={doPaste}>
            <ClipboardPaste size={18} />
          </IconBtn>
          {pinned && (
            <button
              type="button"
              onClick={() => setShowSize(true)}
              title="Window size set from the browser; returns to automatic when this terminal closes"
              className="hidden rounded bg-amber-100 px-1.5 py-0.5 font-mono text-[11px] text-amber-900 dark:bg-amber-900/40 dark:text-amber-200 sm:inline"
            >
              {pinned.cols}×{pinned.rows}
            </button>
          )}
          <IconBtn label="Window size" onClick={() => setShowSize((v) => !v)} active={showSize || !!pinned}>
            <Ruler size={18} />
          </IconBtn>
          <IconBtn label="Quick keys" onClick={() => setShowKeys((v) => !v)} active={showKeys}>
            <Keyboard size={18} />
          </IconBtn>
          <IconBtn label={fullWin ? "Restore window size" : "Fill the browser window"} onClick={toggleFullWin} active={fullWin} className="hidden md:inline-flex">
            {fullWin ? <Minimize2 size={18} /> : <Maximize2 size={18} />}
          </IconBtn>
          <IconBtn label="Close terminal" onClick={onClose}>
            <X size={20} />
          </IconBtn>
        </div>
        {showSize && (
          <div className="flex flex-wrap items-center gap-1.5 border-b border-slate-200 px-2 py-1.5 text-xs dark:border-slate-800">
            <span className="font-medium text-slate-600 dark:text-slate-300">Window size</span>
            {SIZE_PRESETS.map((p) => (
              <button
                key={`${p.cols}x${p.rows}`}
                type="button"
                onClick={() => setWindowSize(p.cols, p.rows)}
                className={
                  "rounded-md border px-2 py-1 font-mono " +
                  (pinned?.cols === p.cols && pinned?.rows === p.rows
                    ? "border-sky-500 bg-sky-50 text-sky-800 dark:bg-sky-900/40 dark:text-sky-200"
                    : "border-slate-300 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800")
                }
              >
                {p.cols}×{p.rows}
              </button>
            ))}
            <form
              className="flex items-center gap-1"
              onSubmit={(e) => {
                e.preventDefault();
                setWindowSize(Number(sizeIn.cols), Number(sizeIn.rows));
              }}
            >
              <input
                aria-label="Columns"
                inputMode="numeric"
                placeholder={String(geo?.cols ?? "cols")}
                value={sizeIn.cols}
                onChange={(e) => setSizeIn((v) => ({ ...v, cols: e.target.value.replace(/\D/g, "") }))}
                className="w-14 rounded-md border border-slate-300 bg-transparent px-1.5 py-1 font-mono dark:border-slate-700"
              />
              <span>×</span>
              <input
                aria-label="Rows"
                inputMode="numeric"
                placeholder={String(geo?.rows ?? "rows")}
                value={sizeIn.rows}
                onChange={(e) => setSizeIn((v) => ({ ...v, rows: e.target.value.replace(/\D/g, "") }))}
                className="w-12 rounded-md border border-slate-300 bg-transparent px-1.5 py-1 font-mono dark:border-slate-700"
              />
              <button
                type="submit"
                disabled={!sizeIn.cols || !sizeIn.rows}
                className="rounded-md bg-sky-600 px-2 py-1 font-medium text-white disabled:opacity-40"
              >
                Set
              </button>
            </form>
            <button
              type="button"
              onClick={fitMyScreen}
              className="rounded-md border border-slate-300 px-2 py-1 hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800"
            >
              Fit my screen
            </button>
            <button
              type="button"
              onClick={() => sendCtl({ t: "auto_size" })}
              disabled={!pinned}
              className="rounded-md border border-slate-300 px-2 py-1 hover:bg-slate-100 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800"
            >
              Auto
            </button>
            <span className="basis-full text-[11px] text-slate-500">
              {pinned
                ? `Set to ${pinned.cols}×${pinned.rows} for other tmux clients too · back to automatic when you close this terminal (or press Auto).`
                : `One size per tmux window: this also changes what other tmux clients see, until you close this terminal. Limits ${PIN_LIMITS.cols[0]}–${PIN_LIMITS.cols[1]} × ${PIN_LIMITS.rows[0]}–${PIN_LIMITS.rows[1]}.`}
            </span>
          </div>
        )}
        <div className="relative min-h-0 flex-1 bg-[#0b0f14]">
          <div
            ref={boxRef}
            className={"term-box absolute inset-0 p-1 " + (eff === "pan" ? "term-pan overflow-auto" : "overflow-hidden")}
          >
            <div ref={hostRef} className={"term-host " + (eff === "pan" ? "w-max" : "flex h-full w-full items-start justify-center")} />
          </div>
          {eff === "pan" && (
            <div className="absolute bottom-2 right-3 flex overflow-hidden rounded-md border border-slate-600/60 bg-slate-900/85 text-slate-200 shadow">
              <button type="button" className="inline-flex h-8 w-9 items-center justify-center hover:bg-slate-700" aria-label="Smaller font" title="Smaller font" onClick={() => onPanFont(Math.max(6, pf - 1))}>
                <Minus size={15} />
              </button>
              <span className="inline-flex w-8 items-center justify-center text-[11px] tabular-nums">{pf}px</span>
              <button type="button" className="inline-flex h-8 w-9 items-center justify-center hover:bg-slate-700" aria-label="Larger font" title="Larger font" onClick={() => onPanFont(Math.min(24, pf + 1))}>
                <Plus size={15} />
              </button>
              <button type="button" className="inline-flex h-8 w-9 items-center justify-center border-l border-slate-600/60 hover:bg-slate-700" aria-label="Jump to cursor" title="Jump to cursor" onClick={() => follow(true)}>
                <ScanLine size={15} />
              </button>
            </div>
          )}
          {conn.s === "closed" && (
            <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-black/70 p-6 text-center text-slate-100">
              <p className="max-w-md text-sm">{conn.message}</p>
              <div className="flex gap-2">
                {conn.code !== 4404 && (
                  <button className="btn-primary" onClick={() => setGen((g) => g + 1)}>
                    <RotateCw size={16} /> Reconnect
                  </button>
                )}
                <button className="btn" onClick={onClose}>
                  Close
                </button>
              </div>
            </div>
          )}
          {flash && (
            <div className="pointer-events-none absolute left-1/2 top-3 -translate-x-1/2 rounded bg-slate-800 px-3 py-1 text-xs text-white shadow">
              {flash}
            </div>
          )}
        </div>
        <TermStatusBar session={session} paneId={pane.id} host={host} onOpenPane={onOpenPane} />
        {showKeys && (
          <div className="border-t border-slate-200 p-2 pb-[max(0.5rem,env(safe-area-inset-bottom))] dark:border-slate-800">
            <QuickInput paneId={pane.id} />
          </div>
        )}
      </div>
    </div>
  );
}

const FULL_WINDOW_KEY = "panescope.term.fullWindow";

function IconBtn({ label, onClick, children, active, className = "inline-flex" }: { label: string; onClick: () => void; children: React.ReactNode; active?: boolean; className?: string }) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      onClick={onClick}
      className={
        className + " h-9 w-9 shrink-0 items-center justify-center rounded-md text-slate-600 hover:bg-slate-100 dark:text-slate-300 dark:hover:bg-slate-800 " +
        (active ? "bg-slate-100 dark:bg-slate-800" : "")
      }
    >
      {children}
    </button>
  );
}

/** xterm size: the bridge's last `ready`/`size` report, else the model's Pane size. */
export function termSize(paneGeo: { cols: number; rows: number }, server: { cols: number; rows: number } | null): { cols: number; rows: number } | null {
  const ok = (g: { cols: number; rows: number } | null) => !!g && g.cols > 0 && g.rows > 0;
  if (ok(server)) return server;
  return ok(paneGeo) ? paneGeo : null;
}
