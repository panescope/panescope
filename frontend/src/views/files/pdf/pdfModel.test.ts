import {
  BAND_PX, clampWidth, currentPage, fitWidth, GAP, Layout, Limiter, MAX_MOUNTED, MAX_SLOT_H, MAX_SLOT_W, MIN_SLOT_W,
  pageFailText, parsePage, pdfFailText, pictureSize, SIZES, slotAspect, zoomPercent, zoomStep,
} from "./pdfModel";

describe("pdf model", () => {
  it("keeps the slot shape between 1:5 and 5:1, and Letter for nonsense", () => {
    expect(slotAspect({ width: 612, height: 792 })).toBeCloseTo(792 / 612);
    expect(slotAspect({ width: 1, height: 1e30 })).toBe(5);
    expect(slotAspect({ width: 1e30, height: 1 })).toBe(0.2);
    for (const [w, h] of [[0, 5], [NaN, 5], [5, -1], [Infinity, Infinity]]) expect(slotAspect({ width: w!, height: h! })).toBeCloseTo(792 / 612);
  });

  it("bounds the slot width and height whatever the zoom", () => {
    for (const a of [0.2, 1, 1.29, 5]) {
      for (const w of [-1, 0, 1, 50, 600, 1e6, NaN, Infinity]) {
        const c = clampWidth(w, a);
        expect(c).toBeGreaterThanOrEqual(MIN_SLOT_W);
        expect(c).toBeLessThanOrEqual(MAX_SLOT_W);
        expect(c * a).toBeLessThanOrEqual(Math.max(MAX_SLOT_H, MIN_SLOT_W * a) + 1);
      }
    }
    let w = 600;
    for (let i = 0; i < 100; i++) w = zoomStep(w, 1, 1.29);
    expect(w * 1.29).toBeLessThanOrEqual(MAX_SLOT_H + 1);
    for (let i = 0; i < 100; i++) w = zoomStep(w, -1, 1.29);
    expect(w).toBe(MIN_SLOT_W);
    expect(fitWidth(390, 1.29)).toBe(390 - 16);
    expect(fitWidth(0, 1.29)).toBe(MIN_SLOT_W);
  });

  it("shows the zoom against the page's own size", () => {
    expect(zoomPercent(816, 612)).toBe(100);
    expect(zoomPercent(408, 612)).toBe(50);
    expect(zoomPercent(816, 0.001)).toBe(850); // a page narrower than an inch counts as one inch
    expect(zoomPercent(816, NaN)).toBe(100);
  });

  it("asks for the next picture size up, never past the largest", () => {
    expect(pictureSize(374, 484, 3)).toBe(1600);
    expect(pictureSize(800, 1035, 1)).toBe(1200);
    expect(pictureSize(800, 1035, 2)).toBe(2400);
    expect(pictureSize(4000, 5000, 4)).toBe(3200);
    expect(pictureSize(10, 10, 0)).toBe(400);
    expect(pictureSize(10, 10, NaN)).toBe(400);
    expect(pictureSize(1000, 1000, 100)).toBe(3200); // the ratio counts up to 4
    expect(SIZES).toEqual([400, 600, 800, 1000, 1200, 1600, 2000, 2400, 3200]);
  });

  it("reads a typed page number within the document", () => {
    expect(parsePage(" 12 ", 20)).toBe(12);
    for (const t of ["0", "21", "-1", "1.5", "1e1", "", "abc", "9".repeat(12)]) expect(parsePage(t, 20)).toBeNull();
  });

  it("lays out any page count in one band of bounded height", () => {
    for (const count of [1, 3, 300, 200_000, 10_000_000]) {
      for (const slotH of [16, 1000, MAX_SLOT_H]) {
        const L = new Layout(count, slotH);
        for (const p of [1, 2, Math.floor(count / 2), count - 1, count].filter((p) => p >= 1 && p <= count)) {
          const s = L.bandAround(p);
          expect(s).toBeGreaterThanOrEqual(1);
          expect(p).toBeGreaterThanOrEqual(s);
          expect(p).toBeLessThanOrEqual(L.end(s));
          expect(L.height(s)).toBeLessThanOrEqual(BAND_PX + slotH);
          expect(L.keep(s, p)).toBe(s); // a band around p settles at once
          expect(L.at(s, L.top(s, p))).toBe(p);
          expect(L.at(s, L.top(s, p) + slotH + GAP - 1)).toBe(p);
        }
      }
    }
  });

  it("moves the band only near its edges, and keeps it otherwise", () => {
    const L = new Layout(200_000, 1000);
    const s = L.bandAround(100_000);
    expect(L.keep(s, 100_000 + 10)).toBe(s);
    const near = L.end(s) - 2;
    const s2 = L.keep(s, near);
    expect(s2).toBeGreaterThan(s);
    expect(near).toBeGreaterThan(s2 + L.size / 4);
    expect(L.keep(s, 5)).toBe(1); // far away: a new band
    const short = new Layout(30, 1000);
    expect(short.keep(1, 30)).toBe(1); // the whole document fits
  });

  it("mounts at most MAX_MOUNTED pages, those in view first", () => {
    const L = new Layout(200_000, 16); // tiny pages: many in view
    const s = 1;
    const [a, b] = L.window(s, 0, 2000);
    expect(b - a + 1).toBe(MAX_MOUNTED);
    expect(a).toBe(1);
    const [c, d] = L.window(s, 50_000, 1000);
    expect(d - c + 1).toBeLessThanOrEqual(MAX_MOUNTED);
    expect(c).toBe(L.at(s, 50_000));
    const big = new Layout(10, 1000);
    expect(big.window(1, 0, 800)).toEqual([1, 2]);
    expect(big.window(1, 5000, 800)).toEqual([5, 7]);
  });

  it("names the page at the view", () => {
    const L = new Layout(100, 1000);
    expect(currentPage(L, 1, 0, 800, true, false)).toBe(1);
    expect(currentPage(L, 1, L.top(1, 40), 800, false, false)).toBe(40);
    expect(currentPage(L, 1, L.top(1, 99), 800, false, true)).toBe(100);
    const small = new Layout(100, 50);
    expect(currentPage(small, 1, small.top(1, 30), 800, false, false)).toBe(30); // a jump names its page
  });

  it("runs at most two jobs, the newest first, and drops a job cancelled before its start", async () => {
    const lim = new Limiter(2);
    const started: number[] = [];
    const release: (() => void)[] = [];
    const job = (n: number) => () => new Promise<number>((r) => (started.push(n), release.push(() => r(n))));
    const ctl = [1, 2, 3, 4, 5].map(() => new AbortController());
    const ps = [1, 2, 3, 4, 5].map((n) => lim.run(job(n), ctl[n - 1]!.signal).catch((e) => (e as Error).name));
    expect(started).toEqual([1, 2]);
    ctl[3]!.abort(); // job 4 never starts
    release.shift()!();
    await Promise.resolve();
    await new Promise((r) => setTimeout(r, 0));
    expect(started).toEqual([1, 2, 5]);
    while (release.length) {
      release.shift()!();
      await new Promise((r) => setTimeout(r, 0));
    }
    expect(started).toEqual([1, 2, 5, 3]);
    expect(await Promise.all(ps)).toEqual([1, 2, 3, "AbortError", 5]);
    expect(lim.size).toEqual({ running: 0, waiting: 0 });
  });

  it("says in plain words why a PDF or a page is not shown", () => {
    expect(pdfFailText("encrypted").text).toContain("password");
    expect(pdfFailText("too-large").text).toContain("200 MiB");
    expect(pdfFailText("broken").title).toBe("Cannot show this PDF");
    expect(pageFailText("slow")).toContain("too long");
  });
});
