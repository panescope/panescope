// Typed client for the file routes (backend/panescope/routers/files.py).
// The types mirror the backend's responses; change both together. Mutations are
// same-origin fetches (the browser sends Origin) with a JSON body (D24); the
// upload is an XHR with application/octet-stream for progress (D54). A 409 is a
// typed result, not an exception string.
import { ApiError, errorText, getJson, looksLikeSignIn, MACHINE_HEADER, noAnswerDrive, postJson, readJson } from "./client";
import { urlRoot } from "../lib/roots";
import { transport } from "./transport";
import { addr } from "./address";

export type EntryType = "file" | "dir" | "symlink" | "other";
export type Entry = {
  name: string;
  type: EntryType; // lstat type
  target?: string; // symlink: raw link text
  target_type?: "file" | "dir" | "other" | "missing"; // symlink: what it points to
  outside?: boolean; // symlink: its real path is outside the root
  size: number | null; // bytes (lstat for links, stat for files); null for dirs
  mtime: number | null; // unix seconds (float); null when its drive did not answer
  mode: string; // "rw-r--r--"
  hidden: boolean; // name starts with "."
  no_answer?: string; // the drive (marked as slow) that did not answer: the entry is a name only
};
export type FileVersion = { version: string; size: number; mtime: number };
export type TextFile = FileVersion & {
  path: string;
  content: string;
  real: string | null; // set when a symlink led elsewhere (absolute real path)
  writable: boolean; // owned by the backend user and not under .git
  language: string | null; // hint from the extension ("python", "markdown", …)
};
export type ListResult = { path: string; real: string | null; entries: Entry[]; truncated: boolean };

export type ConvertWhy = "missing" | "busy" | "slow" | "broken" | "output-too-large" | "too-large" | "kind";
export type ConvertResult =
  | { ok: true; bytes: ArrayBuffer }
  | { ok: false; why: ConvertWhy; detail: string; missing?: "bwrap" | "libreoffice"; limit?: number };

export type SaveResult = { ok: true; version: FileVersion } | { ok: false; conflict: true; current: FileVersion | null };
export type UploadResult = { ok: true; file: FileVersion & { path: string } } | { ok: false; conflict: true; detail: string };

/** Query string with the current URL's projects root (P19; the default root sends none). */
const q = (params: Record<string, string> = {}) => {
  const root = urlRoot();
  return "?" + new URLSearchParams(root ? { ...params, root } : params).toString();
};
/** A JSON mutation URL (body carries the paths; the root goes in the query). */
const mu = (path: string) => {
  const s = q();
  return s === "?" ? path : path + s;
};

/** A JSON mutation whose 409 is part of the result. */
async function sendJson(method: string, path: string, body: unknown): Promise<{ conflict: true; body: Record<string, unknown> } | { conflict: false; body: unknown }> {
  let r: Response;
  try {
    r = await transport().fetch(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch (e) {
    throw new ApiError(`Network error: ${(e as Error).message ?? e}`, 0, "network");
  }
  if (r.status === 409 && !r.headers.get(MACHINE_HEADER) && (r.headers.get("content-type") ?? "").includes("json")) {
    const b = (await r.json().catch(() => ({}))) as Record<string, unknown>;
    return { conflict: true, body: b && typeof b === "object" ? b : {} };
  }
  return { conflict: false, body: await readJson<unknown>(r) };
}

/** URL for an <img> / download link (mock mode maps it to a blob URL). */
function fileUrl(path: string): string {
  return transport().fileUrl?.(path) ?? path;
}

export const filesApi = {
  list: (path: string) => getJson<ListResult>(addr("/api/files/list") + q({ path })),
  stat: (path: string) => getJson<Entry & { path: string }>(addr("/api/files/stat") + q({ path })),
  text: (path: string) => getJson<TextFile>(addr("/api/files/text") + q({ path })),
  rawUrl: (path: string) => fileUrl(addr("/api/files/raw") + q({ path })),
  downloadUrl: (path: string) => fileUrl(addr("/api/files/download") + q({ path })),
  /** A PDF itself, inline, for the browser's own viewer in a tab of its own. */
  pdfOpenUrl: (path: string) => fileUrl(addr("/api/files/pdf/open") + q({ path })),
  /**
   * At most the first `limit` bytes of a file (a Range request on /download; the table reads a
   * file too large for the text route this way), and the file's
   * whole size (from Content-Range; the bytes' length when the server sent the whole file).
   */
  async head(path: string, limit: number, signal?: AbortSignal): Promise<{ bytes: ArrayBuffer; total: number }> {
    let r: Response;
    try {
      r = await transport().fetch(addr("/api/files/download") + q({ path }), { signal, headers: { Range: `bytes=0-${limit - 1}` } });
    } catch (e) {
      throw new ApiError(`Network error: ${(e as Error).message ?? e}`, 0, "network");
    }
    if (!r.ok || looksLikeSignIn(r)) await readJson<unknown>(r); // throws the usual ApiError
    const all = await r.arrayBuffer();
    const range = /\/(\d+)\s*$/.exec(r.headers.get("content-range") ?? "");
    const total = r.status === 206 && range ? Number(range[1]) : all.byteLength;
    return { bytes: all.byteLength > limit ? all.slice(0, limit) : all, total };
  },

  /**
   * An old Office file converted on the server (.doc → .docx, .xls → .xlsx; LibreOffice in a sandbox).
   * A refusal with a reason (`why`) is a result; anything else throws the usual ApiError.
   */
  async convert(path: string, limit: number, signal?: AbortSignal): Promise<ConvertResult> {
    let r: Response;
    try {
      r = await transport().fetch(addr("/api/files/convert") + q({ path }), { signal });
    } catch (e) {
      throw new ApiError(`Network error: ${(e as Error).message ?? e}`, 0, "network");
    }
    if (r.ok && !looksLikeSignIn(r)) {
      const bytes = await r.arrayBuffer();
      if (bytes.byteLength > limit) return { ok: false, why: "output-too-large", detail: "", limit };
      return { ok: true, bytes };
    }
    if ((r.headers.get("content-type") ?? "").includes("json")) {
      const b = (await r.clone().json().catch(() => null)) as Record<string, unknown> | null;
      if (b && typeof b.why === "string") {
        return {
          ok: false,
          why: b.why as ConvertWhy,
          detail: typeof b.detail === "string" ? b.detail.slice(0, 300) : "",
          missing: b.missing === "bwrap" || b.missing === "libreoffice" ? b.missing : undefined,
          limit: typeof b.limit === "number" ? b.limit : undefined,
        };
      }
    }
    await readJson<unknown>(r); // throws the usual ApiError
    throw new ApiError(`HTTP ${r.status}`, r.status, "http");
  },

  /** Save with edit safety (D52): base = the loaded version, null = must not exist; force skips the check. */
  async save(path: string, content: string, base: string | null, force = false): Promise<SaveResult> {
    const r = await sendJson("PUT", mu(addr("/api/files/text")), force ? { path, content, base, force: true } : { path, content, base });
    if (r.conflict) return { ok: false, conflict: true, current: (r.body.current as FileVersion | null | undefined) ?? null };
    return { ok: true, version: r.body as FileVersion };
  },
  mkdir: (path: string) => postJson<{ path: string }>(mu(addr("/api/files/mkdir")), { path }),
  rename: (from: string, to: string) => postJson<{ path: string }>(mu(addr("/api/files/rename")), { from, to }),
  delete: (path: string, confirm: string) => postJson<{ deleted: string; entries: number }>(mu(addr("/api/files/delete")), { path, confirm }),

  /** One file per request, streamed body (D54); 409 (name exists) → {conflict}. */
  upload(dir: string, name: string, body: Blob, opts: { overwrite?: boolean; onProgress?: (sent: number, total: number) => void; signal?: AbortSignal } = {}): Promise<UploadResult> {
    const url = addr("/api/files/upload") + q({ dir, name, overwrite: opts.overwrite ? "1" : "0" });
    const progress = opts.onProgress ?? (() => undefined);
    const finish = async (r: Response): Promise<UploadResult> => {
      if (r.status === 409 && !r.headers.get(MACHINE_HEADER)) {
        const b = (await r.json().catch(() => ({}))) as { detail?: unknown };
        return { ok: false, conflict: true, detail: typeof b.detail === "string" ? b.detail : "exists" };
      }
      return { ok: true, file: await readJson<FileVersion & { path: string }>(r) };
    };
    const t = transport();
    if (t.upload) return t.upload(url, body, progress).then(finish);
    return new Promise<Response>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = (e) => progress(e.loaded, e.lengthComputable ? e.total : body.size);
      xhr.onload = () => {
        const headers: Record<string, string> = {};
        for (const h of ["content-type", MACHINE_HEADER]) {
          const v = xhr.getResponseHeader(h);
          if (v) headers[h] = v;
        }
        // Response() refuses 1xx/0; anything the server answered is ≥ 200.
        resolve(new Response(xhr.status === 204 ? null : xhr.responseText, { status: xhr.status, headers }));
      };
      xhr.onerror = () => reject(new ApiError("Network error during upload", 0, "network"));
      xhr.onabort = () => reject(new ApiError("Upload cancelled", 0, "network"));
      opts.signal?.addEventListener("abort", () => xhr.abort());
      xhr.send(body);
    }).then(finish);
  },
};

/** Human text for a file-route error status (D51–D56). */
export function fileErrorText(e: unknown): string {
  if (noAnswerDrive(e)) return errorText(e);
  if (e instanceof ApiError) {
    switch (e.status) {
      case 403:
        return `Not allowed: ${e.message}`;
      case 404:
        return `Not found: ${e.message}`;
      case 413:
        return `Too large: ${e.message}`;
      case 415:
        return `Not a text file / unsupported type: ${e.message}`;
      case 422:
        return `Invalid path or name: ${e.message}`;
    }
    return e.message;
  }
  return String((e as Error)?.message ?? e);
}
