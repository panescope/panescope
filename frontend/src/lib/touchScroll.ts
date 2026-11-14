// Touch swipe -> terminal scroll for full-screen apps (Claude Code, codex, vim, less…).
//
// xterm.js does nothing on touch when the app has mouse tracking on (Claude Code:
// alternate screen + SGR mouse) or on an alternate screen without scrollback. A
// desktop wheel works in every case, so every vertical one-finger swipe is turned
// into synthetic WheelEvents on the xterm element; xterm encodes them for whatever
// the app asked for (mouse wheel sequences, arrow keys on the alternate screen, or
// its own scrollback). The host has `touch-action: pan-x` (vertical is ours, the
// horizontal pan stays native); the listeners run in the capture phase and stop
// vertical moves from reaching xterm's own touch scrolling (no double scroll).

/** Lines to scroll for an accumulated finger movement; `rest` carries the remainder. */
export function swipeLines(acc: number, lineH: number): { lines: number; rest: number } {
  if (lineH <= 0) return { lines: 0, rest: acc };
  const lines = Math.trunc(acc / lineH);
  return { lines, rest: acc - lines * lineH };
}

export type SwipeTarget = {
  /** CSS px per terminal row as rendered (font size x scale). */
  lineHeight(): number;
  /** The pan container, scrolled first when it can still move vertically (pan mode). */
  box(): HTMLElement | null;
};

/**
 * Attach to the xterm host element. Returns a cleanup function. Only single-finger,
 * mostly vertical gestures are taken; horizontal pans stay native.
 */
export function attachSwipeScroll(host: HTMLElement, t: SwipeTarget): () => void {
  let startX = 0, startY = 0, lastY = 0, acc = 0;
  let axis: "none" | "x" | "y" = "none";
  let active = false;

  const target = () => host.querySelector<HTMLElement>(".xterm-screen") ?? host;

  const onStart = (e: TouchEvent) => {
    const p = e.touches[0];
    active = e.touches.length === 1 && !!p;
    if (!active || !p) return;
    startX = p.clientX;
    startY = lastY = p.clientY;
    acc = 0;
    axis = "none";
  };

  const onMove = (e: TouchEvent) => {
    const p = e.touches[0];
    if (!active || e.touches.length !== 1 || !p) return;
    e.stopPropagation(); // xterm's own touch scrolling would block the native pan / double-scroll
    if (axis === "none") {
      const dx = Math.abs(p.clientX - startX), dy = Math.abs(p.clientY - startY);
      if (Math.max(dx, dy) < 8) return;
      axis = dy > dx ? "y" : "x";
    }
    if (axis !== "y") return; // horizontal: native pan
    e.preventDefault();
    let dy = p.clientY - lastY; // finger down (> 0) = towards older content
    lastY = p.clientY;
    // Pan mode: move the container first while it can still move that way.
    const box = t.box();
    if (box && box.scrollHeight > box.clientHeight + 1) {
      const before = box.scrollTop;
      box.scrollTop = before - dy;
      dy -= before - box.scrollTop;
    }
    acc += dy;
    const { lines, rest } = swipeLines(acc, Math.max(4, t.lineHeight()));
    acc = rest;
    if (!lines) return;
    const el = target();
    for (let i = 0; i < Math.abs(lines); i++) {
      el.dispatchEvent(new WheelEvent("wheel", {
        deltaY: lines > 0 ? -1 : 1, // finger down = wheel up
        deltaMode: WheelEvent.DOM_DELTA_LINE,
        clientX: p.clientX, clientY: p.clientY,
        bubbles: true, cancelable: true,
      }));
    }
  };

  const onEnd = () => { active = false; };

  const prevTouchAction = host.style.touchAction;
  host.style.touchAction = "pan-x";
  host.addEventListener("touchstart", onStart, { capture: true, passive: true });
  host.addEventListener("touchmove", onMove, { capture: true, passive: false });
  host.addEventListener("touchend", onEnd, { capture: true, passive: true });
  host.addEventListener("touchcancel", onEnd, { capture: true, passive: true });
  return () => {
    host.style.touchAction = prevTouchAction;
    host.removeEventListener("touchstart", onStart, { capture: true });
    host.removeEventListener("touchmove", onMove, { capture: true });
    host.removeEventListener("touchend", onEnd, { capture: true });
    host.removeEventListener("touchcancel", onEnd, { capture: true });
  };
}
