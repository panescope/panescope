import { b64ToBytes } from "./base64";

/**
 * Browser-side key policy for the interactive terminal.
 *
 * xterm.js sends the same "\r" for Enter and Shift+Enter, and a tmux that
 * runs with `extended-keys off`, so an app cannot tell them apart. Shift+Enter is
 * therefore sent as LF (Ctrl+J), which Claude Code, Codex and Antigravity all treat
 * as "new line in the prompt" (verified through `send-keys -H`, the
 * bridge's input path; ESC CR also works but a lone ESC is riskier). In a shell
 * LF is just Enter, which is what Shift+Enter does in a normal terminal anyway.
 *
 * Ctrl+C copies when there is a selection (Windows Terminal style) instead of
 * interrupting the agent; without one it is ^C as usual. Ctrl+V lets the browser's
 * native paste reach xterm (bracketed paste), instead of sending ^V — Claude Code
 * reads ^V as "paste an image from the server's clipboard".
 */
export const NEWLINE = "\n";

/**
 * Word deletion. xterm sends ^H for Ctrl+Backspace (one letter) and CSI 3;5~ for
 * Ctrl+Delete, which Claude Code reads as a plain Delete. ^W and ESC d delete a
 * word backward / forward in Claude Code, Codex, agy and readline shells alike
 * (verified through `send-keys -H`). ^W rather than ESC DEL so vim's
 * insert mode is not left by the ESC.
 */
export const WORD_BACK = "\x17";
export const WORD_FWD = "\x1bd";

export type KeyAction = "newline" | "copy" | "paste" | "wordBack" | "wordFwd" | null;

type KeyLike = Pick<KeyboardEvent, "type" | "key" | "ctrlKey" | "shiftKey" | "altKey" | "metaKey">;

export function termKeyAction(e: KeyLike, hasSelection: boolean, isMac: boolean): KeyAction {
  const k = e.key.toLowerCase();
  if (k === "enter" && e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) return "newline";
  if (e.ctrlKey && !e.shiftKey && !e.altKey && !e.metaKey) {
    if (k === "backspace") return "wordBack";
    if (k === "delete") return "wordFwd";
  }
  // Mac: Cmd+C / Cmd+V are already native copy/paste; Ctrl+C/V stay control keys.
  if (isMac || !e.ctrlKey || e.altKey || e.metaKey) return null;
  if (k === "c" && (e.shiftKey || hasSelection)) return "copy";
  if (k === "v") return "paste";
  return null;
}

/**
 * OSC 52 payload ("<targets>;<base64>") → text to put on the clipboard, or null.
 * Apps such as Claude Code copy their own (mouse) selection this way; tmux's
 * control mode forwards the pane's raw output, so the sequence reaches xterm.
 * Queries ("?") are never answered: a pane must not read the browser clipboard.
 */
export function osc52Text(data: string): string | null {
  const i = data.indexOf(";");
  if (i < 0) return null;
  const b64 = data.slice(i + 1).trim();
  if (!b64 || b64 === "?") return null;
  try {
    return new TextDecoder().decode(b64ToBytes(b64));
  } catch {
    return null;
  }
}
