import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Entry } from "../../api/files";
import { setTransport, transport, type Transport } from "../../api/transport";
import { Shell, type ShellCtx } from "../../shell";
import { FileViewer } from "./FileViewer";
import { cannotShowText, fileKind, isTextKind, RAW_IMAGE_MAX } from "./filesModel";
import { VIEWERS } from "./viewers";

// The viewer's frame: a lazy viewer by kind, the "cannot show" state with the download, the image switch.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });

describe("the viewer's kinds and texts", () => {
  it("has a lazy viewer for images, TIFF, HEIC, video (also mkv and avi), audio, PDF, Excel, Word and the old Office files only, and text kinds go to the editor", () => {
    expect(Object.keys(VIEWERS).sort()).toEqual(["audio", "doc", "docx", "heic", "image", "pdf", "sheet", "tiff", "transcode", "video", "xls"]);
    expect(VIEWERS.video).toBe(VIEWERS.audio);
    for (const n of ["a.txt", "README.md", "d.csv", "d.tsv", "Makefile"]) expect(isTextKind(fileKind(n))).toBe(true);
    for (const n of ["a.png", "a.webm", "a.opus", "a.pdf", "a.mkv", "a.xlsx", "a.heic"]) expect(isTextKind(fileKind(n))).toBe(false);
  });
  it("says why in plain words", () => {
    expect(cannotShowText({ why: "kind", name: "film.mkv" })).toEqual({ title: "Cannot play this video", text: "Browsers do not play .mkv files. Download it to watch it on your device." });
    expect(cannotShowText({ why: "kind", name: "paper.PDF" }).text).toBe("The panel cannot show .pdf files yet. Download it to open it on your device.");
    expect(cannotShowText({ why: "too-large", limit: RAW_IMAGE_MAX, size: 30 * 1024 * 1024 }).text).toBe("Files over 20 MiB open as downloads only (this one is 30.0 MiB).");
    expect(cannotShowText({ why: "too-large", limit: 2 * 1024 * 1024, size: null }).text).toBe("Files over 2 MiB open as downloads only.");
    expect(cannotShowText({ why: "stopped", slow: true }).text).toContain("longer than 30 seconds");
    expect(cannotShowText({ why: "stopped", slow: false }).text).toContain("more than the panel can show at once");
    expect(cannotShowText({ why: "media", video: true }).title).toBe("Cannot play this video");
    expect(cannotShowText({ why: "media", video: false }).title).toBe("Cannot play this sound");
    expect(cannotShowText({ why: "broken-image" }).title).toBe("Cannot show this image");
    expect(cannotShowText({ why: "binary" }).title).toBe("Binary file");
    expect(cannotShowText({ why: "picture", format: "TIFF", fail: { why: "pixels", w: 100000, h: 100000 } }).text).toContain("100,000 × 100,000 pixels; the panel draws images up to 50 megapixels.");
    expect(cannotShowText({ why: "picture", format: "TIFF", fail: { why: "pages", n: 5000 } }).title).toBe("Too many pages");
    expect(cannotShowText({ why: "picture", format: "HEIC", fail: { why: "broken" } }).text).toContain("could not read it as a HEIC image");
    expect(cannotShowText({ why: "picture", format: "HEIC", fail: { why: "slow" } }).text).toContain("longer than 30 seconds");
  });
});

describe("FileViewer", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: string[];
  let prev: Transport;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    prev = transport();
    setTransport({ ...prev, fetch: (p: string) => (calls.push(p), new Promise<Response>(() => undefined)) } as Transport);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
    localStorage.clear();
  });
  const show = async (rel: string, e: Entry | null = null) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={e} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await Promise.all([import("./MediaViewer"), import("./ImageViewer")]); // the lazy chunks settle inside act
      await new Promise((r) => setTimeout(r, 0));
    });
  };
  const state = () => host.querySelector("[data-viewer-state]");
  const download = () => host.querySelector<HTMLAnchorElement>("a[download]");

  it("plays a video on /raw, and on an error asks the server's converter", async () => {
    await show("clips/run.webm");
    await vi.waitFor(() => expect(host.querySelector("video")).not.toBeNull());
    const v = host.querySelector("video")!;
    expect(v.getAttribute("src")).toBe("/api/files/raw?path=clips%2Frun.webm");
    expect(v.hasAttribute("controls")).toBe(true);
    expect(v.getAttribute("preload")).toBe("metadata");
    expect(calls).toEqual([]); // no text read for media
    await act(async () => {
      v.dispatchEvent(new Event("error"));
      await import("./video/video");
    });
    await vi.waitFor(() => expect(host.querySelector("[data-video-loading]")).not.toBeNull());
    expect(host.querySelector('video[src^="/api/files/raw"]')).toBeNull();
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatch(/^\/api\/files\/video\?path=clips%2Frun\.webm&start=0&can=/);
    expect(download()?.getAttribute("href")).toBe("/api/files/download?path=clips%2Frun.webm");
  });

  it("plays a sound in an audio player", async () => {
    await show("voice.opus");
    await vi.waitFor(() => expect(host.querySelector("audio")).not.toBeNull());
    await act(async () => void host.querySelector("audio")!.dispatchEvent(new Event("error")));
    expect(state()?.textContent).toContain("Cannot play this sound");
  });

  it("sends mkv and avi, which no browser plays, to the server's converter, never reading the file itself", async () => {
    for (const rel of ["film.mkv", "old.avi"]) {
      await act(async () => {
        await show(rel);
        await import("./video/video");
      });
      await vi.waitFor(() => expect(host.querySelector("[data-video-loading]")).not.toBeNull());
      expect(download()).not.toBeNull();
    }
    expect(calls.map((c) => c.split("&")[0])).toEqual(["/api/files/video?path=film.mkv", "/api/files/video?path=old.avi"]);
  });

  it("sends an image over the /raw limit to cannot-show before loading it", async () => {
    await show("big.png", entry("big.png", RAW_IMAGE_MAX + 1));
    expect(state()?.textContent).toContain("Too large to show");
    expect(host.querySelector("img")).toBeNull();
    expect(host.querySelector('[aria-label="Show the actual size"]')).toBeNull();
  });

  it("switches an image between fit and actual size, and remembers it", async () => {
    await show("a.png", entry("a.png", 100));
    await vi.waitFor(() => expect(host.querySelector("img")).not.toBeNull());
    expect(host.querySelector("[data-viewer=image]")!.getAttribute("data-fit")).toBe("fit");
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Show the actual size"]')!.click());
    expect(host.querySelector("[data-viewer=image]")!.getAttribute("data-fit")).toBe("actual");
    expect(localStorage.getItem("panescope.files.imagefit")).toBe("0");
    await act(async () => void host.querySelector("img")!.dispatchEvent(new Event("error")));
    expect(state()?.textContent).toContain("Cannot show this image");
    expect(host.querySelector('[aria-label="Fit to the pane"]')).toBeNull();
  });

  it("still reads text kinds as text", async () => {
    await show("data.csv");
    expect(calls).toEqual(["/api/files/text?path=data.csv"]);
  });
});
