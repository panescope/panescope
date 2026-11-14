import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { SendHorizontal } from "lucide-react";
import { api, errorText } from "../api/client";
import type { NamedKey } from "../api/types";
import { storageGet, storageSet } from "../lib/storage";

const HELPERS: { label: string; key: NamedKey; title?: string }[] = [
  { label: "⏎", key: "Enter", title: "Enter" },
  { label: "⇧⏎", key: "C-j", title: "New line in the agent's prompt (Shift+Enter / Ctrl+J)" },
  { label: "Esc", key: "Escape" },
  { label: "^C", key: "C-c", title: "Ctrl-C" },
  { label: "Tab", key: "Tab" },
  { label: "⇧Tab", key: "BTab", title: "Shift+Tab (Claude Code: cycle modes)" },
  { label: "↑", key: "Up" },
  { label: "↓", key: "Down" },
  { label: "←", key: "Left" },
  { label: "→", key: "Right" },
  { label: "y", key: "y" },
  { label: "n", key: "n" },
  { label: "1", key: "1" },
  { label: "2", key: "2" },
  { label: "3", key: "3" },
];

const MAX_H = 168; // ~7 lines, then the box scrolls
const LONG_PRESS_MS = 450;
const draftKey = (paneId: string) => `panescope.compose.${paneId}`;

/** Phones/tablets: Enter in the box is a line break and only the button sends. */
function isTouchDevice(): boolean {
  if (typeof window === "undefined") return false;
  const mq = (q: string) => window.matchMedia?.(q).matches ?? false;
  return mq("(pointer: coarse)") || mq("(hover: none)") || (navigator.maxTouchPoints ?? 0) > 0;
}

/**
 * Chat-style compose bar + quick keys (POST /api/panes/<n>/keys).
 *
 * Phone keyboards hold each word for autocorrect/swipe and hand it over only when
 * it is finished, so typing straight into the terminal arrives word by word. Here
 * the whole prompt is written natively (line breaks, autocorrect, dictation) and
 * sent at once: the text goes in as one bracketed paste (`paste-buffer -p`, so line
 * breaks stay line breaks in Claude Code / Codex / agy), then Enter.
 *
 * Send = put it in the prompt and submit. Long-press Send = put it in the prompt
 * only (review/edit there first). Touch: Enter is a new line. Desktop: Enter sends,
 * Shift+Enter is a new line. The draft is kept per pane until it is sent.
 */
export function QuickInput({ paneId, autoFocus }: { paneId: string; autoFocus?: boolean }) {
  const [text, setText] = useState(() => storageGet(draftKey(paneId)) ?? "");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ err: boolean; text: string } | null>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const [touch] = useState(isTouchDevice);
  const pressTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const longPressed = useRef(false);

  useEffect(() => {
    storageSet(draftKey(paneId), text);
  }, [paneId, text]);

  // Grow with the text (border-box: scrollHeight + borders), up to MAX_H.
  useLayoutEffect(() => {
    const ta = taRef.current;
    if (!ta) return;
    ta.style.height = "auto";
    const borders = ta.offsetHeight - ta.clientHeight;
    ta.style.height = `${Math.min(ta.scrollHeight + borders, MAX_H)}px`;
  }, [text]);

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    setMsg(null);
    try {
      await fn();
      return true;
    } catch (e) {
      setMsg({ err: true, text: errorText(e) });
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function send(submit: boolean) {
    if (busy) return;
    const body = text.replace(/\s+$/, "");
    if (!body) {
      if (submit) await run(() => api.sendKeys(paneId, ["Enter"]));
      return;
    }
    if (await run(() => api.sendText(paneId, body, submit))) {
      setText("");
      if (!submit) setMsg({ err: false, text: "Put in the prompt — not submitted" });
    }
  }

  const startPress = () => {
    longPressed.current = false;
    if (pressTimer.current) clearTimeout(pressTimer.current);
    pressTimer.current = setTimeout(() => {
      longPressed.current = true;
      navigator.vibrate?.(15);
      void send(false);
    }, LONG_PRESS_MS);
  };
  const endPress = () => {
    if (pressTimer.current) clearTimeout(pressTimer.current);
    pressTimer.current = null;
  };

  return (
    <div className="space-y-1.5" onClick={(e) => e.stopPropagation()}>
      <div className="no-scrollbar -mx-1 flex gap-1 overflow-x-auto px-1">
        {HELPERS.map((h) => (
          <button
            key={h.key}
            type="button"
            disabled={busy}
            title={h.title ?? h.key}
            onMouseDown={(e) => e.preventDefault() /* keep the phone keyboard open */}
            onClick={() => void run(() => api.sendKeys(paneId, [h.key]))}
            className="key-btn"
          >
            {h.label}
          </button>
        ))}
      </div>
      <div className="flex items-end gap-1.5">
        <textarea
          ref={taRef}
          rows={1}
          className="input block min-h-[2.5rem] min-w-0 flex-1 resize-none overflow-y-auto whitespace-pre-wrap break-words font-mono leading-5"
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            setMsg(null);
          }}
          onKeyDown={(e) => {
            if (touch || e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229) return;
            e.preventDefault();
            void send(true);
          }}
          placeholder={touch ? "Message the pane…" : "Message the pane… (Enter sends, Shift+Enter = new line)"}
          autoFocus={autoFocus}
          autoCapitalize="sentences"
          enterKeyHint="enter"
          aria-label="Text to send"
        />
        <button
          type="button"
          disabled={busy}
          aria-label="Send (long-press: put in the prompt without submitting)"
          title="Send · long-press (or right-click): put in the prompt without submitting"
          onMouseDown={(e) => e.preventDefault() /* keep the phone keyboard open */}
          onPointerDown={startPress}
          onPointerUp={endPress}
          onPointerLeave={endPress}
          onPointerCancel={endPress}
          onContextMenu={(e) => {
            e.preventDefault();
            if (!longPressed.current) {
              endPress();
              longPressed.current = true;
              void send(false);
            }
          }}
          onClick={() => {
            if (longPressed.current) {
              longPressed.current = false;
              return;
            }
            void send(true);
          }}
          className="btn-primary h-10 w-11 shrink-0 justify-center px-0"
        >
          <SendHorizontal size={18} />
        </button>
      </div>
      {msg && <p className={"text-xs " + (msg.err ? "text-red-600 dark:text-red-400" : "text-slate-500")}>{msg.text}</p>}
    </div>
  );
}
