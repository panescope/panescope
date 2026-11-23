import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Entry } from "../../../api/files";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { FileViewer } from "../FileViewer";
import { browserCodecs, clock, endedEarly, lacks, newStreamId, parsePlan, startParam, type VideoPlan } from "./videoModel";

// Videos the browser cannot play: the server's plan (GET /api/files/video), a stream from where it
// really starts (GET /api/files/video/stream), the page's own seek bar, and the plain-words states.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });
const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const PLAN = (start: number, mode: "copy" | "encode" = "copy") => ({
  duration: 120.5, start, video: { codec: "h264", width: 1920, height: 1080, mode }, audio: { codec: "vorbis", mode: "encode" },
});

describe("the player's logic", () => {
  it("asks the browser for each codec MP4 may carry", () => {
    const asked: string[] = [];
    const can = browserCodecs((t) => (asked.push(t), t.includes("avc1") || t.includes("mp4a.40") ? "probably" : t.includes("opus") ? "maybe" : ""));
    expect(can).toEqual(["h264", "aac", "opus"]);
    expect(asked).toHaveLength(7);
    expect(browserCodecs(() => { throw new Error("no"); })).toEqual([]);
  });
  it("reads only a well-formed plan", () => {
    expect(parsePlan(PLAN(6.003))).toEqual(PLAN(6.003));
    expect(parsePlan({ ...PLAN(1), duration: null })!.duration).toBeNull();
    for (const bad of [null, "x", {}, { ...PLAN(1), start: -1 }, { ...PLAN(1), start: "1" }, { ...PLAN(1), video: { mode: "run" } }, { start: 0, video: null, audio: null }])
      expect(parsePlan(bad)).toBeNull();
  });
  it("names what an encoded stream needs that the browser lacks", () => {
    const p = parsePlan(PLAN(0, "encode")) as VideoPlan;
    expect(lacks(p, [])).toEqual(["H.264 video", "AAC sound"]);
    expect(lacks(p, ["h264", "aac"])).toEqual([]);
    expect(lacks(parsePlan({ ...PLAN(0), audio: { codec: "aac", mode: "copy" } }) as VideoPlan, [])).toEqual([]);
  });
  it("formats the clock and the start, and tells an early end", () => {
    expect(clock(0)).toBe("0:00");
    expect(clock(65.9)).toBe("1:05");
    expect(clock(3725)).toBe("1:02:05");
    expect(clock(NaN)).toBe("0:00");
    expect(startParam(12.34567, 100)).toBe("12.345");
    expect(startParam(500, 100)).toBe("99.5");
    expect(startParam(-3, null)).toBe("0");
    expect(endedEarly(50, 120)).toBe(true);
    expect(endedEarly(119.5, 120)).toBe(false);
    expect(endedEarly(50, null)).toBe(false);
    expect(newStreamId(() => 0.5)).toMatch(/^[a-z0-9]{16}$/);
    expect(newStreamId()).not.toBe(newStreamId());
  });
});

describe("the streamed video player", () => {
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
  let plays = 0;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    plays = 0;
    prev = transport();
    setTransport({ ...prev, fetch: async (p: string) => (calls.push(p), answer(p)) } as Transport);
    stub(HTMLMediaElement.prototype, "load", { value: () => undefined });
    stub(HTMLMediaElement.prototype, "play", { value: () => (plays++, Promise.resolve()) });
    stub(HTMLMediaElement.prototype, "pause", { value: () => undefined });
    stub(HTMLMediaElement.prototype, "canPlayType", { value: (t: string) => (t.includes("avc1") || t.includes("mp4a.40") ? "probably" : "") });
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
  const show = async (rel: string) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={entry(rel, 9000)} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await import("./video");
    });
  };
  const player = () => host.querySelector<HTMLElement>("[data-viewer=video-stream]");
  const video = () => host.querySelector("video")!;
  const plans = () => calls.filter((c) => c.startsWith("/api/files/video?")).map((c) => new URLSearchParams(c.split("?")[1]));
  const state = async () => {
    await vi.waitFor(() => expect(host.querySelector("[data-viewer-state]")).not.toBeNull(), { timeout: 3000 });
    return host.querySelector("[data-viewer-state]")!.textContent ?? "";
  };
  const fire = async (type: string) => act(async () => void video().dispatchEvent(new Event(type)));
  const at = async (t: number) => {
    stub(video(), "currentTime", { value: t, writable: true });
    await fire("timeupdate");
  };

  it("asks for a stream only on play, from where the server says it starts, and seeks with its own bar", async () => {
    answer = (p) => json(200, PLAN(new URLSearchParams(p.split("?")[1]).get("start") === "0" ? 0 : 60.0));
    await show("films/trip.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    expect(plans()[0]!.get("path")).toBe("films/trip.mkv");
    expect(plans()[0]!.get("can")).toBe("h264,aac");
    expect(video().getAttribute("src")).toBeNull(); // nothing streams before play
    expect(video().hasAttribute("controls")).toBe(false); // the browser cannot seek a stream: the page's own bar
    expect(host.querySelector("[data-video-seek]")!.getAttribute("max")).toBe("120.5");
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    const src = new URL(video().getAttribute("src")!, "http://x");
    expect(src.pathname).toBe("/api/files/video/stream");
    const id = src.searchParams.get("id")!;
    expect(id).toMatch(/^[a-z0-9]{16}$/);
    expect(src.searchParams.get("start")).toBe("0");
    expect(plays).toBe(1);
    await fire("play");
    await at(3);
    expect(player()!.dataset.position).toBe("3.00");
    // a seek: the bar rests, the page asks where a stream from there starts, and plays it under the same id
    const bar = host.querySelector<HTMLInputElement>("[data-video-seek]")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(bar, "61.7");
      bar.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await vi.waitFor(() => expect(plans()).toHaveLength(3), { timeout: 2000 });
    expect(plans()[2]!.get("start")).toBe("61.7");
    await vi.waitFor(() => expect(new URL(video().getAttribute("src")!, "http://x").searchParams.get("start")).toBe("60"));
    expect(new URL(video().getAttribute("src")!, "http://x").searchParams.get("id")).toBe(id);
    expect(player()!.dataset.base).toBe("60");
    await at(2);
    expect(player()!.dataset.position).toBe("62.00"); // the stream's start plus the player's time
  });

  it("asks again from where it was when the server ended a stream that had played", async () => {
    answer = (p) => json(200, PLAN(Number(new URLSearchParams(p.split("?")[1]).get("start"))));
    await show("a.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    await fire("play");
    await at(30);
    await fire("ended"); // at 30 s of 120.5: the server ended it (idle, or its run failed)
    expect(player()!.dataset.state).toBe("paused");
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-play]")!.click());
    await vi.waitFor(() => expect(plans()).toHaveLength(3));
    expect(plans()[2]!.get("start")).toBe("30");
  });

  it("names what to install when the server lacks ffmpeg or the sandbox", async () => {
    answer = () => json(503, { detail: "ffmpeg and ffprobe not found", why: "missing", missing: "ffmpeg" });
    await show("a.avi");
    expect(await state()).toContain("FFmpeg");
    expect(host.querySelector("[data-missing=ffmpeg]")).not.toBeNull();
    expect(host.querySelector("a[download]")).not.toBeNull();
    expect(calls.filter((c) => c.includes("/stream"))).toEqual([]);
  });

  it("says so when the browser cannot play what the server converts to", async () => {
    stub(HTMLMediaElement.prototype, "canPlayType", { value: () => "" });
    answer = () => json(200, PLAN(0, "encode"));
    await show("a.avi");
    expect(await state()).toContain("H.264 video and AAC sound, which this browser does not play");
  });

  it("treats a stream that starts when asked why as busy: a note and Try again, no blame on the file", async () => {
    answer = () => json(200, PLAN(0)); // the stream route answers 200 on the second asking
    await show("a.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    await fire("error");
    await vi.waitFor(() => expect(host.querySelector("[data-video-note]")).not.toBeNull());
    expect(host.querySelector("[data-video-note]")!.textContent ?? "").not.toMatch(/broken|file/);
    expect(host.querySelector("[data-video-retry]")).not.toBeNull();
    expect(host.querySelector("[data-viewer-state]")).toBeNull();
  });

  it("ends a stream that never showed a frame in plain words with the download", async () => {
    answer = (p) => (p.startsWith("/api/files/video/stream") ? new Response("gateway", { status: 502 }) : json(200, PLAN(0)));
    await show("a.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    await fire("error");
    expect(await state()).toContain("could not stream it");
    expect(calls.filter((c) => c.startsWith("/api/files/video/stream"))).toHaveLength(1); // asked why, once
  });

  it("says plainly when two other videos hold the server's streams, and tries again on a click", async () => {
    let streamsBusy = true;
    answer = (p) =>
      p.startsWith("/api/files/video/stream")
        ? json(streamsBusy ? 503 : 200, { detail: "2 videos are playing already", why: "busy" })
        : json(200, PLAN(0));
    await show("a.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    await fire("error"); // the browser's player says only "error": the page asks the stream route why
    await vi.waitFor(() => expect(host.querySelector("[data-video-note]")).not.toBeNull());
    const note = host.querySelector("[data-video-note]")!.textContent ?? "";
    expect(note).toContain("busy with two other videos");
    expect(note).not.toMatch(/broken|file/);
    expect(host.querySelector("[data-viewer-state]")).toBeNull(); // the player stays
    streamsBusy = false;
    const before = plans().length;
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-retry]")!.click());
    await vi.waitFor(() => expect(plans()).toHaveLength(before + 1));
    await vi.waitFor(() => expect(host.querySelector("[data-video-note]")).toBeNull());
  });

  it("names the stream route's own refusal when a stream never started", async () => {
    answer = (p) => (p.startsWith("/api/files/video/stream") ? json(422, { detail: "x", why: "memory" }) : json(200, PLAN(0)));
    await show("a.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    await fire("error");
    expect(await state()).toContain("more memory than the server allows");
  });

  it.each([
    ["broken", "ffmpeg could not read it"],
    ["busy", "two other videos"],
    ["slow", "took too long"],
  ])("says why the server refused (%s)", async (why, text) => {
    answer = () => json(why === "busy" ? 503 : 422, { detail: "x", why });
    await show("a.mkv");
    expect(await state()).toContain(text);
  });

  it("ends the stream when the file is left", async () => {
    answer = () => json(200, PLAN(0));
    await show("a.mkv");
    await vi.waitFor(() => expect(player()).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-video-start]")!.click());
    await vi.waitFor(() => expect(video().getAttribute("src")).not.toBeNull());
    const v = video();
    act(() => root.unmount());
    expect(v.getAttribute("src")).toBeNull();
    root = createRoot(host);
  });
});
