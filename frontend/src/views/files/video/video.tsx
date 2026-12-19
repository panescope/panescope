// Videos the browser cannot play (.mkv, .avi, or a codec it lacks), its own lazy chunk "video". The server
// converts them as they play with ffmpeg in a sandbox (GET /api/files/video/stream: fragmented MP4,
// each stream copied when this browser plays its codec, else H.264 and AAC). A stream cannot be
// seeked by the browser, so the page keeps its own seek bar: a seek asks the server where a stream
// from that time really starts (GET /api/files/video; a copied video starts at a keyframe) and plays
// a new stream from there. The player's id lets the server replace its stream instead of starting a
// second one. Without the sandbox or ffmpeg on the server the page names what to install and offers
// the download; nothing is converted outside the sandbox.
import { Maximize, Pause, Play, Volume2, VolumeX } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, looksLikeSignIn, readJson } from "../../../api/client";
import { fileErrorText } from "../../../api/files";
import { transport } from "../../../api/transport";
import { MissingDep } from "../../../components/MissingDep";
import { urlRoot } from "../../../lib/roots";
import { Info, type ViewerProps } from "../CannotShow";
import {
  browserCodecs, clock, endedEarly, lacks, newStreamId, parsePlan, RESUME_AFTER_MS, startParam, STREAMS_BUSY, videoFailText,
  type VideoPlan, type VideoWhy,
} from "./videoModel";
import { addr } from "../../../api/address";

type Refusal = { ok: false; why: VideoWhy; detail: string; missing?: "bwrap" | "ffmpeg" };

const query = (params: Record<string, string>) => {
  const root = urlRoot();
  return "?" + new URLSearchParams(root ? { ...params, root } : params).toString();
};

async function getPlan(rel: string, start: string, can: string, signal: AbortSignal): Promise<{ ok: true; plan: VideoPlan } | Refusal> {
  let r: Response;
  try {
    r = await transport().fetch(addr("/api/files/video") + query({ path: rel, start, can }), { signal });
  } catch (e) {
    if (signal.aborted) throw e;
    throw new ApiError(`Network error: ${(e as Error).message ?? e}`, 0, "network");
  }
  if (r.ok && !looksLikeSignIn(r)) {
    const plan = parsePlan(await readJson<unknown>(r));
    if (!plan) return { ok: false, why: "broken", detail: "" };
    return { ok: true, plan };
  }
  if ((r.headers.get("content-type") ?? "").includes("json")) {
    const b = (await r.clone().json().catch(() => null)) as Record<string, unknown> | null;
    if (b && typeof b.why === "string")
      return {
        ok: false,
        why: b.why as VideoWhy,
        detail: typeof b.detail === "string" ? b.detail.slice(0, 300) : "",
        missing: b.missing === "bwrap" || b.missing === "ffmpeg" ? b.missing : undefined,
      };
  }
  await readJson<unknown>(r);
  throw new ApiError(`HTTP ${r.status}`, r.status, "http");
}

function streamPath(rel: string, id: string, start: number, can: string): string {
  return addr("/api/files/video/stream") + query({ path: rel, id, start: String(start), can });
}

function streamUrl(rel: string, id: string, start: number, can: string): string {
  const path = streamPath(rel, id, start, can);
  return transport().fileUrl?.(path) ?? path;
}

// The player reports only "error", not the answer: ask the stream route once more and read its
// refusal (`why`). A stream that does start is ended at once (the request is aborted after the
// headers, and the server ends ffmpeg when its request goes away) and counts as "busy": what
// refused the player a moment ago has passed, so Try again; null when nothing says why.
async function streamRefusal(path: string): Promise<VideoWhy | null> {
  const ctl = new AbortController();
  try {
    const r = await transport().fetch(path, { signal: ctl.signal });
    if (r.ok) return "busy";
    if (!(r.headers.get("content-type") ?? "").includes("json")) return null;
    const b = (await r.json().catch(() => null)) as Record<string, unknown> | null;
    return b && typeof b.why === "string" ? (b.why as VideoWhy) : null;
  } catch {
    return null;
  } finally {
    ctl.abort();
  }
}

type State =
  | { s: "loading" }
  | { s: "missing"; feature: "bwrap" | "ffmpeg"; detail: string }
  | { s: "cannot"; title: string; text: string }
  | { s: "error"; text: string }
  | { s: "ready"; plan: VideoPlan };

export default function StreamedVideo({ rel, download, onFail }: ViewerProps) {
  const can = useMemo(() => {
    const probe = document.createElement("video");
    return browserCodecs((t) => probe.canPlayType(t)).join(",");
  }, []);
  const [st, setSt] = useState<State>({ s: "loading" });
  const failed = useRef(onFail);
  failed.current = onFail;
  const fail = useCallback((s: State) => {
    setSt(s);
    failed.current();
  }, []);
  const playerFail = useCallback((t: { title: string; text: string }) => fail({ s: "cannot", ...t }), [fail]);

  useEffect(() => {
    const ctl = new AbortController();
    setSt({ s: "loading" });
    getPlan(rel, "0", can, ctl.signal).then(
      (r) => {
        if (ctl.signal.aborted) return;
        if (!r.ok) {
          if (r.why === "missing") return fail({ s: "missing", feature: r.missing ?? "bwrap", detail: r.detail });
          return fail({ s: "cannot", ...videoFailText(r.why) });
        }
        const missing = lacks(r.plan, can.split(","));
        if (missing.length) return fail({ s: "cannot", ...videoFailText("browser", missing.join(" and ")) });
        setSt({ s: "ready", plan: r.plan });
      },
      (e) => !ctl.signal.aborted && fail({ s: "error", text: fileErrorText(e) }),
    );
    return () => ctl.abort(); // the server ends ffprobe when the request goes away
  }, [rel, can, fail]);

  if (st.s === "loading") return <p className="p-4 text-sm text-slate-500" data-video-loading>Reading the video on the server…</p>;
  if (st.s === "cannot") return <Info title={st.title} text={st.text} action={download} />;
  if (st.s === "error") return <Info title="Cannot play this video" text={st.text} tone="bad" action={download} />;
  if (st.s === "missing")
    return (
      <div className="mx-auto flex max-w-xl flex-col gap-3 px-4 py-10" data-viewer-state="cannot-show">
        <p className="text-sm font-semibold">Cannot play this video here</p>
        <p className="text-sm text-slate-500 dark:text-slate-400">
          The browser cannot play this video as it is, so the server converts it with FFmpeg as it plays, inside a sandbox. The server lacks what that needs.
        </p>
        <MissingDep feature={st.feature} detail={st.detail || null} />
        <div>{download}</div>
      </div>
    );
  return <Player rel={rel} can={can} first={st.plan} onFail={playerFail} />;
}

function Player({ rel, can, first, onFail }: {
  rel: string;
  can: string;
  first: VideoPlan;
  onFail: (t: { title: string; text: string }) => void;
}) {
  const id = useMemo(() => newStreamId(), []);
  const duration = first.duration;
  const video = useRef<HTMLVideoElement | null>(null);
  const box = useRef<HTMLDivElement | null>(null);
  const [src, setSrc] = useState<string | null>(null);
  const [gen, setGen] = useState(0);
  const [base, setBase] = useState(0); // where the current stream starts in the file
  const [position, setPosition] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [busy, setBusy] = useState(false); // asking the server, or the browser is waiting for data
  const [muted, setMuted] = useState(false);
  const [drag, setDrag] = useState<number | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [retry, setRetry] = useState(false); // the note offers "Try again" (the server was busy)
  const srcRef = useRef<string | null>(null);
  srcRef.current = src;
  const progressed = useRef(false); // the current stream has shown a frame
  const dropped = useRef(false); // the current stream ended before the file's end
  const pausedAt = useRef<number | null>(null);
  const wantPlay = useRef(false);
  const asking = useRef<AbortController | null>(null);
  const positionRef = useRef(0);
  positionRef.current = position;

  // Play from `t`: ask the server where that stream really starts, then point the player at it.
  const startAt = useCallback(
    (t: number, play: boolean) => {
      asking.current?.abort();
      const ctl = (asking.current = new AbortController());
      setBusy(true);
      setNote(null);
      setRetry(false);
      getPlan(rel, startParam(t, duration), can, ctl.signal).then(
        (r) => {
          if (ctl.signal.aborted) return;
          if (!r.ok) {
            setBusy(false);
            if (r.why === "busy") return setNote(videoFailText("busy").text);
            return onFail(videoFailText(r.why === "missing" ? "broken" : r.why));
          }
          const missing = lacks(r.plan, can.split(","));
          if (missing.length) return onFail(videoFailText("browser", missing.join(" and ")));
          progressed.current = false;
          dropped.current = false;
          pausedAt.current = null;
          wantPlay.current = play;
          setBase(r.plan.start);
          setPosition(r.plan.start);
          setSrc(streamUrl(rel, id, r.plan.start, can));
          setGen((g) => g + 1); // the same start again still loads a new stream
        },
        (e) => {
          if (ctl.signal.aborted) return;
          setBusy(false);
          setNote(fileErrorText(e));
        },
      );
    },
    [rel, can, id, duration, onFail],
  );

  // A new stream: load it, and play when asked to.
  useEffect(() => {
    const v = video.current;
    if (!v || !src) return;
    v.load();
    if (wantPlay.current) Promise.resolve(v.play()).catch(() => undefined);
  }, [src, gen]);

  // Leaving the file ends the stream (the server ends ffmpeg when the request goes away).
  useEffect(() => {
    const v = video.current;
    return () => {
      asking.current?.abort();
      if (v) {
        v.removeAttribute("src");
        v.load();
      }
    };
  }, []);

  const toggle = () => {
    const v = video.current;
    if (!v) return;
    if (playing) {
      v.pause();
      return;
    }
    const stale = pausedAt.current != null && Date.now() - pausedAt.current > RESUME_AFTER_MS;
    if (!src || dropped.current || stale || v.ended) startAt(v.ended && !dropped.current ? 0 : positionRef.current, true);
    else Promise.resolve(v.play()).catch(() => undefined);
  };

  // The seek bar asks for a new stream once the hand has rested for a moment.
  useEffect(() => {
    if (drag == null) return;
    const t = setTimeout(() => {
      startAt(drag, playing || !src || wantPlay.current);
      setDrag(null);
    }, 300);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [drag]);

  const onError = () => {
    if (!src) return;
    setBusy(false);
    setPlaying(false);
    dropped.current = true; // play asks again from here
    if (progressed.current) return; // played, then the server ended it
    // No frame yet: the stream was refused or broken. Busy (two other videos streaming) is a note
    // with "Try again"; another refusal or none says so in plain words.
    const failed = src;
    setBusy(true);
    void streamRefusal(streamPath(rel, id, base, can)).then((why) => {
      if (srcRef.current !== failed) return; // a newer start took over meanwhile
      setBusy(false);
      if (why === "busy") {
        setNote(STREAMS_BUSY);
        setRetry(true);
        return;
      }
      if (why === "replaced") return;
      onFail(why ? videoFailText(why === "missing" ? "broken" : why) : videoFailText("stream"));
    });
  };
  const onEnded = () => {
    setPlaying(false);
    setBusy(false);
    if (endedEarly(positionRef.current, duration)) dropped.current = true;
  };

  const shown = drag ?? position;
  const max = duration ?? Math.max(position, 1);
  return (
    <div ref={box} className="flex h-full min-h-0 flex-col bg-black" data-viewer="video-stream" data-base={base} data-position={position.toFixed(2)}
      data-state={playing ? "playing" : busy ? "loading" : "paused"}>
      <div className="relative flex min-h-0 flex-1 items-center justify-center">
        <video
          ref={video}
          src={src ?? undefined}
          playsInline
          preload="none"
          muted={muted}
          className="max-h-full max-w-full"
          onClick={toggle}
          onPlay={() => setPlaying(true)}
          onPause={() => {
            setPlaying(false);
            setBusy(false);
            pausedAt.current = Date.now();
          }}
          onWaiting={() => setBusy(true)}
          onPlaying={() => setBusy(false)}
          onCanPlay={() => setBusy(false)}
          onTimeUpdate={(e) => {
            const t = e.currentTarget.currentTime;
            if (t > 0) progressed.current = true;
            setPosition(base + t);
          }}
          onError={onError}
          onEnded={onEnded}
        />
        {!src && !busy && (
          <button type="button" onClick={toggle} aria-label="Play" className="absolute rounded-full bg-white/15 p-5 text-white hover:bg-white/25" data-video-start>
            <Play size={40} />
          </button>
        )}
        {busy && <span className="pointer-events-none absolute rounded bg-black/60 px-2 py-1 text-xs text-white">Loading…</span>}
      </div>
      {note && (
        <p className="flex items-center gap-3 bg-amber-50 px-3 py-1 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-100" role="status" data-video-note>
          <span>{note}</span>
          {retry && (
            <button type="button" onClick={() => startAt(positionRef.current, true)} className="rounded border border-amber-700/40 px-2 py-0.5 font-medium hover:bg-amber-100 dark:hover:bg-amber-900/40" data-video-retry>
              Try again
            </button>
          )}
        </p>
      )}
      <div className="flex items-center gap-2 bg-slate-900 px-2 py-1.5 text-xs text-slate-100">
        <button type="button" onClick={toggle} aria-label={playing ? "Pause" : "Play"} className="rounded p-1 hover:bg-white/10" data-video-play>
          {playing ? <Pause size={16} /> : <Play size={16} />}
        </button>
        <span className="tabular-nums">{clock(shown)}</span>
        <input
          type="range"
          min={0}
          max={max}
          step={0.1}
          value={Math.min(shown, max)}
          disabled={duration == null}
          onChange={(e) => setDrag(Number(e.currentTarget.value))}
          aria-label="Position"
          className="min-w-0 flex-1 accent-sky-400"
          data-video-seek
        />
        <span className="tabular-nums text-slate-400">{duration != null ? clock(duration) : "–:––"}</span>
        <button type="button" onClick={() => setMuted((m) => !m)} aria-label={muted ? "Sound on" : "Sound off"} className="rounded p-1 hover:bg-white/10">
          {muted ? <VolumeX size={16} /> : <Volume2 size={16} />}
        </button>
        <button type="button" onClick={() => box.current?.requestFullscreen?.().catch(() => undefined)} aria-label="Full screen" className="rounded p-1 hover:bg-white/10">
          <Maximize size={16} />
        </button>
      </div>
    </div>
  );
}
