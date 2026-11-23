// The streamed video player's logic (video.tsx): which codecs this browser plays, the server's plan
// for a start time (GET /api/files/video), the clock and the "stream ended early" rule.

/** The codecs the server may copy into MP4, with the type this browser is asked about for each. */
export const CODEC_TESTS: readonly (readonly [string, string])[] = [
  ["h264", 'video/mp4; codecs="avc1.640028"'],
  ["hevc", 'video/mp4; codecs="hvc1.1.6.L120.90"'],
  ["vp9", 'video/mp4; codecs="vp09.00.40.08"'],
  ["av1", 'video/mp4; codecs="av01.0.08M.08"'],
  ["aac", 'audio/mp4; codecs="mp4a.40.2"'],
  ["mp3", 'audio/mp4; codecs="mp4a.6B"'],
  ["opus", 'audio/mp4; codecs="opus"'],
];

/** The codecs this browser plays in MP4 (`canPlayType`; "maybe" counts, "" does not). */
export function browserCodecs(canPlayType: (type: string) => string): string[] {
  return CODEC_TESTS.filter(([, type]) => {
    try {
      return canPlayType(type) !== "";
    } catch {
      return false;
    }
  }).map(([name]) => name);
}

export type Mode = "copy" | "encode";
export type VideoPlan = {
  duration: number | null;
  start: number;
  video: { codec: string; width: number; height: number; mode: Mode } | null;
  audio: { codec: string; mode: Mode } | null;
};

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null);
const mode = (v: unknown): Mode | null => (v === "copy" || v === "encode" ? v : null);
const codec = (v: unknown): string => (typeof v === "string" ? v.slice(0, 32) : "");

/** The plan as the server sent it, checked; null when it is not one. */
export function parsePlan(b: unknown): VideoPlan | null {
  if (!b || typeof b !== "object") return null;
  const o = b as Record<string, unknown>;
  const start = num(o.start);
  if (start == null) return null;
  const v = o.video && typeof o.video === "object" ? (o.video as Record<string, unknown>) : null;
  const a = o.audio && typeof o.audio === "object" ? (o.audio as Record<string, unknown>) : null;
  const vm = v ? mode(v.mode) : null;
  const am = a ? mode(a.mode) : null;
  if ((v && !vm) || (a && !am) || (!v && !a)) return null;
  return {
    duration: num(o.duration) || null,
    start,
    video: v && vm ? { codec: codec(v.codec), width: num(v.width) ?? 0, height: num(v.height) ?? 0, mode: vm } : null,
    audio: a && am ? { codec: codec(a.codec), mode: am } : null,
  };
}

/** What the server's encoded stream needs that this browser lacks (it encodes to H.264 and AAC). */
export function lacks(plan: VideoPlan, can: readonly string[]): string[] {
  const out: string[] = [];
  if (plan.video?.mode === "encode" && !can.includes("h264")) out.push("H.264 video");
  if (plan.audio?.mode === "encode" && !can.includes("aac")) out.push("AAC sound");
  return out;
}

/** Seconds as m:ss, or h:mm:ss from an hour. */
export function clock(t: number): string {
  const s = Math.max(0, Math.floor(Number.isFinite(t) ? t : 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

/** A player's stream id: 16 letters and digits. */
export function newStreamId(random: () => number = Math.random): string {
  const abc = "abcdefghijklmnopqrstuvwxyz0123456789";
  let s = "";
  for (let i = 0; i < 16; i++) s += abc[Math.floor(random() * abc.length) % abc.length];
  return s;
}

/** A stream that stopped before the file's end (the server ended it: idle, or its run failed). */
export function endedEarly(position: number, duration: number | null): boolean {
  return duration != null && position < duration - 1.5;
}

/** A time to start from, as the server reads it (seconds, at most three decimals, within the file). */
export function startParam(t: number, duration: number | null): string {
  let s = Math.max(0, Number.isFinite(t) ? t : 0);
  if (duration != null) s = Math.min(s, Math.max(0, duration - 0.5));
  return String(Math.floor(s * 1000) / 1000);
}

/** After how long a pause the stream is asked again on play (the server ends a stream that sends
 * nothing for 60 s; a paused browser stops reading). */
export const RESUME_AFTER_MS = 45_000;

/** A player's stream refused because two other videos are streaming (the stream route's 503 "busy"). */
export const STREAMS_BUSY = "The server is busy with two other videos. Stop one of them, then try again.";

export type VideoWhy ="missing" | "busy" | "slow" | "broken" | "memory" | "start" | "kind" | "can" | "id" | "replaced" | "too-large" | "identity";

/** Plain words for a refusal of the server's plan. */
export function videoFailText(why: VideoWhy | "stream" | "browser", extra?: string): { title: string; text: string } {
  const then = " Download it to watch it on your device.";
  switch (why) {
    case "busy":
      return { title: "Busy converting", text: "The server is converting two other videos. Stop one, or try again in a minute." };
    case "slow":
      return { title: "Cannot play this video", text: `The server's ffmpeg took too long to read it.${then}` };
    case "identity":
      return { title: "Cannot play this video", text: `The server streams videos only to a signed-in user or a named device, and could not tell who this is.${then}` };
    case "memory":
      return { title: "Cannot play this video", text: `Converting it needs more memory than the server allows.${then}` };
    case "browser":
      return { title: "Cannot play this video here", text: `The server converts this file to ${extra ?? "H.264 video"}, which this browser does not play.${then}` };
    case "stream":
      return { title: "Cannot play this video", text: `The server could not stream it: the file may be broken.${then}` };
    default:
      return { title: "Cannot play this video", text: `ffmpeg could not read it: the file may be broken, or not what its name says.${then}` };
  }
}
