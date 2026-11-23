import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { DECODE_MS, PICTURE_MAX } from "./rasterModel";
import { Raster } from "./Raster";

// The page's side of the TIFF / HEIC viewer: the size limit before any read, the read through
// /download, the worker's answers and its time budget (jsdom has no Worker: a stand-in answers).
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

class FakeWorker {
  posted: { t: string }[] = [];
  terminated = false;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(private reply: ((m: { t: string }) => unknown) | null) {}
  postMessage(m: { t: string }) {
    this.posted.push(m);
    const r = this.reply?.(m);
    if (r !== undefined) setTimeout(() => this.onmessage?.({ data: r }), 0);
  }
  terminate() {
    this.terminated = true;
  }
}

describe("Raster", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: { path: string; range: string | null }[];
  let prev: Transport;
  let made: FakeWorker[];
  let failed: number;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    made = [];
    failed = 0;
    prev = transport();
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
    vi.useRealTimers();
  });
  const serve = (bytes: number, total = bytes) =>
    setTransport({
      ...prev,
      fetch: async (path: string, init?: RequestInit) => {
        calls.push({ path, range: (init?.headers as Record<string, string> | undefined)?.Range ?? null });
        return new Response(new Uint8Array(bytes), { status: 206, headers: { "Content-Range": `bytes 0-${bytes - 1}/${total}` } });
      },
    } as Transport);
  const show = async (size: number | null, reply: ((m: { t: string }) => unknown) | null) => {
    await act(async () => {
      root.render(
        <Raster rel="scans/a.tif" name="a.tif" size={size} download={<a download href="/dl">Download</a>} fit onFail={() => failed++} format="TIFF"
          worker={() => { const w = new FakeWorker(reply); made.push(w); return w as unknown as Worker; }} />,
      );
      await new Promise((r) => setTimeout(r, 5));
    });
  };
  const state = () => host.querySelector("[data-viewer-state]")?.textContent ?? "";

  it("refuses a file over the limit from its listed size, without reading it", async () => {
    serve(10);
    await show(PICTURE_MAX + 1, null);
    expect(state()).toContain("Files over 50 MiB open as downloads only");
    expect(calls).toEqual([]);
    expect(made).toEqual([]);
    expect(failed).toBe(1);
  });

  it("reads at most the limit with a Range and refuses a file the server says is larger", async () => {
    serve(100, PICTURE_MAX + 5);
    await show(null, null);
    await vi.waitFor(() => expect(state()).toContain("Too large to show"));
    expect(calls).toEqual([{ path: "/api/files/download?path=scans%2Fa.tif", range: `bytes=0-${PICTURE_MAX}` }]);
    expect(made).toEqual([]);
  });

  it("names the worker's reason with the download", async () => {
    serve(100);
    await show(100, (m) => (m.t === "open" ? { fail: { why: "pages", n: 5000 } } : undefined));
    await vi.waitFor(() => expect(state()).toContain("Too many pages"));
    expect(made[0]!.posted.map((m) => m.t)).toEqual(["open"]);
    expect(host.querySelector("a[download]")).not.toBeNull();
  });

  it("asks for the first page once the pages are counted", async () => {
    serve(100);
    await show(100, (m) => (m.t === "open" ? { pages: 3 } : undefined));
    await vi.waitFor(() => expect(made[0]!.posted.map((m) => m.t)).toEqual(["open", "page"]));
    expect(host.querySelector("[aria-busy=true]")).not.toBeNull();
  });

  it("ends a worker that does not answer in time", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    serve(100);
    await show(100, () => undefined); // never answers
    await vi.waitFor(() => expect(made.length).toBe(1));
    await act(async () => void vi.advanceTimersByTime(DECODE_MS + 10));
    expect(made[0]!.terminated).toBe(true);
    expect(state()).toContain("longer than 30 seconds");
  });
});
