import { previewTransform, PREVIEW_FONT, ZOOM_MIN_FONT } from "./PreviewTerm";
import { closeMessage, termSize } from "./FullTerminal";
import { parseLayout, previewZoom, defaultLayout } from "../state/layout";
import { osc52Text, termKeyAction } from "../lib/termKeys";

describe("previewTransform", () => {
  const natural = { w: 1400, h: 700 }; // 200x50 at 7x14 px cells
  it("whole: letterboxed fit, centred", () => {
    const t = previewTransform(natural, { w: 350, h: 230 }, 50, 10, false);
    expect(t.scale).toBeCloseTo(0.25);
    expect(t.x).toBeCloseTo(0);
    expect(t.y).toBeCloseTo((230 - 175) / 2);
  });
  it("zoom: never below the readable font, cropped left, cursor row in view", () => {
    const t = previewTransform(natural, { w: 350, h: 230 }, 50, 45, true);
    expect(t.scale).toBeCloseTo(ZOOM_MIN_FONT / PREVIEW_FONT);
    expect(t.x).toBe(0);
    const rowH = (700 * t.scale) / 50;
    const cursorTop = t.y + 45 * rowH;
    expect(cursorTop).toBeGreaterThanOrEqual(0);
    expect(cursorTop + rowH).toBeLessThanOrEqual(230);
  });
  it("zoom: content near the top stays anchored at the top", () => {
    expect(previewTransform(natural, { w: 350, h: 230 }, 50, 2, true).y).toBe(0);
  });
  it("zoom is a no-op when the whole pane is already readable", () => {
    const small = { w: 560, h: 336 }; // 80x24
    expect(previewTransform(small, { w: 600, h: 400 }, 24, 0, true)).toEqual(previewTransform(small, { w: 600, h: 400 }, 24, 0, false));
  });
});

describe("termSize", () => {
  const pane = { cols: 99, rows: 50 };
  it("the bridge's ready/size report wins, else Pane.width/height", () => {
    expect(termSize(pane, { cols: 200, rows: 50 })).toEqual({ cols: 200, rows: 50 });
    expect(termSize(pane, null)).toEqual(pane);
  });
  it("no size known → null", () => {
    expect(termSize({ cols: 0, rows: 0 }, null)).toBeNull();
  });
});

describe("layout v1 additions", () => {
  it("parses termMode/termFont/preview defensively", () => {
    expect(parseLayout(JSON.stringify({ termMode: "match" })).termMode).toBe("auto");
    expect(parseLayout(JSON.stringify({ termMode: "pan", termFont: 99, preview: "zoom" }))).toMatchObject({ termMode: "pan", termFont: 24, preview: "zoom" });
    expect(parseLayout(JSON.stringify({ termFont: "x", preview: 3 }))).toMatchObject({ termFont: null, preview: "auto" });
    expect(defaultLayout()).toMatchObject({ termMode: "auto", termFont: null, preview: "auto" });
  });
  it("previewZoom: auto zooms on phones only", () => {
    expect(previewZoom("auto", 375)).toBe(true);
    expect(previewZoom("auto", 1440)).toBe(false);
    expect(previewZoom("whole", 375)).toBe(false);
    expect(previewZoom("zoom", 1440)).toBe(true);
  });
});


describe("termKeyAction", () => {
  const ev = (key: string, mods: Partial<Record<"ctrlKey" | "shiftKey" | "altKey" | "metaKey", boolean>> = {}) => ({
    type: "keydown", key, ctrlKey: false, shiftKey: false, altKey: false, metaKey: false, ...mods,
  });
  it("Shift+Enter is a newline, plain Enter is not", () => {
    expect(termKeyAction(ev("Enter", { shiftKey: true }), false, false)).toBe("newline");
    expect(termKeyAction(ev("Enter", { shiftKey: true }), false, true)).toBe("newline");
    expect(termKeyAction(ev("Enter"), false, false)).toBeNull();
    expect(termKeyAction(ev("Enter", { shiftKey: true, ctrlKey: true }), false, false)).toBeNull();
  });
  it("Ctrl+C copies only with a selection; Ctrl+Shift+C always", () => {
    expect(termKeyAction(ev("c", { ctrlKey: true }), true, false)).toBe("copy");
    expect(termKeyAction(ev("c", { ctrlKey: true }), false, false)).toBeNull();
    expect(termKeyAction(ev("C", { ctrlKey: true, shiftKey: true }), false, false)).toBe("copy");
  });
  it("Ctrl+V / Ctrl+Shift+V paste natively; Mac keeps Ctrl as a control key", () => {
    expect(termKeyAction(ev("v", { ctrlKey: true }), false, false)).toBe("paste");
    expect(termKeyAction(ev("V", { ctrlKey: true, shiftKey: true }), false, false)).toBe("paste");
    expect(termKeyAction(ev("v", { ctrlKey: true }), false, true)).toBeNull();
    expect(termKeyAction(ev("c", { ctrlKey: true }), true, true)).toBeNull();
  });
});

describe("word deletion keys", () => {
  const ev = (key: string, mods: Record<string, boolean> = {}) => ({
    type: "keydown", key, ctrlKey: false, shiftKey: false, altKey: false, metaKey: false, ...mods,
  });
  it("Ctrl+Backspace / Ctrl+Delete delete a word; plain keys and other modifiers do not", () => {
    expect(termKeyAction(ev("Backspace", { ctrlKey: true }), false, false)).toBe("wordBack");
    expect(termKeyAction(ev("Delete", { ctrlKey: true }), false, false)).toBe("wordFwd");
    expect(termKeyAction(ev("Backspace", { ctrlKey: true }), false, true)).toBe("wordBack");
    expect(termKeyAction(ev("Backspace"), false, false)).toBeNull();
    expect(termKeyAction(ev("Delete"), false, false)).toBeNull();
    expect(termKeyAction(ev("Backspace", { ctrlKey: true, altKey: true }), false, false)).toBeNull();
  });
});

describe("osc52Text", () => {
  it("decodes UTF-8 payloads and ignores queries", () => {
    expect(osc52Text("c;bGluZSBvbmU=")).toBe("line one");
    expect(osc52Text(";" + btoa(String.fromCharCode(...new TextEncoder().encode("héllo"))))).toBe("héllo");
    expect(osc52Text("c;?")).toBeNull();
    expect(osc52Text("c;")).toBeNull();
    expect(osc52Text("garbage")).toBeNull();
    expect(osc52Text("c;!!!notbase64")).toBeNull();
  });
});

describe("closeMessage 1008 (the wording follows the auth mode)", () => {
  it("proxy keeps the secret/origin wording", () => {
    expect(closeMessage(1008, "", { email: "a@b.c", via: "google", mode: "proxy" })).toMatch(/secret\/origin/);
    expect(closeMessage(1008, "", null)).toMatch(/secret\/origin/);
  });
  it("standalone names the certificate or the Google session", () => {
    expect(closeMessage(1008, "", { email: "cert:pc", via: "cert", mode: "standalone" })).toMatch(/certificate is no longer accepted/);
    expect(closeMessage(1008, "", { email: "a@b.c", via: "google", mode: "standalone" })).toMatch(/Google session ended/);
  });
});
