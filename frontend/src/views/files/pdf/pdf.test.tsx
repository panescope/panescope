import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Entry } from "../../../api/files";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { FileViewer } from "../FileViewer";
import { VIEWERS } from "../viewers";
import { PDF_MAX } from "./pdfModel";

// PDFs in the viewer's frame: the page reads the page count from the server, then asks for page
// pictures near the view; it never reads the PDF itself.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });
const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const png = () => new Response(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), { status: 200, headers: { "content-type": "image/png" } });

describe("PDF viewer", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: string[];
  let prev: Transport;
  let answer: (path: string) => Response | Promise<Response>;
  const saved: [object, string, PropertyDescriptor | undefined][] = [];
  const stub = (o: object, k: string, d: PropertyDescriptor) => {
    saved.push([o, k, Object.getOwnPropertyDescriptor(o, k)]);
    Object.defineProperty(o, k, { configurable: true, ...d });
  };
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    prev = transport();
    setTransport({ ...prev, fetch: async (p: string) => (calls.push(p), answer(p)) } as Transport);
    // jsdom lays nothing out: a pane 800 px wide and 1000 px tall
    stub(HTMLElement.prototype, "clientWidth", { get: () => 816 });
    stub(HTMLElement.prototype, "clientHeight", { get: () => 1000 });
    let n = 0;
    stub(URL, "createObjectURL", { value: () => `blob:page-${++n}` });
    stub(URL, "revokeObjectURL", { value: () => undefined });
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
    for (const [o, k, d] of saved.reverse()) {
      if (d) Object.defineProperty(o, k, d);
      else delete (o as Record<string, unknown>)[k];
    }
    saved.length = 0;
  });
  const show = async (rel: string, e: Entry | null) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={e} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await import("./pdf");
    });
  };
  const state = async () => {
    await vi.waitFor(() => expect(host.querySelector("[data-viewer-state]")).not.toBeNull(), { timeout: 5000 });
    return host.querySelector("[data-viewer-state]")!.textContent ?? "";
  };
  const pages = (r: string) => calls.filter((c) => c.startsWith("/api/files/pdf/page")).map((c) => new URLSearchParams(c.split("?")[1]).get(r));

  it("has a lazy viewer for .pdf", () => {
    expect(VIEWERS.pdf).toBeDefined();
  });

  it("shows the page count and asks for pictures of the pages near the view only", async () => {
    answer = (p) => (p.startsWith("/api/files/pdf/page") ? png() : json(200, { pages: 200000, width: 612, height: 792 }));
    await show("papers/long.pdf", entry("long.pdf", 9000));
    await vi.waitFor(() => expect(host.querySelector("[data-viewer=pdf]")).not.toBeNull(), { timeout: 5000 });
    expect(host.querySelector('[aria-label="Page count"]')!.textContent).toBe("of 200,000");
    await vi.waitFor(() => expect(host.querySelectorAll("[data-page-state=shown]").length).toBeGreaterThan(0), { timeout: 5000 });
    expect(calls[0]).toBe("/api/files/pdf?path=papers%2Flong.pdf");
    const asked = pages("page").map(Number);
    expect(Math.max(...asked)).toBeLessThanOrEqual(3); // a 1000 px view of 1000 px pages
    expect(new Set(pages("size"))).toEqual(new Set(["1200"]));
    expect(calls.some((c) => c.includes("/download") || c.includes("/raw"))).toBe(false);
    const img = host.querySelector("[data-page-slot='1'] img")!;
    expect(img.getAttribute("src")).toMatch(/^blob:/);
  });

  it("jumps to a typed page and asks only for the pages around it", async () => {
    answer = (p) => (p.startsWith("/api/files/pdf/page") ? png() : json(200, { pages: 200000, width: 612, height: 792 }));
    await show("long.pdf", entry("long.pdf", 9000));
    await vi.waitFor(() => expect(host.querySelector("[data-viewer=pdf]")).not.toBeNull(), { timeout: 5000 });
    const input = host.querySelector<HTMLInputElement>('[aria-label="Page"]')!;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      set.call(input, "150000");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => input.form!.requestSubmit());
    await vi.waitFor(() => expect(pages("page").map(Number).some((n) => n >= 150000)).toBe(true), { timeout: 5000 });
    expect(input.value).toBe("150000");
    const band = host.querySelector("[data-viewer=pdf]")!.getAttribute("data-band")!.split("-").map(Number);
    expect(band[0]).toBeLessThanOrEqual(150000);
    expect(band[1]).toBeGreaterThanOrEqual(150000);
    expect(pages("page").map(Number).filter((n) => n > 10 && n < 149000)).toEqual([]);
  });

  it("zooms in, and fit width goes back to the pane's width", async () => {
    answer = (p) => (p.startsWith("/api/files/pdf/page") ? png() : json(200, { pages: 3, width: 612, height: 792 }));
    await show("a.pdf", entry("a.pdf", 100));
    await vi.waitFor(() => expect(host.querySelector("[data-page-slot='1']")).not.toBeNull(), { timeout: 5000 });
    const zoom = () => host.querySelector('[aria-label="Zoom"]')!.textContent;
    const z0 = zoom();
    expect(z0).toBe("98%"); // 816 - 16 px of a 612 pt page
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Zoom in"]')!.click());
    expect(zoom()).toBe("123%");
    expect(host.querySelector('[aria-label="Fit to width"]')!.getAttribute("aria-pressed")).toBe("false");
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Fit to width"]')!.click());
    await vi.waitFor(() => expect(zoom()).toBe(z0));
  });

  it("opens the original in a new tab with no opener, without fetching it", async () => {
    answer = (p) => (p.startsWith("/api/files/pdf/page") ? png() : json(200, { pages: 3, width: 612, height: 792 }));
    await show("papers/a b.pdf", entry("a b.pdf", 100));
    await vi.waitFor(() => expect(host.querySelector("[data-viewer=pdf] [data-pdf-open]")).not.toBeNull(), { timeout: 5000 });
    const a = host.querySelector<HTMLAnchorElement>("[data-pdf-open]")!;
    expect(a.getAttribute("href")).toBe("/api/files/pdf/open?path=papers%2Fa+b.pdf");
    expect(a.target).toBe("_blank");
    expect(a.rel.split(" ").sort()).toEqual(["noopener", "noreferrer"]);
    expect(a.title).toContain("a browser without one downloads it");
    expect(a.hasAttribute("download")).toBe(false);
    expect(calls.some((c) => c.startsWith("/api/files/pdf/open"))).toBe(false);
  });

  it("offers the original beside the download when the server cannot draw it", async () => {
    answer = () => json(422, { detail: "x", why: "broken" });
    await show("a.pdf", entry("a.pdf", 100));
    await state();
    expect(host.querySelector("a[href*='/api/files/download']")).not.toBeNull();
    expect(host.querySelector("a[data-pdf-open]")!.getAttribute("href")).toBe("/api/files/pdf/open?path=a.pdf");
  });

  it("names what to install when the server lacks poppler", async () => {
    answer = () => json(503, { detail: "pdftoppm and pdfinfo (poppler) not found", why: "missing", missing: "poppler" });
    await show("a.pdf", entry("a.pdf", 100));
    expect(await state()).toContain("poppler");
    expect(host.querySelector("[data-missing=poppler]")).not.toBeNull();
    expect(host.querySelector("a[href*='/api/files/download']")).not.toBeNull();
  });

  it("says a password-protected PDF is protected", async () => {
    answer = () => json(422, { detail: "x", why: "encrypted" });
    await show("a.pdf", entry("a.pdf", 100));
    expect(await state()).toContain("protected with a password");
  });

  it("sends a PDF over the limit to the download without asking the server", async () => {
    answer = () => json(200, { pages: 1, width: 1, height: 1 });
    await show("big.pdf", entry("big.pdf", PDF_MAX + 1));
    expect(await state()).toContain("Too large to show");
    expect(calls).toEqual([]);
  });

  it("asks again for a page while the server is busy, and says why a page could not be drawn", async () => {
    let busy = 1;
    answer = (p) => {
      if (!p.startsWith("/api/files/pdf/page")) return json(200, { pages: 2, width: 612, height: 792 });
      const n = new URLSearchParams(p.split("?")[1]).get("page");
      if (n === "1" && busy-- > 0) return json(503, { detail: "busy", why: "busy" });
      if (n === "2") return json(422, { detail: "x", why: "slow" });
      return png();
    };
    await show("a.pdf", entry("a.pdf", 100));
    await vi.waitFor(() => expect(host.querySelector("[data-page-slot='1'][data-page-state=shown]")).not.toBeNull(), { timeout: 5000 });
    expect(pages("page").filter((n) => n === "1").length).toBe(2);
    await vi.waitFor(() => expect(host.querySelector("[data-page-slot='2'][data-page-state=failed]")).not.toBeNull(), { timeout: 5000 });
    expect(host.querySelector("[data-page-slot='2']")!.textContent).toContain("took too long");
  });
});
