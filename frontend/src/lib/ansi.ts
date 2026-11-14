import type { Cursor } from "../api/types";

const enc = new TextEncoder();

/**
 * Turn `capture-pane -e -p -J` bytes into something a fresh terminal can replay:
 * every line ends in "\n" (incl. the last screen row), so drop the final "\n",
 * make bare LFs CRLF (capture text is not tty-processed), then put the cursor where
 * tmux has it (cursor is relative to the visible screen, which is the tail).
 * Idempotent for data that already uses CRLF.
 */
export function prepareCapture(bytes: Uint8Array, cursor?: Cursor | null): Uint8Array {
  let end = bytes.length;
  if (end > 0 && bytes[end - 1] === 0x0a) {
    end--;
    if (end > 0 && bytes[end - 1] === 0x0d) end--;
  }
  let lf = 0;
  for (let i = 0; i < end; i++) if (bytes[i] === 0x0a && (i === 0 || bytes[i - 1] !== 0x0d)) lf++;
  const tail = cursor ? enc.encode(`\x1b[${cursor.y + 1};${cursor.x + 1}H`) : new Uint8Array(0);
  const out = new Uint8Array(end + lf + tail.length);
  let o = 0;
  for (let i = 0; i < end; i++) {
    const b = bytes[i]!;
    if (b === 0x0a && (i === 0 || bytes[i - 1] !== 0x0d)) out[o++] = 0x0d;
    out[o++] = b;
  }
  out.set(tail, o);
  return out;
}
