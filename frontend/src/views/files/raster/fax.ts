// CCITT fax pages (TIFF compressions 2, 3 and 4), decoded into the strip's own bounded buffer.
// UTIF's fax decoders grow a JS array per row and a string per code word, so a small strip of zeros
// takes gigabytes and minutes; this one keeps one row of change positions and never writes past
// `rows` rows or the buffer: its work is linear in the strip's bits plus the pixels it writes.
// Black runs are 1 bits, as UTIF writes them (its colour conversion follows). Runs in the TIFF worker.
import * as utif from "utif2";

type Lens = [Record<string, number>, Record<string, number>];
const U = ((utif as { default?: unknown }).default ?? utif) as { decode: { _lens: Lens } };

// Run-length codes of each colour, indexed by the code's bits behind a leading 1 (at most 13 bits).
const table = (codes: Record<string, number>) => {
  const t = new Int32Array(1 << 14).fill(-1);
  for (const [k, v] of Object.entries(codes)) t[parseInt("1" + k, 2)] = v;
  return t;
};
const RUNS = [table(U.decode._lens[0]), table(U.decode._lens[1])];
// Two-dimensional modes: P (pass), H (horizontal), and vertical by an offset of -3…3.
const MODES = new Map<number, string | number>([
  [0b11, 0], [0b1011, 1], [0b1010, -1], [0b1001, "H"], [0b10001, "P"],
  [0b1000011, 2], [0b1000010, -2], [0b10000011, 3], [0b10000010, -3],
]);
// The two rows of change positions, kept between the strips of one page (see decodeFax). They
// weigh 8 bytes a pixel of width, so a very wide page would hold hundreds of megabytes after it
// ended: the page's decoder calls releaseFax when the page is done.
let rowsOf: [Int32Array, Int32Array] | undefined;

/** Drop the rows decodeFax keeps between the strips of a page. */
export function releaseFax(): void {
  rowsOf = undefined;
}

/** Bytes decodeFax holds between calls (for tests). */
export function faxBytesHeld(): number {
  return rowsOf ? rowsOf[0].byteLength + rowsOf[1].byteLength : 0;
}

/**
 * Decode one strip (or tile) of `w` pixels per row, at most `rows` rows, into `tgt` from byte
 * `toff` (rows of ceil(w / 8) bytes). `cmp` is the TIFF compression, `lsb` the fill order 2,
 * `twoD` the 2-D bit of T4Options. A code it cannot read ends the strip (a Group 3 strip resumes at its
 * next end-of-line code); what was decoded stays.
 */
export function decodeFax(cmp: 2 | 3 | 4, data: Uint8Array, off: number, len: number, tgt: Uint8Array, toff: number, w: number, rows: number, lsb: boolean, twoD: boolean): void {
  const end = Math.min(data.length, off + Math.max(0, len)) * 8;
  const bpl = (w + 7) >> 3;
  rows = Math.min(rows, Math.floor((tgt.length - toff) / bpl));
  if (w < 1 || rows < 1) return;
  let p = off * 8;
  const bit = () => {
    const v = data[p >> 3]!;
    const r = lsb ? (v >> (p & 7)) & 1 : (v >> (7 - (p & 7))) & 1;
    p++;
    return r;
  };
  // Change positions of the row above (ref) and of this row (cur), each followed by w, w, w. The
  // two rows are kept between calls of one width, so a page of many strips allocates them once;
  // releaseFax drops them when the page is done.
  if (rowsOf?.[0].length !== w + 4) rowsOf = [new Int32Array(w + 4), new Int32Array(w + 4)];
  let ref = rowsOf[0].fill(w);
  let cur = rowsOf[1];
  let n = 0;
  const push = (x: number) => {
    if (n && cur[n - 1] === x) n--; // two changes at one place cancel
    else if (n && cur[n - 1]! > x) return false;
    else cur[n++] = x;
    return true;
  };
  const code = (t: Int32Array | Map<number, string | number>, most: number) => {
    let acc = 1;
    for (let i = 0; i < most && p < end; i++) {
      acc = (acc << 1) | bit();
      const v = t instanceof Map ? t.get(acc) : t[acc]! >= 0 ? t[acc] : undefined;
      if (v !== undefined) return v;
    }
    return null;
  };
  const run = (c: number) => {
    let r = 0;
    for (;;) {
      const v = code(RUNS[c]!, 13) as number | null;
      if (v === null) return -1;
      r += v;
      if (v < 64) return r;
    }
  };
  const row1D = () => {
    for (let a0 = 0, c = 0; a0 < w; c ^= 1) {
      const r = run(c);
      if (r < 0) return false;
      a0 = Math.min(w, a0 + r);
      if (a0 < w && !push(a0)) return false;
    }
    return true;
  };
  const row2D = () => {
    let a0 = -1;
    let c = 0;
    let i = 0;
    while (a0 < w) {
      if (i) i--;
      while (ref[i]! <= a0 && ref[i]! < w) i++;
      if ((i & 1) !== c) i++; // even indexes start black runs
      const b1 = ref[i]!;
      const b2 = ref[i + 1]!;
      const m = code(MODES, 7);
      if (m === null) return false;
      if (m === "P") a0 = b2;
      else if (m === "H") {
        const r1 = run(c);
        const r2 = r1 < 0 ? -1 : run(c ^ 1);
        if (r2 < 0) return false;
        const a1 = Math.min(w, Math.max(a0, 0) + r1);
        a0 = Math.min(w, a1 + r2);
        if ((a1 < w && !push(a1)) || (a0 < w && !push(a0))) return false;
      } else {
        const a1 = Math.min(w, b1 + (m as number));
        if (a1 < Math.max(a0, 0) || (a1 < w && !push(a1))) return false;
        a0 = a1;
        c ^= 1;
      }
    }
    return true;
  };
  // Skip end-of-line codes (fill zeros, eleven or more zeros and a one); true when one was there.
  let oneD = true;
  const eols = () => {
    let seen = false;
    for (;;) {
      const q = p;
      let z = 0;
      let one = false;
      while (p < end && !(one = bit() === 1)) z++;
      if (z < 11 || !one) {
        p = q;
        return seen;
      }
      seen = true;
      if (twoD) oneD = p < end ? bit() === 1 : true;
    }
  };
  for (let y = 0; y < rows && p < end; y++) {
    if (cmp === 3) eols();
    n = 0;
    const ok = cmp === 2 || (cmp === 3 && (!twoD || oneD)) ? row1D() : row2D();
    const at = toff + y * bpl;
    for (let k = 0; k < n; k += 2) {
      for (let x = cur[k]!, e = k + 1 < n ? cur[k + 1]! : w; x < e; x++) tgt[at + (x >> 3)] = tgt[at + (x >> 3)]! | (0x80 >> (x & 7));
    }
    cur.fill(w, n, n + 3);
    [ref, cur] = [cur, ref];
    if (cmp === 2) p = (p + 7) & ~7;
    if (!ok) {
      if (cmp !== 3 || y + 1 >= rows) return;
      // A broken Group 3 row: on past the next end-of-line code (one pass over the bits).
      for (let z = 0; p < end; ) {
        if (!bit()) z++;
        else if (z >= 11) break;
        else z = 0;
      }
      if (twoD) oneD = p < end ? bit() === 1 : true;
    }
  }
}
