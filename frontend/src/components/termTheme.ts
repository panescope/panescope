import type { ITheme } from "@xterm/xterm";

// Terminals stay dark in both UI themes: pane content is produced for the
// user's dark terminal, and light-on-light ANSI colours would be unreadable.
export const TERM_THEME: ITheme = {
  background: "#0b0f14",
  foreground: "#d6dde6",
  cursor: "#d6dde6",
  cursorAccent: "#0b0f14",
  selectionBackground: "#3b5070",
  black: "#1c232c",
  red: "#f0716b",
  green: "#7bd88f",
  yellow: "#e6c86e",
  blue: "#6cb6ff",
  magenta: "#d2a8ff",
  cyan: "#5fd7d7",
  white: "#c9d1d9",
  brightBlack: "#6e7681",
  brightRed: "#ff938a",
  brightGreen: "#a3f0b1",
  brightYellow: "#f5dc8e",
  brightBlue: "#9ccfff",
  brightMagenta: "#e2c5ff",
  brightCyan: "#8be9e9",
  brightWhite: "#f0f6fc",
};

export const TERM_FONT = 'ui-monospace, SFMono-Regular, "DejaVu Sans Mono", Menlo, Consolas, "Liberation Mono", monospace';

/**
 * Dispose an xterm a little later: xterm 5.5's Viewport schedules a setTimeout(0)
 * on creation that throws ("reading 'dimensions'") if the terminal was disposed
 * synchronously right after open (StrictMode double effects, fast scrolling).
 */
export function disposeLater(term: { dispose(): void }): void {
  setTimeout(() => {
    try {
      term.dispose();
    } catch {
      /* already gone */
    }
  }, 50);
}
