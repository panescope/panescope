// Terminal byte streams for previews (D25). Keeps, per subscribed pane, the bytes
// since the last `reset` so a card that (re)mounts its xterm can replay them, and
// batches writes to mounted terminals once per animation frame.
import { concatBytes } from "../lib/base64";

export interface StreamSink {
  /** Clear the terminal, then write `bytes`. */
  reset(bytes: Uint8Array): void;
  write(bytes: Uint8Array): void;
}

type Buf = { chunks: Uint8Array[]; size: number; width: number; height: number };
type Pending = { reset: Uint8Array | null; writes: Uint8Array[] };

export const MAX_REPLAY_BYTES = 2 * 1024 * 1024;

export class PaneStreams {
  private bufs = new Map<string, Buf>();
  private sinks = new Map<string, Set<StreamSink>>();
  private pending = new Map<string, Pending>();
  private needsReplay = new Set<StreamSink>();
  private scheduled = false;
  /** Called when a pane's replay buffer overflowed and was dropped (caller may re-capture). */
  onOverflow: ((pane: string) => void) | null = null;

  constructor(
    private schedule: (cb: () => void) => void = (cb) => {
      requestAnimationFrame(cb);
    },
    private maxBytes = MAX_REPLAY_BYTES,
  ) {}

  reset(pane: string, bytes: Uint8Array, width = 0, height = 0): void {
    this.bufs.set(pane, { chunks: [bytes], size: bytes.length, width, height });
    this.pending.set(pane, { reset: bytes, writes: [] });
    this.kick();
  }

  output(pane: string, bytes: Uint8Array): void {
    const b = this.bufs.get(pane);
    if (!b) return; // no base screen yet; a reset follows every subscribe
    b.chunks.push(bytes);
    b.size += bytes.length;
    if (b.size > this.maxBytes) {
      this.bufs.delete(pane);
      this.onOverflow?.(pane);
    } else if (b.chunks.length > 256) {
      b.chunks = [concatBytes(b.chunks)];
    }
    let p = this.pending.get(pane);
    if (!p) this.pending.set(pane, (p = { reset: null, writes: [] }));
    p.writes.push(bytes);
    this.kick();
  }

  /** Attach a terminal. It gets the buffered screen on the next frame, then live writes. */
  attach(pane: string, sink: StreamSink): () => void {
    let set = this.sinks.get(pane);
    if (!set) this.sinks.set(pane, (set = new Set()));
    set.add(sink);
    this.needsReplay.add(sink);
    this.kick();
    return () => {
      set!.delete(sink);
      this.needsReplay.delete(sink);
      if (set!.size === 0) this.sinks.delete(pane);
    };
  }

  has(pane: string): boolean {
    return this.bufs.has(pane);
  }

  size(pane: string): { width: number; height: number } | null {
    const b = this.bufs.get(pane);
    return b ? { width: b.width, height: b.height } : null;
  }

  /** Forget a pane (unsubscribed: its buffer would go stale). */
  drop(pane: string): void {
    this.bufs.delete(pane);
    this.pending.delete(pane);
  }

  /** Forget everything (events socket reconnected; the server resends resets). */
  clear(): void {
    this.bufs.clear();
    this.pending.clear();
  }

  private kick(): void {
    if (this.scheduled) return;
    this.scheduled = true;
    this.schedule(() => this.flush());
  }

  flush(): void {
    this.scheduled = false;
    const replay = this.needsReplay;
    this.needsReplay = new Set();
    for (const [pane, set] of this.sinks) {
      const p = this.pending.get(pane);
      for (const sink of set) {
        if (replay.has(sink)) {
          const b = this.bufs.get(pane);
          if (b) sink.reset(concatBytes(b.chunks));
          continue;
        }
        if (!p) continue;
        if (p.reset) sink.reset(p.reset);
        if (p.writes.length) sink.write(concatBytes(p.writes));
      }
    }
    this.pending.clear();
  }
}
